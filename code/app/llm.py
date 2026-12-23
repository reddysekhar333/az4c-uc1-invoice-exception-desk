"""Dual-provider LLM client (Groq + Google Gemini) with retries, backoff, failover, and Pydantic validation."""
from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .config import MAX_HTTP_RETRIES, MAX_VALIDATION_RETRIES, get_llm_settings
from .tracing import RunTracer

T = TypeVar("T", bound=BaseModel)


class LLMUnavailableError(RuntimeError):
    """Raised when no LLM provider is configured or all providers fail."""


@dataclass(frozen=True)
class ProviderEndpoint:
    provider: str  # "groq" | "gemini"
    model: str
    base_url: str  # OpenAI-compatible chat completions base URL
    api_key: str


def _infer_provider(model: str) -> str:
    m = model.lower()
    if m.startswith("gemini") or m.startswith("gemma"):
        return "gemini"
    return "groq"


def resolve_endpoints(
    role: str,
    model_override: str | None = None,
) -> list[ProviderEndpoint]:
    """Build ordered primary + failover provider endpoints using only sanctioned env vars."""
    settings = get_llm_settings()
    if settings["llm_mode"] == "off":
        return []

    groq_key = settings["groq_api_key"]
    gemini_key = settings["gemini_api_key"]
    groq_base = f"{settings['groq_base_url']}/openai/v1"
    gemini_base = f"{settings['gemini_base_url']}/v1beta/openai"

    default_groq = "openai/gpt-oss-120b" if role == "orchestrator" else "llama-3.3-70b-versatile"
    default_gemini = "gemini-2.5-flash" if role == "orchestrator" else "gemini-2.5-flash-lite"

    chosen = model_override or (
        settings["orchestrator_model"] if role == "orchestrator" else settings["specialist_model"]
    )

    endpoints: list[ProviderEndpoint] = []
    if chosen:
        pref = _infer_provider(chosen)
        if pref == "groq" and groq_key:
            endpoints.append(ProviderEndpoint("groq", chosen, groq_base, groq_key))
        elif pref == "gemini" and gemini_key:
            endpoints.append(ProviderEndpoint("gemini", chosen, gemini_base, gemini_key))
        # Failover to the other provider if available
        if pref == "groq" and gemini_key:
            endpoints.append(ProviderEndpoint("gemini", default_gemini, gemini_base, gemini_key))
        elif pref == "gemini" and groq_key:
            endpoints.append(ProviderEndpoint("groq", default_groq, groq_base, groq_key))
        return endpoints

    # Default strategy: use different models/providers for orchestrator vs specialists to avoid rate limits
    if role == "orchestrator":
        if groq_key:
            endpoints.append(ProviderEndpoint("groq", default_groq, groq_base, groq_key))
        if gemini_key:
            endpoints.append(ProviderEndpoint("gemini", default_gemini, gemini_base, gemini_key))
    else:
        if gemini_key:
            endpoints.append(ProviderEndpoint("gemini", default_gemini, gemini_base, gemini_key))
        if groq_key:
            endpoints.append(ProviderEndpoint("groq", default_groq, groq_base, groq_key))
    return endpoints


def extract_json_object(raw_text: str) -> str:
    """Extract a JSON object from raw model output (handles markdown fences or chatter)."""
    text = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence:
        return fence.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


