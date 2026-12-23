"""Zero-dependency local web approval dashboard & trace viewer (bonus AP Manager UI).

Start from code/:
    python -m app ui --port 8765
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from .tracing import read_trace_events
from .workflow import approve_run, execute_case, list_checkpoints, load_checkpoint

HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Kestrel AP — Invoice Exception Desk</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --card2: #263449; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--text); line-height: 1.45; }
  header { padding: 16px 28px; border-bottom: 1px solid var(--border); display: flex;
           align-items: center; justify-content: space-between; background: #0b1222; }
  header h1 { margin: 0; font-size: 18px; letter-spacing: .2px; }
  header .sub { color: var(--muted); font-size: 12px; }
  .layout { display: grid; grid-template-columns: 350px 1fr; height: calc(100vh - 65px); }
  aside { border-right: 1px solid var(--border); overflow-y: auto; padding: 16px; background: #131c31; }
  main { overflow-y: auto; padding: 24px 28px; }
  .run-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px;
              padding: 12px; margin-bottom: 10px; cursor: pointer; transition: .15s; }
  .run-card:hover, .run-card.active { border-color: var(--accent); background: var(--card2); }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .badge { padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; text-transform: uppercase; }
  .b-pay { background: rgba(34,197,94,.18); color: #86efac; }
  .b-hold { background: rgba(245,158,11,.18); color: #fcd34d; }
  .b-escalate { background: rgba(239,68,68,.18); color: #fca5a5; }
  .b-pending { background: rgba(167,139,250,.22); color: #ddd6fe; }
  .b-done { background: rgba(56,189,248,.16); color: #7dd3fc; }
  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .panel h3 { margin: 0 0 10px; font-size: 14px; color: var(--accent); text-transform: uppercase; letter-spacing: .5px; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .pill { display: inline-block; padding: 3px 9px; margin: 2px; border-radius: 6px; font-size: 12px;
          background: #0f172a; border: 1px solid var(--border); }
  .pill.skip { color: var(--muted); border-style: dashed; }
  .pill.sec { border-color: var(--red); color: #fca5a5; background: rgba(239,68,68,.1); }
  button { padding: 8px 14px; border-radius: 8px; border: 1px solid transparent; cursor: pointer;
           font-weight: 600; font-size: 13px; }
  .btn-primary { background: var(--accent); color: #0b1222; }
  .btn-approve { background: var(--green); color: #052e16; }
  .btn-reject { background: var(--red); color: #fff; }
  .btn-change { background: var(--amber); color: #451a03; }
  input, select, textarea { background: #0f172a; color: var(--text); border: 1px solid var(--border);
                            border-radius: 6px; padding: 7px 9px; font-size: 13px; width: 100%; }
  pre { background: #0b1222; border: 1px solid var(--border); border-radius: 8px; padding: 12px;
        overflow-x: auto; font-size: 12px; white-space: pre-wrap; margin: 0; }
  .muted { color: var(--muted); font-size: 12px; }
  .kv { margin: 3px 0; font-size: 13px; }
  .trace-item { border-left: 2px solid var(--border); padding: 4px 0 6px 12px; margin-bottom: 6px; font-size: 12px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Kestrel Auto Components — AP Invoice Exception Desk</h1>
    <div class="sub">AP-POL v4.2 · Orchestrator + 6 Specialists · Human-in-the-Loop Approval Queue</div>
  </div>
  <div style="display:flex; gap:8px; align-items:center;">
    <input id="newInv" placeholder="Invoice ID (e.g. INV-20041)" style="width:200px;" />
    <button class="btn-primary" onclick="triggerRun()">Run Invoice</button>
    <button onclick="loadRuns()" style="background:#334155;color:#fff;">Refresh</button>
  </div>
</header>
<div class="layout">
  <aside>
    <div class="row" style="margin-bottom:10px;">
      <strong style="font-size:13px;">Runs</strong>
      <select id="filterSel" style="width:140px;" onchange="loadRuns()">
        <option value="">All</option>
        <option value="pending_approval">Pending Approval</option>
        <option value="approved">Approved</option>
        <option value="rejected">Rejected</option>
        <option value="auto_approved">Auto-Approved</option>
      </select>
    </div>
    <div id="runsList">Loading...</div>
  </aside>
  <main id="detail"><p class="muted">Select a run from the left or trigger a new invoice check.</p></main>
</div>
<script>
let activeRun = null;
async function loadRuns() {
  const status = document.getElementById('filterSel').value;
  const res = await fetch('/api/runs' + (status ? '?status=' + encodeURIComponent(status) : ''));
  const runs = await res.json();
  const el = document.getElementById('runsList');
  if (!runs.length) { el.innerHTML = '<p class="muted">No runs found yet.</p>'; return; }
  el.innerHTML = runs.map(r => {
    const dc = 'b-' + r.result.decision;
    const sc = r.status === 'pending_approval' ? 'b-pending' : 'b-done';
    const act = activeRun === r.run_id ? 'active' : '';
    return `<div class="run-card ${act}" onclick="selectRun('${r.run_id}')">
      <div class="row"><strong>${r.invoice_id}</strong><span class="badge ${dc}">${r.result.decision}</span></div>
      <div class="row" style="margin-top:4px;"><span class="muted">${r.result.reason_code}</span><span class="badge ${sc}">${r.status.replace('_',' ')}</span></div>
      <div class="muted" style="margin-top:4px;">₹${Number(r.result.amount || 0).toLocaleString('en-IN',{minimumFractionDigits:2})} · ${r.case_id}</div>
    </div>`;
  }).join('');
}
async function selectRun(runId) {
  activeRun = runId;
  loadRuns();
  const cp = await fetch('/api/run?id=' + encodeURIComponent(runId)).then(r => r.json());
  const events = await fetch('/api/trace?trace_id=' + encodeURIComponent(cp.trace_id)).then(r => r.json());
  const res = cp.result;
  const plan = res.plan || { included_specialists: [], skipped_specialists: {} };
  const included = (plan.included_specialists || []).map(s => `<span class="pill">✓ ${s}</span>`).join('');
  const skipped = Object.entries(plan.skipped_specialists || {}).map(([k,v]) => `<span class="pill skip" title="${v}">⊘ ${k}: ${v}</span>`).join('');
  const sec = (res.security_flags || []).map(f => `<span class="pill sec">⚠ ${f}</span>`).join('') || '<span class="muted">None</span>';
  const rework = (res.rework_events || []).map(e => `<div class="kv"><strong>Round ${e.round_no} (${e.target_specialist}):</strong> ${e.trigger} → ${e.resolution}</div>`).join('') || '<span class="muted">No disagreement rework required.</span>';
  const approveBox = cp.status === 'pending_approval' ? `
    <div class="panel" style="border-color:var(--purple);">
      <h3>AP Manager Approval Required</h3>
      <textarea id="mgrNote" rows="2" placeholder="Optional approval/rejection note..."></textarea>
      <div style="display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; align-items:center;">
        <button class="btn-approve" onclick="decide('${cp.run_id}','approve')">Approve &amp; Write ERP</button>
        <button class="btn-reject" onclick="decide('${cp.run_id}','reject')">Reject (Write Nothing)</button>
        <select id="ovrDec" style="width:120px;"><option value="pay">pay</option><option value="hold">hold</option><option value="escalate">escalate</option></select>
        <button class="btn-change" onclick="decide('${cp.run_id}','change')">Override Decision</button>
      </div>
    </div>` : `<div class="panel"><h3>Approval Status</h3><div class="kv"><strong>${cp.status.toUpperCase()}</strong> ${cp.decided_by ? 'by ' + cp.decided_by : ''} · Mock ERP written: <strong>${cp.mock_written ? 'YES' : 'NO'}</strong></div><div class="muted">${cp.human_note || ''}</div></div>`;
  const emailPanel = res.email_draft_preview ? `<div class="panel"><h3>Draft Vendor Hold Email (AP-POL §9.1)</h3><pre>${res.email_draft_preview}</pre></div>` : '';
  const traceHtml = events.map(e => `<div class="trace-item"><strong>${e.event_type}</strong> <span class="muted">${e.ts}</span><div class="muted">${JSON.stringify(e).slice(0,280)}</div></div>`).join('');
  document.getElementById('detail').innerHTML = `
    <div class="panel">
      <div class="row">
        <div><h2 style="margin:0;">${res.invoice_id} — ${res.vendor_name || res.vendor_id || ''}</h2>
        <div class="muted">${res.case_id} · Run ${cp.run_id} · Trace ${cp.trace_id}</div></div>
        <div style="text-align:right;"><span class="badge b-${res.decision}" style="font-size:13px;padding:4px 12px;">${res.decision} · ${res.reason_code}</span>
        <div style="font-size:18px;font-weight:700;margin-top:4px;">₹${Number(res.amount || 0).toLocaleString('en-IN',{minimumFractionDigits:2})}</div></div>
      </div>
      <p style="margin:10px 0 0;font-size:13px;">${res.summary}</p>
      <div style="margin-top:8px;">${(res.citations || []).map(c => `<span class="pill">${c}</span>`).join('')}</div>
    </div>
    ${approveBox}
    <div class="grid2">
      <div class="panel"><h3>Orchestrator Plan (${plan.planning_mode || 'auto'})</h3><div class="muted" style="margin-bottom:6px;">${plan.rationale || ''}</div><div>${included}</div><div style="margin-top:8px;">${skipped}</div></div>
      <div class="panel"><h3>Security &amp; Disagreement Rework</h3><div class="kv"><strong>Untrusted Doc Flags:</strong> ${sec}</div><div style="margin-top:10px;">${rework}</div></div>
    </div>
    ${emailPanel}
    <div class="panel"><h3>Execution Trace (${events.length} events)</h3>${traceHtml}</div>`;
}
async function decide(runId, action) {
  const note = document.getElementById('mgrNote')?.value || '';
  const decision_override = action === 'change' ? document.getElementById('ovrDec').value : null;
  const resp = await fetch('/api/approve', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ run_id: runId, action, note, decision_override })
  });
  const data = await resp.json();
  if (!resp.ok) { alert(data.error || 'Error'); return; }
  selectRun(runId);
}
async function triggerRun() {
  const inv = document.getElementById('newInv').value.trim();
  if (!inv) return;
  const resp = await fetch('/api/run', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ case_id: 'UI-' + inv, invoice_id: inv })
  });
  const data = await resp.json();
  if (!resp.ok) { alert(data.error || 'Error'); return; }
  await loadRuns();
  selectRun(data.run_id);
}
loadRuns();
</script>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj: object, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if parsed.path == "/api/runs":
            status = qs.get("status", [None])[0] or None
            cps = [cp.model_dump() for cp in list_checkpoints(status_filter=status)]
            self._send_json(cps)
            return
        if parsed.path == "/api/run":
            run_id = qs.get("id", [""])[0]
            try:
                self._send_json(load_checkpoint(run_id).model_dump())
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, 404)
            return
        if parsed.path == "/api/trace":
            trace_id = qs.get("trace_id", [""])[0]
            self._send_json(read_trace_events(trace_id) if trace_id else [])
            return
        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if parsed.path == "/api/run":
            try:
                res = execute_case(
                    {"case_id": body["case_id"], "input": {"invoice_id": body["invoice_id"]}},
                    auto_approve=bool(body.get("auto_approve", False)),
                )
                self._send_json(res)
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, 400)
            return
        if parsed.path == "/api/approve":
            try:
                cp = approve_run(
                    body["run_id"],
                    body["action"],
                    decision_override=body.get("decision_override"),
                    reason_override=body.get("reason_override"),
                    note=body.get("note"),
                )
                self._send_json(cp.model_dump())
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, 400)
            return
        self._send_json({"error": "Not found"}, 404)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def serve_ui(host: str = "127.0.0.1", port: int = 8765) -> None:
    server = HTTPServer((host, port), _Handler)
    print(f"Kestrel AP Approval UI running at http://{host}:{port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down UI.")
        server.server_close()
