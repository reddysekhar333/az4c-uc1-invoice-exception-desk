"""Tool registry with retry, fault handling, and automatic trace logging."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from ..config import get_data_dir
from ..tracing import RunTracer
from . import calc_tools, db_tools, doc_tools, security_tools

ToolFn = Callable[..., dict[str, Any]]


class ToolRegistry:
    """Single sanctioned gateway through which all agents access data, docs, and calculations."""

    def __init__(
        self,
        tracer: RunTracer,
        *,
        data_dir: Path | None = None,
        max_retries: int = 2,
        fault_injector: Callable[[str, int], Exception | None] | None = None,
    ) -> None:
        self.tracer = tracer
        self.data_dir = (data_dir or get_data_dir()).resolve()
        self.max_retries = max_retries
        self.fault_injector = fault_injector
        self._attempt_counts: dict[str, int] = {}

        self._tools: dict[str, tuple[str, ToolFn]] = {
            "get_invoice_header": (
                "Fetch invoice header record from SQLite by invoice_id.",
                lambda invoice_id: db_tools.get_invoice_header(self.data_dir, invoice_id),
            ),
            "get_invoice_lines": (
                "Fetch all line items for an invoice ordered by line_no.",
                lambda invoice_id: db_tools.get_invoice_lines(self.data_dir, invoice_id),
            ),
            "get_vendor": (
                "Fetch vendor master record (status, GSTIN, bank change date).",
                lambda vendor_id: db_tools.get_vendor(self.data_dir, vendor_id),
            ),
            "get_purchase_order": (
                "Fetch PO header and PO lines by po_id.",
                lambda po_id: db_tools.get_purchase_order(self.data_dir, po_id),
            ),
            "get_goods_receipts": (
                "Fetch all GRNs and GRN lines recorded for a po_id.",
                lambda po_id: db_tools.get_goods_receipts(self.data_dir, po_id),
            ),
            "get_items": (
                "Fetch item master records (HSN code and authoritative GST rate).",
                lambda item_codes: db_tools.get_items(self.data_dir, item_codes),
            ),
            "find_potential_duplicates": (
                "Search same-vendor invoices with matching total (within INR 0.01) and normalized number or date <= 7d.",
                lambda invoice_id, vendor_id, vendor_invoice_no, invoice_date, total: db_tools.find_potential_duplicates(
                    self.data_dir, invoice_id, vendor_id, vendor_invoice_no, invoice_date, total
                ),
            ),
            "get_payments_for_invoice": (
                "Check payment ledger for a given invoice_id.",
                lambda invoice_id: db_tools.get_payments_for_invoice(self.data_dir, invoice_id),
            ),
            "check_doc_availability": (
                "Check whether a vendor price agreement or covering email exists for this invoice.",
                lambda vendor_id, invoice_id: doc_tools.check_doc_availability(
                    self.data_dir, vendor_id, invoice_id
                ),
            ),
            "get_vendor_agreement": (
                "Read and parse a signed price revision agreement under docs/vendor_agreements/.",
                lambda vendor_id: doc_tools.get_vendor_agreement(self.data_dir, vendor_id),
            ),
            "get_vendor_email": (
                "Read vendor covering email wrapped as untrusted data.",
                lambda invoice_id: doc_tools.get_vendor_email(self.data_dir, invoice_id),
            ),
            "search_policy": (
                "Search AP-POL v4.2 markdown policy and return matching section snippets.",
                lambda query: doc_tools.search_policy(self.data_dir, query),
            ),
            "scan_untrusted_text": (
                "Scan external email or document text for prompt injections, bank change asks, and informal price claims.",
                lambda text, source="unknown": security_tools.scan_untrusted_text(text, source),
            ),
            "compare_price_with_tolerance": (
                "Compare invoiced unit price against expected PO/revised price using exact Decimal +/-2% tolerance.",
                lambda invoiced_price, expected_price: calc_tools.compare_price_with_tolerance(
                    invoiced_price, expected_price
                ),
            ),
            "verify_gst_integrity": (
                "Verify line GST rates against item master and header GST total within INR 1 rounding.",
                lambda lines, item_map, header_gst_amount: calc_tools.verify_gst_integrity(
                    lines, item_map, header_gst_amount
                ),
            ),
            "check_bank_change_window": (
                "Check AP-POL §5.1 bank-account change window (<=30 days before invoice date and total > INR 5,00,000).",
                lambda bank_changed_on, invoice_date, total: calc_tools.check_bank_change_window(
                    bank_changed_on, invoice_date, total
                ),
            ),
        }

    def list_tools(self) -> list[dict[str, str]]:
        return [{"name": name, "description": desc} for name, (desc, _) in self._tools.items()]

    def call(self, tool_name: str, *, agent: str, **kwargs: Any) -> dict[str, Any]:
        """Invoke a tool with bounded retries, safe error envelopes, and full trace logging."""
        if tool_name not in self._tools:
            err = f"Unknown tool: {tool_name}"
            self.tracer.log_tool_call(
                tool_name=tool_name,
                agent=agent,
                args=kwargs,
                latency_ms=0.0,
                status="error",
                error=err,
            )
            return {"ok": False, "error": err, "tool_name": tool_name}

        _, fn = self._tools[tool_name]
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 2):
            t0 = time.perf_counter()
            self._attempt_counts[tool_name] = self._attempt_counts.get(tool_name, 0) + 1
            try:
                if self.fault_injector is not None:
                    injected = self.fault_injector(tool_name, self._attempt_counts[tool_name])
                    if injected is not None:
                        raise injected
                result = fn(**kwargs)
                latency_ms = (time.perf_counter() - t0) * 1000
                summary = _summarize_result(result)
                self.tracer.log_tool_call(
                    tool_name=tool_name,
                    agent=agent,
                    args=_safe_args(kwargs),
                    latency_ms=latency_ms,
                    status="ok",
                    attempt=attempt,
                    result_summary=summary,
                )
                return {"ok": True, "data": result, "tool_name": tool_name}
            except Exception as exc:
                last_err = exc
                latency_ms = (time.perf_counter() - t0) * 1000
                self.tracer.log_tool_call(
                    tool_name=tool_name,
                    agent=agent,
                    args=_safe_args(kwargs),
                    latency_ms=latency_ms,
                    status="retry" if attempt <= self.max_retries else "error",
                    attempt=attempt,
                    error=f"{type(exc).__name__}: {exc}",
                )
                if attempt <= self.max_retries:
                    time.sleep(0.05 * attempt)

        return {
            "ok": False,
            "error": f"{type(last_err).__name__}: {last_err}",
            "tool_name": tool_name,
        }


def _safe_args(kwargs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in kwargs.items():
        if isinstance(v, str) and len(v) > 160:
            out[k] = v[:160] + "..."
        elif isinstance(v, (list, dict)):
            s = str(v)
            out[k] = v if len(s) <= 200 else f"<{type(v).__name__} len={len(v)}>"
        else:
            out[k] = v
    return out


def _summarize_result(result: Any) -> str:
    if isinstance(result, dict):
        if "found" in result:
            return f"found={result['found']} keys={list(result.keys())[:6]}"
        return f"keys={list(result.keys())[:8]}"
    if isinstance(result, list):
        return f"list len={len(result)}"
    return str(result)[:160]
