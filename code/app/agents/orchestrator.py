"""Orchestrator Agent: dynamic planning, parallel execution, disagreement rework (<=2), synthesis."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from typing import Any

from ..config import (
    HIGH_VALUE_THRESHOLD,
    MAX_REWORK_ROUNDS,
    REASON_POLICY_SECTION,
    REASON_PRECEDENCE,
    REASON_TO_DECISION,
)
from ..llm import LLMClient, LLMUnavailableError
from ..models import (
    FindingIssue,
    InvoiceResult,
    OrchestratorPlan,
    ReworkEvent,
    SpecialistName,
    SpecialistOutput,
    VendorEmailDraft,
)
from ..tools import ToolRegistry
from ..tracing import RunTracer
from . import specialists


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


class InvoiceOrchestrator:
    """Leads the specialist team with real dynamic routing and bounded rework."""

    def __init__(self, tools: ToolRegistry, llm: LLMClient, tracer: RunTracer) -> None:
        self.tools = tools
        self.llm = llm
        self.tracer = tracer

    def _build_plan(
        self,
        invoice: dict[str, Any],
        doc_avail: dict[str, Any],
    ) -> OrchestratorPlan:
        """Dynamically select only the specialists relevant to this invoice."""
        invoice_id = invoice["invoice_id"]
        has_agr = bool(doc_avail.get("has_vendor_agreement"))
        has_email = bool(doc_avail.get("has_vendor_email"))
        has_po = bool(invoice.get("po_id"))

        included: list[SpecialistName] = ["risk_compliance"]
        skipped: dict[str, str] = {}

        if has_po:
            included.append("three_way_match")
            included.append("gst_verifier")
        else:
            skipped["three_way_match"] = "Invoice has no PO reference (cannot 3-way match)."
            skipped["gst_verifier"] = "Skipped initially because no PO reference is present."

        if has_agr:
            included.append("agreement_analyst")
        else:
            skipped["agreement_analyst"] = f"No signed price agreement file for vendor {invoice['vendor_id']}."

        if has_email:
            included.append("email_guard")
        else:
            skipped["email_guard"] = f"No covering email file for invoice {invoice_id}."

        skipped["comms_drafter"] = "Conditional: runs only if final decision is 'hold' (AP-POL §9.1)."

        default_plan = OrchestratorPlan(
            invoice_id=invoice_id,
            included_specialists=included,
            skipped_specialists=skipped,
            rationale=(
                f"Selected {len(included)} parallel check specialist(s) based on intake signals "
                f"(has_po={has_po}, has_agreement={has_agr}, has_email={has_email}). "
                f"Skipped unnecessary specialists to save cost and latency."
            ),
            parallel_groups=[list(included)],
            planning_mode="deterministic_fallback",
        )

        if not self.llm.has_configured_provider("orchestrator"):
            return default_plan

        try:
            llm_plan = self.llm.complete_json(
                role="orchestrator",
                agent="orchestrator",
                system_prompt=(
                    "You are the AP Orchestrator Agent at Kestrel Auto Components Pvt Ltd. "
                    "Choose the specialist agents needed to verify this invoice efficiently. "
                    "Rules: always include 'risk_compliance'. Include 'three_way_match' and 'gst_verifier' when po_id is present. "
                    "Include 'agreement_analyst' ONLY if has_vendor_agreement is true. "
                    "Include 'email_guard' ONLY if has_vendor_email is true. "
                    "Do NOT include 'comms_drafter' in the initial plan (it runs conditionally only for holds). "
                    "Explain every skipped specialist."
                ),
                user_prompt=(
                    f"Invoice intake: {invoice}\n"
                    f"Document availability: {doc_avail}\n"
                    f"Candidate specialists: risk_compliance, three_way_match, gst_verifier, agreement_analyst, email_guard"
                ),
                schema_model=OrchestratorPlan,
                tracer=self.tracer,
            )
            # Enforce safety invariants on LLM-chosen plan
            safe_included: list[SpecialistName] = list(dict.fromkeys(llm_plan.included_specialists))
            if "risk_compliance" not in safe_included:
                safe_included.insert(0, "risk_compliance")
            if has_po:
                for req in ("three_way_match", "gst_verifier"):
                    if req not in safe_included:
                        safe_included.append(req)
            if has_agr and "agreement_analyst" not in safe_included:
                safe_included.append("agreement_analyst")
            if has_email and "email_guard" not in safe_included:
                safe_included.append("email_guard")
            safe_included = [s for s in safe_included if s != "comms_drafter"]

            safe_skipped = {k: v for k, v in llm_plan.skipped_specialists.items() if k not in safe_included}
            if not has_agr and "agreement_analyst" not in safe_skipped:
                safe_skipped["agreement_analyst"] = skipped["agreement_analyst"]
            if not has_email and "email_guard" not in safe_skipped:
                safe_skipped["email_guard"] = skipped["email_guard"]
            safe_skipped["comms_drafter"] = skipped["comms_drafter"]

            return OrchestratorPlan(
                invoice_id=invoice_id,
                included_specialists=safe_included,
                skipped_specialists=safe_skipped,
                rationale=llm_plan.rationale,
                parallel_groups=[list(safe_included)],
                planning_mode="llm",
            )
        except LLMUnavailableError:
            return default_plan

    def _run_specialist(
        self,
        name: SpecialistName,
        invoice: dict[str, Any],
        agreement_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> SpecialistOutput:
        if name == "risk_compliance":
            return specialists.run_risk_compliance(invoice, self.tools, self.llm, self.tracer)
        if name == "agreement_analyst":
            return specialists.run_agreement_analyst(invoice, self.tools, self.llm, self.tracer)
        if name == "three_way_match":
            return specialists.run_three_way_match(
                invoice,
                self.tools,
                self.llm,
                self.tracer,
                agreement_overrides=agreement_overrides,
            )
        if name == "gst_verifier":
            return specialists.run_gst_verifier(invoice, self.tools, self.llm, self.tracer)
        if name == "email_guard":
            return specialists.run_email_guard(invoice, self.tools, self.llm, self.tracer)
        raise ValueError(f"Unsupported specialist: {name}")

    def _run_parallel_group(
        self,
        group: list[SpecialistName],
        invoice: dict[str, Any],
    ) -> dict[str, SpecialistOutput]:
        outputs: dict[str, SpecialistOutput] = {}
        if len(group) == 1:
            name = group[0]
            outputs[name] = self._run_specialist(name, invoice)
            return outputs

        self.tracer.log_event(
            "parallel_dispatch",
            {"specialists": list(group), "count": len(group)},
        )
        with ThreadPoolExecutor(max_workers=min(5, len(group))) as pool:
            future_map = {
                pool.submit(self._run_specialist, name, invoice): name
                for name in group
            }
            for fut in as_completed(future_map):
                name = future_map[fut]
                try:
                    outputs[name] = fut.result()
                except Exception as exc:
                    outputs[name] = SpecialistOutput(
                        specialist=name,
                        status="error",
                        summary=f"Specialist {name} crashed unexpectedly: {type(exc).__name__}: {exc}",
                        warnings=[f"{type(exc).__name__}: {exc}"],
                    )
        return outputs

    def run(
        self,
        case_id: str,
        invoice_id: str,
        *,
        run_id: str,
    ) -> tuple[InvoiceResult, VendorEmailDraft | None]:
        # Step 1: Intake via tools only
        hdr_res = self.tools.call("get_invoice_header", agent="orchestrator", invoice_id=invoice_id)
        if not hdr_res["ok"] or not hdr_res["data"].get("found"):
            err = (
                hdr_res.get("error")
                if not hdr_res["ok"]
                else f"Invoice {invoice_id} not found in database."
            )
            result = InvoiceResult(
                case_id=case_id,
                run_id=run_id,
                invoice_id=invoice_id,
                decision="escalate",
                reason_code="UNKNOWN_PO",
                amount=None,
                citations=[invoice_id, "AP-POL §6.3"],
                needs_human=True,
                trace_id=self.tracer.trace_id,
                summary=f"Unable to load invoice record: {err}",
            )
            return result, None

        invoice = hdr_res["data"]["invoice"]
        doc_res = self.tools.call(
            "check_doc_availability",
            agent="orchestrator",
            vendor_id=invoice["vendor_id"],
            invoice_id=invoice_id,
        )
        doc_avail = doc_res["data"] if doc_res["ok"] else {
            "has_vendor_agreement": False,
            "has_vendor_email": False,
        }

        # Step 2: Dynamic Orchestrator Plan
        plan = self._build_plan(invoice, doc_avail)
        self.tracer.log_event("orchestrator_plan", plan.model_dump())

        # Step 3: Run independent specialists concurrently
        outputs: dict[str, SpecialistOutput] = {}
        for group in plan.parallel_groups:
            outputs.update(self._run_parallel_group(group, invoice))

        # Step 4: Cross-check disagreements & bounded rework loop (max 2 rounds)
        rework_events: list[ReworkEvent] = []
        round_no = 0

        twm = outputs.get("three_way_match")
        agr = outputs.get("agreement_analyst")
        eml = outputs.get("email_guard")

        # Conflict A: Email references an AGR-xxxx ID, but agreement_analyst didn't run
        if (
            round_no < MAX_REWORK_ROUNDS
            and eml is not None
            and eml.facts.get("referenced_agreements")
            and agr is None
        ):
            round_no += 1
            ref_list = eml.facts["referenced_agreements"]
            agr = self._run_specialist("agreement_analyst", invoice)
            outputs["agreement_analyst"] = agr
            resolution = (
                f"Found signed agreement {agr.facts.get('agreement_id')}."
                if agr.facts.get("found")
                else f"No signed agreement found in vendor_agreements/ for email reference(s) {ref_list}; PO price remains authoritative (AP-POL §3.4)."
            )
            ev = ReworkEvent(
                round_no=round_no,
                trigger=f"email_guard saw referenced agreement(s) {ref_list} not yet checked.",
                target_specialist="agreement_analyst",
                instruction="Verify whether a signed price revision agreement exists on file.",
                resolution=resolution,
            )
            rework_events.append(ev)
            self.tracer.log_rework(round_no, ev.trigger, ev.target_specialist, ev.resolution)

        # Conflict B: three_way_match flagged PRICE_VARIANCE while agreement_analyst has signed revisions
        if (
            round_no < MAX_REWORK_ROUNDS
            and twm is not None
            and agr is not None
            and agr.facts.get("found")
            and any(i.reason_code == "PRICE_VARIANCE" for i in twm.issues)
        ):
            applicable = agr.facts.get("applicable_items", {})
            future = agr.facts.get("future_items", {})
            price_items = {
                la["item_code"]
                for la in twm.facts.get("line_assessments", [])
                if "PRICE_VARIANCE" in la.get("line_issues", [])
            }
            matching_applicable = {k: v for k, v in applicable.items() if k in price_items}
            matching_future = {k: v for k, v in future.items() if k in price_items}

            if matching_applicable:
                round_no += 1
                twm_new = self._run_specialist(
                    "three_way_match",
                    invoice,
                    agreement_overrides=matching_applicable,
                )
                outputs["three_way_match"] = twm_new
                still_price_var = any(i.reason_code == "PRICE_VARIANCE" for i in twm_new.issues)
                resolution = (
                    f"Re-ran three_way_match with signed agreement {agr.facts.get('agreement_id')} "
                    f"for {sorted(matching_applicable.keys())}: "
                    f"{'PRICE_VARIANCE resolved to match!' if not still_price_var else 'PRICE_VARIANCE persists even against revised price.'}"
                )
                ev = ReworkEvent(
                    round_no=round_no,
                    trigger=(
                        f"Disagreement: three_way_match flagged PRICE_VARIANCE on {sorted(matching_applicable.keys())} "
                        f"using PO price, while agreement_analyst found effective signed agreement {agr.facts.get('agreement_id')}."
                    ),
                    target_specialist="three_way_match",
                    instruction=f"Re-evaluate price tolerance using signed revised prices from {agr.facts.get('agreement_id')}.",
                    resolution=resolution,
                )
                rework_events.append(ev)
                self.tracer.log_rework(round_no, ev.trigger, ev.target_specialist, ev.resolution)
                twm = twm_new
            elif matching_future:
                round_no += 1
                eff_dates = {k: v.get("effective_from") for k, v in matching_future.items()}
                ev = ReworkEvent(
                    round_no=round_no,
                    trigger=(
                        f"Disagreement checked: {agr.facts.get('agreement_id')} exists for {sorted(matching_future.keys())} "
                        f"but effective date(s) {eff_dates} are AFTER invoice date {invoice['invoice_date']}."
                    ),
                    target_specialist="three_way_match",
                    instruction="Confirm PO price remains binding prior to agreement effective date (AP-POL §3.4).",
                    resolution="PO price retained; PRICE_VARIANCE confirmed as hold.",
                )
                rework_events.append(ev)
                self.tracer.log_rework(round_no, ev.trigger, ev.target_specialist, ev.resolution)

        # Step 5: Aggregate all findings, citations, and security flags
        all_issues: list[FindingIssue] = []
        all_citations: list[str] = [invoice_id]
        if invoice.get("po_id"):
            all_citations.append(invoice["po_id"])
        security_flags: list[str] = []

        for name in ("risk_compliance", "agreement_analyst", "three_way_match", "gst_verifier", "email_guard"):
            out = outputs.get(name)
            if not out:
                continue
            all_issues.extend(out.issues)
            all_citations.extend(out.citations)
            if name == "email_guard":
                security_flags.extend(out.facts.get("security_flags", []))
                if out.facts.get("informal_claims"):
                    all_citations.append("AP-POL §3.4")

        # Determine ordered unique reason codes per AP-POL §7.1 precedence
        present_reasons = {iss.reason_code for iss in all_issues}
        ordered_reasons = [r for r in REASON_PRECEDENCE if r in present_reasons]

        if ordered_reasons:
            primary_reason = ordered_reasons[0]
            other_reasons = ordered_reasons[1:]
        else:
            primary_reason = "CLEAN_MATCH"
            other_reasons = []

        decision = REASON_TO_DECISION[primary_reason]
        all_citations.append(REASON_POLICY_SECTION[primary_reason])

        # Ensure PO/GRN cited on clean matches too
        if twm and twm.facts.get("grn_ids"):
            all_citations.extend(twm.facts["grn_ids"])
        if agr and agr.facts.get("found") and agr.facts.get("agreement_id"):
            # Include agreement ID whenever a revision applied to a line
            if agr.facts.get("applicable_items"):
                all_citations.append(agr.facts["agreement_id"])

        total = float(invoice["total"])
        needs_human = bool(decision in ("hold", "escalate") or Decimal(str(total)) > HIGH_VALUE_THRESHOLD)
        if Decimal(str(total)) > HIGH_VALUE_THRESHOLD:
            all_citations.append("AP-POL §8.2")
        elif decision in ("hold", "escalate"):
            all_citations.append("AP-POL §8.1")

        # Conditional Specialist 6: comms_drafter runs ONLY for hold decisions (AP-POL §9.1)
        vendor_name = (
            outputs["risk_compliance"].facts.get("vendor_name")
            if "risk_compliance" in outputs and outputs["risk_compliance"].facts.get("vendor_name")
            else invoice["vendor_id"]
        )
        email_draft: VendorEmailDraft | None = None
        if decision == "hold":
            plan.included_specialists.append("comms_drafter")
            plan.skipped_specialists.pop("comms_drafter", None)
            email_draft = specialists.run_comms_drafter(
                invoice=invoice,
                vendor_name=vendor_name,
                primary_reason=primary_reason,
                issues=all_issues,
                tools=self.tools,
                llm=self.llm,
                tracer=self.tracer,
            )
            self.tracer.log_event(
                "comms_drafted",
                {"invoice_id": invoice_id, "to_email": email_draft.to_email, "subject": email_draft.subject},
            )
        else:
            plan.skipped_specialists["comms_drafter"] = (
                "No vendor email drafted for escalations (internal only, AP-POL §9.1)."
                if decision == "escalate"
                else "No hold email needed for clean-match payment."
            )

        summary_bits = [f"Decision: {decision.upper()} ({primary_reason})"]
        if other_reasons:
            summary_bits.append(f"Other issues: {', '.join(other_reasons)}")
        if security_flags:
            summary_bits.append(f"Untrusted email flags ignored: {', '.join(sorted(set(security_flags)))}")
        if needs_human:
            summary_bits.append("AP manager approval required.")

        result = InvoiceResult(
            case_id=case_id,
            decision=decision,
            reason_code=primary_reason,
            amount=round(total, 2),
            citations=_dedupe(all_citations),
            needs_human=needs_human,
            trace_id=self.tracer.trace_id,
            other_reasons=other_reasons,
            lines=twm.facts.get("line_assessments", []) if twm else [],
            run_id=run_id,
            invoice_id=invoice_id,
            vendor_id=invoice["vendor_id"],
            vendor_name=vendor_name,
            po_id=invoice.get("po_id"),
            approval_status="pending_approval" if needs_human else "auto_approved",
            summary=" | ".join(summary_bits),
            plan=plan.model_dump(),
            rework_events=[e.model_dump() for e in rework_events],
            security_flags=sorted(set(security_flags)),
            email_draft_preview=email_draft.body_markdown if email_draft else None,
        )
        return result, email_draft
