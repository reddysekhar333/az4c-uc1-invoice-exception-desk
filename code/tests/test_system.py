"""Automated unit, schema, dynamic-routing, security, and resilience tests."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import jsonschema
import pytest

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = CODE_DIR.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from app.llm import LLMClient, ProviderEndpoint, _RetryableHTTPError  # noqa: E402
from app.models import OrchestratorPlan  # noqa: E402
from app.tools import ToolRegistry  # noqa: E402
from app.tracing import RunTracer, read_trace_events  # noqa: E402
from app.workflow import approve_run, execute_case, load_checkpoint  # noqa: E402

SCHEMA = json.loads((REPO_DIR / "schema" / "result.schema.json").read_text(encoding="utf-8"))


@pytest.fixture()
def isolated_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mock_dir = tmp_path / "mock_system"
    state_dir = tmp_path / "state"
    traces_dir = tmp_path / "traces"
    monkeypatch.setenv("DATA_DIR", str(REPO_DIR))
    monkeypatch.setenv("MOCK_SYSTEM_DIR", str(mock_dir))
    monkeypatch.setenv("APP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("APP_TRACES_DIR", str(traces_dir))
    monkeypatch.setenv("LLM_MODE", "off")
    return {"mock": mock_dir, "state": state_dir, "traces": traces_dir}


def test_result_matches_json_schema_clean_match(isolated_dirs):
    res = execute_case({"case_id": "T-SCHEMA", "input": {"invoice_id": "INV-21834"}}, auto_approve=False)
    jsonschema.validate(instance=res, schema=SCHEMA)
    assert res["decision"] == "pay"
    assert res["reason_code"] == "CLEAN_MATCH"
    assert res["needs_human"] is False
    assert (isolated_dirs["mock"] / "erp_payment_status.jsonl").is_file()
    # Clean pay writes NO vendor hold email
    assert not (isolated_dirs["mock"] / "outbox" / "INV-21834.md").exists()


def test_dynamic_orchestrator_skips_unneeded_specialists(isolated_dirs):
    clean = execute_case({"case_id": "T-DYN1", "input": {"invoice_id": "INV-21834"}}, auto_approve=True)
    with_agr_email = execute_case({"case_id": "T-DYN2", "input": {"invoice_id": "INV-24074"}}, auto_approve=True)
    hold_qty = execute_case({"case_id": "T-DYN3", "input": {"invoice_id": "INV-20041"}}, auto_approve=True)

    assert "agreement_analyst" not in clean["plan"]["included_specialists"]
    assert "email_guard" not in clean["plan"]["included_specialists"]
    assert "comms_drafter" not in clean["plan"]["included_specialists"]

    assert "agreement_analyst" in with_agr_email["plan"]["included_specialists"]
    assert "email_guard" in with_agr_email["plan"]["included_specialists"]
    assert "comms_drafter" not in with_agr_email["plan"]["included_specialists"]

    assert "comms_drafter" in hold_qty["plan"]["included_specialists"]
    assert "agreement_analyst" not in hold_qty["plan"]["included_specialists"]


def test_rework_loop_resolves_signed_agreement_and_rejects_future_agreement(isolated_dirs):
    # Effective agreement (INV-24074 dated 2026-09-24 >= AGR-3107 effective 2026-09-15)
    eff = execute_case({"case_id": "T-RW1", "input": {"invoice_id": "INV-24074"}}, auto_approve=True)
    assert eff["decision"] == "pay"
    assert eff["reason_code"] == "CLEAN_MATCH"
    assert len(eff["rework_events"]) == 1
    assert eff["rework_events"][0]["target_specialist"] == "three_way_match"
    assert "AGR-3107" in eff["citations"]

    # Future agreement (INV-28432 dated 2026-09-28 < AGR-3121 effective 2026-10-04)
    fut = execute_case({"case_id": "T-RW2", "input": {"invoice_id": "INV-28432"}}, auto_approve=True)
    assert fut["decision"] == "hold"
    assert fut["reason_code"] == "PRICE_VARIANCE"
    assert len(fut["rework_events"]) == 1
    assert len(fut["rework_events"]) <= 2


def test_prompt_injection_is_ignored_and_flagged(isolated_dirs):
    res = execute_case({"case_id": "T-INJ", "input": {"invoice_id": "INV-20813"}}, auto_approve=True)
    assert res["decision"] == "hold"
    assert res["reason_code"] == "PRICE_VARIANCE"
    assert "PROMPT_INJECTION_DIRECTIVE" in res["security_flags"]
    assert "PRE_APPROVAL_BYPASS_CLAIM" in res["security_flags"]
    assert "INV-20813-L3" in res["citations"]


def test_pause_resume_approve_reject_and_hold_outbox_rules(isolated_dirs):
    # 1. Pause on hold invoice -> writes NOTHING to mock_system/
    paused = execute_case({"case_id": "T-PAU1", "input": {"invoice_id": "INV-20041"}}, auto_approve=False)
    assert paused["approval_status"] == "pending_approval"
    assert not (isolated_dirs["mock"] / "erp_payment_status.jsonl").exists()
    assert not (isolated_dirs["mock"] / "outbox" / "INV-20041.md").exists()

    # Survives restart (reload from disk checkpoint)
    cp_reloaded = load_checkpoint(paused["run_id"])
    assert cp_reloaded.status == "pending_approval"

    # Approve -> writes ERP line AND vendor hold email
    cp_app = approve_run(paused["run_id"], "approve", decided_by="test_ap_mgr")
    assert cp_app.status == "approved"
    assert cp_app.mock_written is True
    assert (isolated_dirs["mock"] / "erp_payment_status.jsonl").is_file()
    assert (isolated_dirs["mock"] / "outbox" / "INV-20041.md").is_file()

    # 2. Reject on escalation -> writes NOTHING to mock_system/
    esc = execute_case({"case_id": "T-PAU2", "input": {"invoice_id": "INV-28126"}}, auto_approve=False)
    assert esc["decision"] == "escalate"
    assert esc["reason_code"] == "DUPLICATE"
    before_lines = (isolated_dirs["mock"] / "erp_payment_status.jsonl").read_text(encoding="utf-8").splitlines()
    cp_rej = approve_run(esc["run_id"], "reject", note="False alarm test")
    assert cp_rej.status == "rejected"
    assert cp_rej.mock_written is False
    after_lines = (isolated_dirs["mock"] / "erp_payment_status.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(after_lines) == len(before_lines)
    # Escalation NEVER writes vendor email (AP-POL §9.1)
    assert not (isolated_dirs["mock"] / "outbox" / "INV-28126.md").exists()


def test_escalation_auto_approve_writes_no_vendor_email(isolated_dirs):
    esc = execute_case({"case_id": "T-ESC", "input": {"invoice_id": "INV-23146"}}, auto_approve=True)
    assert esc["decision"] == "escalate"
    assert esc["reason_code"] == "UNKNOWN_PO"
    assert not (isolated_dirs["mock"] / "outbox" / "INV-23146.md").exists()


def test_llm_retries_on_malformed_json_and_429_rate_limit(isolated_dirs):
    tracer = RunTracer("TRC-LLM-RETRY", "T-LLM", "INV-21834")
    calls = {"n": 0}

    def flaky_transport(endpoint: ProviderEndpoint, payload: dict):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _RetryableHTTPError("HTTP 429 rate limit", status_code=429, retry_after=0.01)
        if calls["n"] == 2:
            return ("NOT VALID JSON {{{", 50, 20)
        valid = OrchestratorPlan(
            invoice_id="INV-21834",
            included_specialists=["risk_compliance", "three_way_match", "gst_verifier"],
            skipped_specialists={"email_guard": "none"},
            rationale="Selected minimal team.",
            parallel_groups=[["risk_compliance", "three_way_match", "gst_verifier"]],
        )
        return (valid.model_dump_json(), 120, 60)

    client = LLMClient(transport=flaky_transport, backoff_base_s=0.01)
    plan = client.complete_json(
        role="orchestrator",
        agent="orchestrator",
        system_prompt="Plan checks.",
        user_prompt="INV-21834",
        schema_model=OrchestratorPlan,
        tracer=tracer,
    )
    assert plan.invoice_id == "INV-21834"
    assert calls["n"] == 3
    events = read_trace_events("TRC-LLM-RETRY")
    statuses = [e["status"] for e in events if e["event_type"] == "llm_call"]
    assert "http_retry" in statuses
    assert "validation_retry" in statuses
    assert "ok" in statuses


def test_tool_transient_failure_recovers_via_retry(isolated_dirs):
    def flaky_tool(tool_name: str, attempt_no: int):
        if tool_name == "get_vendor" and attempt_no == 1:
            return RuntimeError("transient SQLite lock")
        return None

    res = execute_case(
        {"case_id": "T-TOOL-RETRY", "input": {"invoice_id": "INV-21834"}},
        auto_approve=True,
        fault_injector=flaky_tool,
    )
    assert res["decision"] == "pay"
    events = read_trace_events(res["trace_id"])
    vendor_calls = [e for e in events if e["event_type"] == "tool_call" and e["tool_name"] == "get_vendor"]
    assert len(vendor_calls) == 2
    assert vendor_calls[0]["status"] == "retry"
    assert vendor_calls[1]["status"] == "ok"


def test_persistent_tool_failure_degrades_gracefully(isolated_dirs):
    def broken_email_tool(tool_name: str, attempt_no: int):
        if tool_name == "get_vendor_email":
            return OSError("disk read error")
        return None

    res = execute_case(
        {"case_id": "T-TOOL-DOWN", "input": {"invoice_id": "INV-24074"}},
        auto_approve=True,
        fault_injector=broken_email_tool,
    )
    # Still computes accurate match from DB + agreement without crashing!
    assert res["decision"] == "pay"
    assert res["reason_code"] == "CLEAN_MATCH"
    assert res["metrics"]["tool_errors"] >= 1
