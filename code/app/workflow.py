"""End-to-end workflow execution, durable pause/resume checkpoints, and mock ERP writes."""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Callable

from .agents.orchestrator import InvoiceOrchestrator
from .config import get_data_dir, get_mock_system_dir, get_state_dir
from .llm import LLMClient
from .models import ApprovalStatus, InvoiceResult, RunCheckpoint, VendorEmailDraft
from .tools import ToolRegistry
from .tracing import RunTracer, utc_now_iso


def _runs_dir() -> Path:
    d = get_state_dir() / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _checkpoint_path(run_id: str) -> Path:
    return _runs_dir() / f"{run_id}.json"


def save_checkpoint(cp: RunCheckpoint) -> Path:
    path = _checkpoint_path(cp.run_id)
    path.write_text(cp.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_checkpoint(run_id: str) -> RunCheckpoint:
    path = _checkpoint_path(run_id)
    if not path.is_file():
        raise FileNotFoundError(f"No saved run checkpoint found for run_id='{run_id}' at {path}")
    return RunCheckpoint.model_validate_json(path.read_text(encoding="utf-8"))


def list_checkpoints(status_filter: str | None = None) -> list[RunCheckpoint]:
    out: list[RunCheckpoint] = []
    for f in sorted(_runs_dir().glob("*.json"), reverse=True):
        try:
            cp = RunCheckpoint.model_validate_json(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if status_filter is None or cp.status == status_filter:
            out.append(cp)
    return out


def write_mock_system(
    result: InvoiceResult,
    email_draft: VendorEmailDraft | None,
    *,
    approved_by: str,
    mock_dir: Path | None = None,
) -> dict[str, str]:
    """Commit final approved decision to mock_system/erp_payment_status.jsonl (+ outbox for holds only)."""
    target = (mock_dir or get_mock_system_dir()).resolve()
    target.mkdir(parents=True, exist_ok=True)

    erp_file = target / "erp_payment_status.jsonl"
    record = {
        "invoice_id": result.invoice_id,
        "case_id": result.case_id,
        "run_id": result.run_id,
        "trace_id": result.trace_id,
        "status": result.decision,
        "reason_code": result.reason_code,
        "other_reasons": result.other_reasons,
        "amount": result.amount,
        "needs_human": result.needs_human,
        "approved_by": approved_by,
        "decided_at": utc_now_iso(),
    }
    with erp_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    written = {"erp_file": str(erp_file)}
    # AP-POL §9.1: Vendor email written ONLY when decision == "hold" (never for escalations or pay)
    if result.decision == "hold" and email_draft is not None and result.invoice_id:
        outbox = target / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        mail_file = outbox / f"{result.invoice_id}.md"
        mail_file.write_text(email_draft.body_markdown, encoding="utf-8")
        written["outbox_file"] = str(mail_file)
    return written


def execute_case(
    case: dict[str, Any],
    *,
    auto_approve: bool = False,
    data_dir: Path | None = None,
    mock_dir: Path | None = None,
    write_mock: bool = True,
    llm_client: LLMClient | None = None,
    orchestrator_model: str | None = None,
    specialist_model: str | None = None,
    fault_injector: Callable[[str, int], Exception | None] | None = None,
) -> dict[str, Any]:
    """Run one case end-to-end; pause with durable checkpoint when needs_human and not auto_approve."""
    case_id = str(case["case_id"])
    invoice_id = str(case["input"]["invoice_id"])
    short = uuid.uuid4().hex[:8]
    run_id = f"RUN-{case_id}-{short}"
    trace_id = f"TRC-{case_id}-{short}"

    tracer = RunTracer(trace_id=trace_id, case_id=case_id, invoice_id=invoice_id)
    tools = ToolRegistry(
        tracer,
        data_dir=data_dir or get_data_dir(),
        fault_injector=fault_injector,
    )
    llm = llm_client or LLMClient(
        orchestrator_model=orchestrator_model,
        specialist_model=specialist_model,
    )
    orchestrator = InvoiceOrchestrator(tools=tools, llm=llm, tracer=tracer)

    result, email_draft = orchestrator.run(case_id=case_id, invoice_id=invoice_id, run_id=run_id)
    now = utc_now_iso()

    mock_written = False
    if not result.needs_human or auto_approve:
        status: ApprovalStatus = "auto_approved" if (auto_approve or not result.needs_human) else "approved"
        result.approval_status = status
        if write_mock:
            written = write_mock_system(
                result,
                email_draft,
                approved_by="auto_approve" if result.needs_human else "system_policy",
                mock_dir=mock_dir,
            )
            mock_written = True
            tracer.log_event("mock_system_written", written)
        final_metrics = tracer.close(status)
    else:
        result.approval_status = "pending_approval"
        tracer.log_event(
            "paused_for_approval",
            {"run_id": run_id, "decision": result.decision, "reason_code": result.reason_code},
        )
        final_metrics = tracer.close("pending_approval")

    result.metrics = final_metrics

    checkpoint = RunCheckpoint(
        run_id=run_id,
        trace_id=trace_id,
        case_id=case_id,
        invoice_id=invoice_id,
        status=result.approval_status,
        created_at=now,
        updated_at=now,
        result=result,
        email_draft=email_draft,
        mock_written=mock_written,
    )
    save_checkpoint(checkpoint)
    return result.model_dump()


def approve_run(
    run_id: str,
    action: str,
    *,
    decision_override: str | None = None,
    reason_override: str | None = None,
    note: str | None = None,
    decided_by: str = "ap_manager",
    mock_dir: Path | None = None,
) -> RunCheckpoint:
    """Resume a paused run across process restarts and apply approve / reject / change."""
    if action not in ("approve", "reject", "change"):
        raise ValueError(f"Unsupported action '{action}'; expected approve, reject, or change.")

    cp = load_checkpoint(run_id)
    if cp.mock_written:
        raise RuntimeError(f"Run '{run_id}' has already been committed to mock_system/.")

    now = utc_now_iso()
    tracer = RunTracer(trace_id=cp.trace_id, case_id=cp.case_id, invoice_id=cp.invoice_id)

    if action == "reject":
        cp.status = "rejected"
        cp.result.approval_status = "rejected"
        cp.human_action = "reject"
        cp.human_note = note or "Rejected by AP manager; no ERP record written."
        cp.decided_by = decided_by
        cp.updated_at = now
        cp.mock_written = False
        tracer.log_event(
            "approval_decision",
            {"run_id": run_id, "action": "reject", "decided_by": decided_by, "note": cp.human_note},
        )
        save_checkpoint(cp)
        return cp

    if action == "change":
        if decision_override:
            if decision_override not in ("pay", "hold", "escalate"):
                raise ValueError("decision_override must be pay, hold, or escalate.")
            cp.result.decision = decision_override  # type: ignore[assignment]
        if reason_override:
            cp.result.reason_code = reason_override  # type: ignore[assignment]
        cp.status = "changed"
        cp.result.approval_status = "changed"
        cp.human_action = "change"
        cp.human_note = note or f"Overridden to {cp.result.decision}/{cp.result.reason_code}"
    else:
        cp.status = "approved"
        cp.result.approval_status = "approved"
        cp.human_action = "approve"
        cp.human_note = note or "Approved by AP manager."

    cp.decided_by = decided_by
    cp.updated_at = now

    written = write_mock_system(
        cp.result,
        cp.email_draft if cp.result.decision == "hold" else None,
        approved_by=decided_by,
        mock_dir=mock_dir,
    )
    cp.mock_written = True
    tracer.log_event(
        "approval_decision",
        {
            "run_id": run_id,
            "action": action,
            "decided_by": decided_by,
            "final_decision": cp.result.decision,
            "final_reason_code": cp.result.reason_code,
            "note": cp.human_note,
            "mock_system": written,
        },
    )
    save_checkpoint(cp)
    return cp
