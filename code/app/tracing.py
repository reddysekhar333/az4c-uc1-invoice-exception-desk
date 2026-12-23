"""Structured JSONL tracing for every model call, tool call, plan, rework, and approval."""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import MODEL_PRICING_PER_1M, get_traces_dir


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = MODEL_PRICING_PER_1M.get(model, (0.20, 0.80))
    return round((prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000, 6)


class RunTracer:
    """Thread-safe JSONL tracer writing one file per run."""

    def __init__(self, trace_id: str, case_id: str, invoice_id: str) -> None:
        self.trace_id = trace_id
        self.case_id = case_id
        self.invoice_id = invoice_id
        self._lock = threading.Lock()
        self._started = time.perf_counter()
        self._traces_dir: Path = get_traces_dir()
        self._traces_dir.mkdir(parents=True, exist_ok=True)
        self.trace_path: Path = self._traces_dir / f"{trace_id}.jsonl"

        self.llm_calls = 0
        self.llm_failures = 0
        self.llm_retries = 0
        self.tool_calls = 0
        self.tool_errors = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_cost_usd = 0.0
        self.models_used: set[str] = set()
        self.providers_used: set[str] = set()
        self.rework_rounds = 0
        self.security_events = 0

        self.log_event(
            "run_started",
            {"case_id": case_id, "invoice_id": invoice_id},
        )

    def log_event(self, event_type: str, payload: dict[str, Any]) -> None:
        record = {
            "ts": utc_now_iso(),
            "trace_id": self.trace_id,
            "case_id": self.case_id,
            "invoice_id": self.invoice_id,
            "event_type": event_type,
            **payload,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with self.trace_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def log_llm_call(
        self,
        *,
        agent: str,
        provider: str,
        model: str,
        latency_ms: float,
        prompt_tokens: int,
        completion_tokens: int,
        status: str,
        attempt: int = 1,
        error: str | None = None,
        prompt_preview: str = "",
        response_preview: str = "",
    ) -> None:
        cost = estimate_cost_usd(model, prompt_tokens, completion_tokens)
        with self._lock:
            self.llm_calls += 1
            if status != "ok":
                self.llm_failures += 1
            if attempt > 1:
                self.llm_retries += 1
            self.prompt_tokens += prompt_tokens
            self.completion_tokens += completion_tokens
            self.total_cost_usd = round(self.total_cost_usd + cost, 6)
            self.models_used.add(model)
            self.providers_used.add(provider)
        self.log_event(
            "llm_call",
            {
                "agent": agent,
                "provider": provider,
                "model": model,
                "latency_ms": round(latency_ms, 2),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "estimated_cost_usd": cost,
                "attempt": attempt,
                "status": status,
                "error": error,
                "prompt_preview": prompt_preview[:240],
                "response_preview": response_preview[:300],
            },
        )

    def log_tool_call(
        self,
        *,
        tool_name: str,
        agent: str,
        args: dict[str, Any],
        latency_ms: float,
        status: str,
        attempt: int = 1,
        error: str | None = None,
        result_summary: str = "",
    ) -> None:
        with self._lock:
            self.tool_calls += 1
            if status != "ok":
                self.tool_errors += 1
        self.log_event(
            "tool_call",
            {
                "tool_name": tool_name,
                "agent": agent,
                "args": args,
                "latency_ms": round(latency_ms, 2),
                "attempt": attempt,
                "status": status,
                "error": error,
                "result_summary": result_summary[:240],
            },
        )

    def log_security_event(self, source: str, flags: list[str], detail: str) -> None:
        with self._lock:
            self.security_events += len(flags)
        self.log_event(
            "security_flag",
            {"source": source, "flags": flags, "detail": detail[:400]},
        )

    def log_rework(self, round_no: int, trigger: str, target: str, resolution: str) -> None:
        with self._lock:
            self.rework_rounds = max(self.rework_rounds, round_no)
        self.log_event(
            "rework_round",
            {
                "round_no": round_no,
                "trigger": trigger,
                "target_specialist": target,
                "resolution": resolution,
            },
        )

    def summary(self) -> dict[str, Any]:
        elapsed_ms = round((time.perf_counter() - self._started) * 1000, 2)
        return {
            "trace_path": str(self.trace_path),
            "elapsed_ms": elapsed_ms,
            "llm_calls": self.llm_calls,
            "llm_failures": self.llm_failures,
            "llm_retries": self.llm_retries,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_cost_usd": self.total_cost_usd,
            "models_used": sorted(self.models_used),
            "providers_used": sorted(self.providers_used),
            "rework_rounds": self.rework_rounds,
            "security_events": self.security_events,
        }

    def close(self, final_status: str) -> dict[str, Any]:
        stats = self.summary()
        self.log_event("run_finished", {"status": final_status, **stats})
        return stats


def read_trace_events(trace_id: str) -> list[dict[str, Any]]:
    path = get_traces_dir() / f"{trace_id}.jsonl"
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events