class LLMClient:
    """OpenAI-compatible client for Groq & Gemini with rate-limit backoff, failover, and schema validation."""

    def __init__(
        self,
        *,
        transport: Callable[[ProviderEndpoint, dict[str, Any]], tuple[str, int, int]] | None = None,
        timeout_s: float = 30.0,
        backoff_base_s: float = 0.8,
        orchestrator_model: str | None = None,
        specialist_model: str | None = None,
    ) -> None:
        self._transport = transport
        self.timeout_s = timeout_s
        self.backoff_base_s = backoff_base_s
        self.orchestrator_model = orchestrator_model
        self.specialist_model = specialist_model

    def has_configured_provider(self, role: str = "orchestrator") -> bool:
        if self._transport is not None:
            return True
        override = self.orchestrator_model if role == "orchestrator" else self.specialist_model
        return len(resolve_endpoints(role, override)) > 0

    def _default_post(
        self,
        endpoint: ProviderEndpoint,
        payload: dict[str, Any],
    ) -> tuple[str, int, int]:
        url = f"{endpoint.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {endpoint.api_key}",
            "Content-Type": "application/json",
        }
        with httpx.Client(timeout=self.timeout_s) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = resp.headers.get("Retry-After")
            raise _RetryableHTTPError(
                f"HTTP {resp.status_code} from {endpoint.provider}: {resp.text[:200]}",
                status_code=resp.status_code,
                retry_after=float(retry_after) if retry_after and retry_after.replace(".", "").isdigit() else None,
            )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"HTTP {resp.status_code} from {endpoint.provider}: {resp.text[:240]}"
            )
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        usage = data.get("usage") or {}
        return (
            content if isinstance(content, str) else json.dumps(content),
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )

    def complete_json(
        self,
        *,
        role: str,
        agent: str,
        system_prompt: str,
        user_prompt: str,
        schema_model: type[T],
        tracer: RunTracer,
        temperature: float = 0.0,
    ) -> T:
        """Call LLM expecting JSON matching schema_model; retry on invalid JSON/schema and 429/5xx."""
        override = self.orchestrator_model if role == "orchestrator" else self.specialist_model
        endpoints = resolve_endpoints(role, override)
        if not endpoints and self._transport is not None:
            endpoints = [ProviderEndpoint("mock", "mock-llm", "https://mock.local", "mock")]
        if not endpoints:
            tracer.log_llm_call(
                agent=agent,
                provider="deterministic",
                model="deterministic-local",
                latency_ms=0.0,
                prompt_tokens=0,
                completion_tokens=0,
                status="skipped_no_api_key",
                error="No GROQ_API_KEY or GEMINI_API_KEY configured",
                prompt_preview=user_prompt,
            )
            raise LLMUnavailableError("No LLM provider key configured.")

        schema_json = json.dumps(schema_model.model_json_schema(), ensure_ascii=False)
        messages: list[dict[str, str]] = [
            {
                "role": "system",
                "content": (
                    f"{system_prompt}\n\n"
                    "Respond ONLY with a valid JSON object matching this JSON Schema (no markdown):\n"
                    f"{schema_json}"
                ),
            },
            {"role": "user", "content": user_prompt},
        ]

        last_err: Exception | None = None
        for endpoint in endpoints:
            current_messages = list(messages)
            for val_attempt in range(1, MAX_VALIDATION_RETRIES + 2):
                payload: dict[str, Any] = {
                    "model": endpoint.model,
                    "messages": current_messages,
                    "temperature": temperature,
                    "response_format": {"type": "json_object"},
                }
                raw_text = ""
                prompt_toks = 0
                comp_toks = 0
                t0 = time.perf_counter()
                http_ok = False
                for http_attempt in range(1, MAX_HTTP_RETRIES + 1):
                    try:
                        caller = self._transport or self._default_post
                        raw_text, prompt_toks, comp_toks = caller(endpoint, payload)
                        http_ok = True
                        break
                    except _RetryableHTTPError as exc:
                        last_err = exc
                        tracer.log_llm_call(
                            agent=agent,
                            provider=endpoint.provider,
                            model=endpoint.model,
                            latency_ms=(time.perf_counter() - t0) * 1000,
                            prompt_tokens=0,
                            completion_tokens=0,
                            status="http_retry",
                            attempt=http_attempt,
                            error=str(exc),
                            prompt_preview=user_prompt,
                        )
                        if http_attempt < MAX_HTTP_RETRIES:
                            delay = exc.retry_after or (
                                self.backoff_base_s * (2 ** (http_attempt - 1))
                                + random.uniform(0, 0.25)
                            )
                            time.sleep(min(delay, 8.0))
                    except Exception as exc:
                        last_err = exc
                        tracer.log_llm_call(
                            agent=agent,
                            provider=endpoint.provider,
                            model=endpoint.model,
                            latency_ms=(time.perf_counter() - t0) * 1000,
                            prompt_tokens=0,
                            completion_tokens=0,
                            status="http_error",
                            attempt=http_attempt,
                            error=str(exc),
                            prompt_preview=user_prompt,
                        )
                        break  # Non-retryable -> failover to next endpoint
                if not http_ok:
                    break

                # Validate JSON against Pydantic schema
                try:
                    extracted = extract_json_object(raw_text)
                    parsed = json.loads(extracted)
                    validated = schema_model.model_validate(parsed)
                    tracer.log_llm_call(
                        agent=agent,
                        provider=endpoint.provider,
                        model=endpoint.model,
                        latency_ms=(time.perf_counter() - t0) * 1000,
                        prompt_tokens=prompt_toks,
                        completion_tokens=comp_toks,
                        status="ok",
                        attempt=val_attempt,
                        prompt_preview=user_prompt,
                        response_preview=raw_text,
                    )
                    return validated
                except (json.JSONDecodeError, ValidationError) as exc:
                    last_err = exc
                    tracer.log_llm_call(
                        agent=agent,
                        provider=endpoint.provider,
                        model=endpoint.model,
                        latency_ms=(time.perf_counter() - t0) * 1000,
                        prompt_tokens=prompt_toks,
                        completion_tokens=comp_toks,
                        status="validation_retry",
                        attempt=val_attempt,
                        error=str(exc)[:300],
                        prompt_preview=user_prompt,
                        response_preview=raw_text,
                    )
                    if val_attempt <= MAX_VALIDATION_RETRIES:
                        current_messages.append({"role": "assistant", "content": raw_text})
                        current_messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"Your JSON failed validation:\n{str(exc)[:500]}\n"
                                    "Return ONLY a corrected JSON object matching the schema."
                                ),
                            }
                        )
                    else:
                        break
        raise LLMUnavailableError(f"All LLM attempts failed for {agent}: {last_err}")


class _RetryableHTTPError(RuntimeError):
    def __init__(self, message: str, status_code: int, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
