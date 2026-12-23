"""Pydantic data models for agent planning, findings, checkpoints, and results."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

DecisionType = Literal["pay", "hold", "escalate"]
ReasonCodeType = Literal[
    "CLEAN_MATCH",
    "QTY_SHORT",
    "PRICE_VARIANCE",
    "GST_MISMATCH",
    "DUPLICATE",
    "BANK_CHANGE_RISK",
    "VENDOR_BLOCKED",
    "MISSING_GRN",
    "UNKNOWN_PO",
]
SpecialistName = Literal[
    "risk_compliance",
    "agreement_analyst",
    "three_way_match",
    "gst_verifier",
    "email_guard",
    "comms_drafter",
]
ApprovalStatus = Literal["auto_approved", "pending_approval", "approved", "rejected", "changed"]


class OrchestratorPlan(BaseModel):
    """Execution plan emitted by the Orchestrator agent."""

    invoice_id: str
    included_specialists: list[SpecialistName] = Field(default_factory=list)
    skipped_specialists: dict[str, str] = Field(default_factory=dict)
    rationale: str
    parallel_groups: list[list[SpecialistName]] = Field(default_factory=list)
    planning_mode: Literal["llm", "deterministic_fallback"] = "deterministic_fallback"


class FindingIssue(BaseModel):
    """A single policy exception or check failure detected by a specialist."""

    reason_code: ReasonCodeType
    severity: Literal["escalate", "hold", "info"]
    summary: str
    line_id: str | None = None
    expected: Any = None
    actual: Any = None
    citations: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SpecialistOutput(BaseModel):
    """Validated structured output returned by each specialist agent."""

    specialist: SpecialistName
    status: Literal["ok", "partial", "error"] = "ok"
    summary: str
    issues: list[FindingIssue] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    facts: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    agent_mode: Literal["llm", "deterministic_fallback"] = "deterministic_fallback"


class ReworkEvent(BaseModel):
    """Record of an orchestrator-initiated rework round when specialists disagree."""

    round_no: int
    trigger: str
    target_specialist: SpecialistName
    instruction: str
    resolution: str


class VendorEmailDraft(BaseModel):
    """Draft hold notification email (only created for decision == 'hold')."""

    invoice_id: str
    to_email: str
    subject: str
    body_markdown: str
    requested_action: str


class InvoiceResult(BaseModel):
    """Exact result format conforming to schema/result.schema.json."""

    case_id: str
    decision: DecisionType
    reason_code: ReasonCodeType
    amount: float | None
    citations: list[str] = Field(default_factory=list)
    needs_human: bool
    trace_id: str
    other_reasons: list[str] = Field(default_factory=list)
    lines: list[dict[str, Any]] = Field(default_factory=list)
    # Helpful extra metadata allowed by additionalProperties: true
    run_id: str | None = None
    invoice_id: str | None = None
    vendor_id: str | None = None
    vendor_name: str | None = None
    po_id: str | None = None
    approval_status: ApprovalStatus = "auto_approved"
    summary: str = ""
    plan: dict[str, Any] | None = None
    rework_events: list[dict[str, Any]] = Field(default_factory=list)
    security_flags: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    email_draft_preview: str | None = None


class RunCheckpoint(BaseModel):
    """Persisted run state enabling durable pause/resume across process restarts."""

    run_id: str
    trace_id: str
    case_id: str
    invoice_id: str
    status: ApprovalStatus
    created_at: str
    updated_at: str
    result: InvoiceResult
    email_draft: VendorEmailDraft | None = None
    human_action: str | None = None
    human_note: str | None = None
    decided_by: str | None = None
    mock_written: bool = False
