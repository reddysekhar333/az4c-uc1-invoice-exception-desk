"""Entry point for UC1: Invoice Exception Desk.

Run from the code/ folder:
    python -m app run --case ../samples/UC1-S01.json --out out/UC1-S01.json
    python -m app run --case <case.json> --out <result.json> --auto-approve
    python -m app approve <run_id> --action approve|reject|change
    python -m app eval --cases tests/cases
    python -m app list-pending
    python -m app compare --cases tests/cases --models openai/gpt-oss-120b gemini-2.5-flash
    python -m app ui --port 8765
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import CODE_DIR
from .evaluation import compare_models, eval_folder, score_case
from .ui import serve_ui
from .workflow import approve_run, execute_case, list_checkpoints


def cmd_run(args: argparse.Namespace) -> None:
    case = json.loads(Path(args.case).read_text(encoding="utf-8"))
    result = execute_case(
        case,
        auto_approve=args.auto_approve,
        orchestrator_model=args.orchestrator_model,
        specialist_model=args.specialist_model,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    if result.get("approval_status") == "pending_approval":
        print(
            f"PAUSED for AP manager approval | run_id={result['run_id']} | "
            f"decision={result['decision']} ({result['reason_code']}) | "
            f"Resume with: python -m app approve {result['run_id']} --action approve|reject|change"
        )
    else:
        print(
            f"DONE | {result['case_id']} -> {result['decision']} ({result['reason_code']}) | "
            f"amount=₹{result['amount']} | needs_human={result['needs_human']} | trace={result['trace_id']}"
        )


def cmd_eval(args: argparse.Namespace) -> None:
    cases_dir = Path(args.cases).resolve()
    report = eval_folder(
        cases_dir,
        orchestrator_model=args.orchestrator_model,
        specialist_model=args.specialist_model,
    )
    for c in report["per_case"]:
        print(f"{c['case_id']}  {c['score']:.2f}")
    print(
        f"Score: {report['score']}% over {report['cases']} cases | "
        f"avg_latency={report['avg_latency_ms']:.1f}ms | est_cost=${report['total_cost_usd']:.6f}"
    )
    if cases_dir.is_relative_to(CODE_DIR / "tests"):
        score_path = CODE_DIR / "tests" / "score.json"
        score_report = {
            "cases": report["cases"],
            "score": report["score"],
            "avg_latency_ms": report["avg_latency_ms"],
            "total_cost_usd": report["total_cost_usd"],
            "total_llm_calls": report["total_llm_calls"],
            "per_case": [{"case_id": c["case_id"], "score": c["score"]} for c in report["per_case"]],
        }
        score_path.write_text(json.dumps(score_report, indent=2), encoding="utf-8")


def cmd_approve(args: argparse.Namespace) -> None:
    cp = approve_run(
        args.run_id,
        args.action,
        decision_override=args.decision,
        reason_override=args.reason_code,
        note=args.note,
        decided_by=args.decided_by,
    )
    print(
        f"UPDATED | run_id={cp.run_id} | status={cp.status} | "
        f"decision={cp.result.decision} ({cp.result.reason_code}) | mock_written={cp.mock_written}"
    )


def cmd_list_pending(args: argparse.Namespace) -> None:
    status = None if args.all else "pending_approval"
    cps = list_checkpoints(status_filter=status)
    if not cps:
        print("No matching runs found.")
        return
    for cp in cps:
        print(
            f"{cp.run_id}  {cp.invoice_id}  {cp.result.decision:8s}  {cp.result.reason_code:16s}  "
            f"₹{cp.result.amount or 0:,.2f}  [{cp.status}]"
        )


def cmd_compare(args: argparse.Namespace) -> None:
    report = compare_models(Path(args.cases), args.models)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")


def cmd_ui(args: argparse.Namespace) -> None:
    serve_ui(host=args.host, port=args.port)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app", description="UC1: Invoice exception desk")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run one case end to end and write the result")
    p_run.add_argument("--case", required=True, help="case JSON file")
    p_run.add_argument("--out", required=True, help="where to write the result JSON")
    p_run.add_argument("--auto-approve", action="store_true", help="approve at the approval step without waiting")
    p_run.add_argument("--orchestrator-model", default=None, help="override orchestrator model")
    p_run.add_argument("--specialist-model", default=None, help="override specialist model")
    p_run.set_defaults(func=cmd_run)

    p_eval = sub.add_parser("eval", help="run every case in a folder and print the score")
    p_eval.add_argument("--cases", required=True, help="folder of case JSON files")
    p_eval.add_argument("--orchestrator-model", default=None)
    p_eval.add_argument("--specialist-model", default=None)
    p_eval.set_defaults(func=cmd_eval)

    p_app = sub.add_parser("approve", help="resume a paused run")
    p_app.add_argument("run_id")
    p_app.add_argument("--action", required=True, choices=["approve", "reject", "change"])
    p_app.add_argument("--decision", default=None, choices=["pay", "hold", "escalate"])
    p_app.add_argument("--reason-code", dest="reason_code", default=None)
    p_app.add_argument("--note", default=None)
    p_app.add_argument("--decided-by", dest="decided_by", default="ap_manager")
    p_app.set_defaults(func=cmd_approve)

    p_list = sub.add_parser("list-pending", help="list paused runs awaiting approval")
    p_list.add_argument("--all", action="store_true", help="include completed runs")
    p_list.set_defaults(func=cmd_list_pending)

    p_cmp = sub.add_parser("compare", help="compare accuracy, latency and cost across models")
    p_cmp.add_argument("--cases", required=True)
    p_cmp.add_argument("--models", nargs="+", required=True)
    p_cmp.add_argument("--out", default=None)
    p_cmp.set_defaults(func=cmd_compare)

    p_ui = sub.add_parser("ui", help="start local AP manager approval dashboard")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.set_defaults(func=cmd_ui)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
