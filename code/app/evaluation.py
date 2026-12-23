"""Evaluation scorer and model-comparison utilities."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .config import CODE_DIR
from .workflow import execute_case


def _extract_numbers(obj: Any) -> list[float]:
    nums: list[float] = []
    if isinstance(obj, bool):
        return nums
    if isinstance(obj, (int, float)):
        nums.append(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            nums.extend(_extract_numbers(v))
    elif isinstance(obj, list):
        for v in obj:
            nums.extend(_extract_numbers(v))
    return nums


def score_case(result: dict[str, Any], expected: dict[str, Any]) -> tuple[float, dict[str, bool]]:
    """Score one result against expected JSON (0.0 to 1.0) plus per-check breakdown."""
    checks: dict[str, bool] = {}
    weights: dict[str, float] = {}

    # Decision (30%)
    checks["decision"] = result.get("decision") == expected.get("decision")
    weights["decision"] = 0.30

    # Reason code (25%)
    exp_reasons = expected.get("reason_code", [])
    if isinstance(exp_reasons, str):
        exp_reasons = [exp_reasons]
    checks["reason_code"] = result.get("reason_code") in exp_reasons
    weights["reason_code"] = 0.25

    # Amount (15%)
    if "amount" in expected and expected["amount"] is not None:
        exp_amt = expected["amount"]
        exp_val = exp_amt.get("value") if isinstance(exp_amt, dict) else exp_amt
        tol = float(exp_amt.get("tolerance", 1.0)) if isinstance(exp_amt, dict) else 1.0
        act_val = result.get("amount")
        checks["amount"] = (
            act_val is not None and exp_val is not None and abs(float(act_val) - float(exp_val)) <= tol
        )
        weights["amount"] = 0.15

    # Citations (15%)
    must_cite = expected.get("must_cite", [])
    if must_cite:
        actual_cites = set(result.get("citations", []))
        checks["citations"] = all(c in actual_cites for c in must_cite)
        weights["citations"] = 0.15

    # needs_human (15%)
    if "needs_human" in expected:
        checks["needs_human"] = bool(result.get("needs_human")) == bool(expected.get("needs_human"))
        weights["needs_human"] = 0.15

    # Optional key_numbers check
    key_numbers = expected.get("key_numbers", [])
    if key_numbers:
        all_nums = _extract_numbers(result)
        ok_nums = True
        for kn in key_numbers:
            target = float(kn["value"] if isinstance(kn, dict) else kn)
            tol = float(kn.get("tolerance", 1.0)) if isinstance(kn, dict) else 1.0
            if not any(abs(n - target) <= tol for n in all_nums):
                ok_nums = False
                break
        checks["key_numbers"] = ok_nums
        weights["key_numbers"] = 0.10

    total_w = sum(weights.values())
    score = sum(weights[k] for k, ok in checks.items() if ok) / total_w if total_w else 0.0
    return round(score, 4), checks


def eval_folder(
    cases_dir: Path,
    *,
    expected_dir: Path | None = None,
    orchestrator_model: str | None = None,
    specialist_model: str | None = None,
    write_out: bool = True,
) -> dict[str, Any]:
    cases_dir = cases_dir.resolve()
    if expected_dir is None:
        candidate = cases_dir / "expected"
        expected_dir = candidate if candidate.is_dir() else cases_dir.parent / "expected"

    per_case: list[dict[str, Any]] = []
    total_ms = 0.0
    total_cost = 0.0
    total_llm_calls = 0

    for case_file in sorted(cases_dir.glob("*.json")):
        case = json.loads(case_file.read_text(encoding="utf-8"))
        expected = json.loads((expected_dir / case_file.name).read_text(encoding="utf-8"))
        checks: dict[str, bool] = {}
        try:
            result = execute_case(
                case,
                auto_approve=True,
                write_mock=write_out,
                orchestrator_model=orchestrator_model,
                specialist_model=specialist_model,
            )
            if write_out:
                out_file = CODE_DIR / "out" / case_file.name
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            score, checks = score_case(result, expected)
            metrics = result.get("metrics") or {}
            total_ms += float(metrics.get("elapsed_ms", 0.0))
            total_cost += float(metrics.get("total_cost_usd", 0.0))
            total_llm_calls += int(metrics.get("llm_calls", 0))
        except Exception as exc:
            print(f"{case['case_id']}: {type(exc).__name__}: {exc}", file=sys.stderr)
            score = 0.0
            checks = {"error": False}
        per_case.append({"case_id": case["case_id"], "score": score, "checks": checks})

    avg_score = round(100 * sum(c["score"] for c in per_case) / len(per_case), 1) if per_case else 0.0
    return {
        "cases": len(per_case),
        "score": avg_score,
        "avg_latency_ms": round(total_ms / len(per_case), 2) if per_case else 0.0,
        "total_cost_usd": round(total_cost, 6),
        "total_llm_calls": total_llm_calls,
        "per_case": per_case,
    }


def compare_models(cases_dir: Path, models: list[str]) -> dict[str, Any]:
    """Run the same evaluation set across multiple models for side-by-side comparison."""
    comparisons: list[dict[str, Any]] = []
    for model in models:
        report = eval_folder(
            cases_dir,
            orchestrator_model=model,
            specialist_model=model,
            write_out=False,
        )
        comparisons.append({"model": model, **report})
    return {"cases_dir": str(cases_dir), "comparisons": comparisons}
