"""Minimal local, dependency-free, read-only Day 1 run inspector."""

from __future__ import annotations

import argparse
import json
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from devtools.observability.architecture import (
    DEFAULT_ARTIFACT_DIRECTORY,
    PRODUCT_ARCHITECTURE_MAPPING,
    RUNTIME_DIFFERENCES,
)
from devtools.observability.store import ReadOnlyAuditStore


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE = REPO_ROOT / "runtime" / "day1_engineering_real_cases_v1.sqlite3"

HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Day 1 System Observability View</title>
  <style>
    :root { --ink:#172638; --muted:#607080; --line:#dbe3eb; --panel:#fff;
      --bg:#f4f7fa; --accent:#315f9a; --rule:#e8f2ff; --llm:#efe9ff;
      --agent:#fff0df; --human:#e6f7ec; --danger:#8a2634; }
    * { box-sizing:border-box; }
    body { margin:0; color:var(--ink); background:var(--bg);
      font-family:"Segoe UI","Microsoft YaHei",sans-serif; }
    header { padding:24px 34px 18px; background:#172638; color:#fff; }
    header h1 { margin:0 0 6px; font-size:25px; }
    header p { margin:0; color:#c8d7e6; font-size:14px; }
    .safety { padding:10px 34px; background:#e8f7ed; color:#245c38;
      border-bottom:1px solid #b9dec5; font-size:13px; font-weight:600; }
    .toolbar { display:flex; gap:16px; align-items:end; padding:18px 34px 12px;
      flex-wrap:wrap; }
    label { display:grid; gap:6px; color:var(--muted); font-size:12px; }
    select { min-width:230px; padding:9px 34px 9px 10px; border:1px solid var(--line);
      border-radius:7px; background:#fff; color:var(--ink); }
    .status { padding:7px 11px; border-radius:999px; font-size:12px; font-weight:700; }
    .status.ROUTED { background:#dff3e6; color:#27623a; }
    .status.FAILED { background:#fbe7ea; color:var(--danger); }
    nav { display:flex; gap:5px; padding:0 34px; border-bottom:1px solid var(--line); }
    nav button { border:0; background:transparent; padding:13px 17px; cursor:pointer;
      color:var(--muted); font-weight:650; border-bottom:3px solid transparent; }
    nav button.active { color:var(--accent); border-bottom-color:var(--accent); }
    main { padding:24px 34px 48px; }
    .tab { display:none; }
    .tab.active { display:block; }
    .grid { display:grid; grid-template-columns:minmax(0,1.25fr) minmax(320px,.75fr);
      gap:18px; align-items:start; }
    .card { background:var(--panel); border:1px solid var(--line); border-radius:10px;
      padding:18px; margin-bottom:16px; box-shadow:0 2px 8px rgba(22,40,58,.04); }
    .card h2,.card h3 { margin:0 0 13px; }
    .card h2 { font-size:18px; } .card h3 { font-size:15px; }
    .graph { width:100%; max-height:780px; object-fit:contain; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th { text-align:left; color:#536273; background:#f5f7fa; }
    th,td { padding:9px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
    td { overflow-wrap:anywhere; }
    .badge { display:inline-block; padding:3px 8px; border-radius:999px; font-size:11px;
      font-weight:700; white-space:nowrap; }
    .RULE { background:var(--rule); color:#2e6ea8; }
    .SINGLE_LLM { background:var(--llm); color:#6d4bb5; }
    .AGENT { background:var(--agent); color:#a65b12; }
    .HUMAN { background:var(--human); color:#347a4b; }
    .warn { border-left:4px solid #d7a63a; padding:10px 13px; background:#fff8e8;
      color:#654909; margin:10px 0; }
    .stop { border-left:4px solid #a94351; padding:10px 13px; background:#fff3f4;
      color:#732b36; }
    .route { font-size:25px; font-weight:800; color:#7c2633; letter-spacing:.02em; }
    .timeline { position:relative; padding-left:25px; }
    .event { position:relative; margin:0 0 15px; }
    .event:before { content:""; position:absolute; left:-24px; top:8px; width:9px; height:9px;
      background:#4d78aa; border-radius:50%; }
    .event:after { content:""; position:absolute; left:-20px; top:19px; width:1px;
      height:calc(100% + 4px); background:#ccd7e2; }
    .event:last-child:after { display:none; }
    .event-title { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:7px; }
    .event-body { background:#fff; border:1px solid var(--line); border-radius:8px; padding:12px; }
    .kv { display:grid; grid-template-columns:150px 1fr; gap:6px 12px; font-size:13px; }
    .kv b { color:var(--muted); font-weight:600; }
    details { margin-top:8px; }
    summary { cursor:pointer; color:var(--accent); font-size:12px; }
    pre { white-space:pre-wrap; overflow-wrap:anywhere; background:#f6f8fa; padding:10px;
      border-radius:6px; font:12px/1.45 Consolas,monospace; max-height:420px; overflow:auto; }
    .loop-step { border-left:5px solid #d58736; }
    .arrow { color:#9b6329; font-weight:800; }
    .muted { color:var(--muted); }
    .pill-list { display:flex; flex-wrap:wrap; gap:7px; }
    a { color:var(--accent); }
    @media(max-width:900px) { .grid{grid-template-columns:1fr} main,.toolbar,nav{padding-left:16px;padding-right:16px} }
  </style>
</head>
<body>
  <header><h1>DAY 1 SYSTEM OBSERVABILITY VIEW</h1>
    <p>Runtime topology + frozen SQLite audit — engineering observability only</p></header>
  <div class="safety">READ ONLY · SQLite immutable mode · no DeepSeek calls · no Memory writes · no routing recomputation</div>
  <section class="toolbar">
    <label>Day 1 Case<select id="caseSelect"></select></label>
    <label>Attempt<select id="attemptSelect"></select></label>
    <span id="runStatus" class="status"></span>
    <span id="runTime" class="muted"></span>
  </section>
  <nav>
    <button class="active" data-tab="architecture">1 · Architecture</button>
    <button data-tab="trace">2 · Run Trace</button>
    <button data-tab="loop">3 · Agent Loop</button>
    <button data-tab="decision">4 · Final Decision</button>
  </nav>
  <main>
    <section id="architecture" class="tab active"></section>
    <section id="trace" class="tab"></section>
    <section id="loop" class="tab"></section>
    <section id="decision" class="tab"></section>
  </main>
<script>
const state={bootstrap:null,run:null};
const esc=v=>String(v??'—').replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
const pretty=v=>esc(JSON.stringify(v,null,2));
const badge=v=>`<span class="badge ${esc(v)}">${esc(v)}</span>`;
const detail=(label,value)=>`<details><summary>${esc(label)}</summary><pre>${pretty(value)}</pre></details>`;
const kv=items=>`<div class="kv">${items.map(([k,v])=>`<b>${esc(k)}</b><span>${v}</span>`).join('')}</div>`;

function renderArchitecture(){
  const b=state.bootstrap;
  document.querySelector('#architecture').innerHTML=`<div class="grid">
    <div class="card"><h2>A. Runtime Graph</h2>
      <p class="muted">This SVG and the Mermaid source are exported from the real compiled <code>get_graph()</code> object.</p>
      <img class="graph" src="/architecture.svg" alt="Runtime LangGraph topology">
      <p><a href="/architecture.mmd" target="_blank">Open official Mermaid export</a> ·
         <a href="/architecture.json" target="_blank">Open runtime nodes/edges JSON</a></p>
    </div>
    <div><div class="card"><h2>Node ownership</h2>
      <div class="pill-list">${['RULE','SINGLE_LLM','AGENT','HUMAN'].map(badge).join('')}</div>
    </div><div class="card"><h2>Physical vs conceptual</h2>
      ${b.runtime_differences.map(x=>`<div class="warn">${esc(x)}</div>`).join('')}
    </div></div></div>
    <div class="card"><h2>B. Product Architecture Mapping</h2><table><thead><tr>
      <th>Runtime node/helper</th><th>Product NODE00–08</th><th>Owner</th><th>Physical topology</th>
    </tr></thead><tbody>${b.mapping.map(r=>`<tr><td>${esc(r.runtime_component)}</td><td>${esc(r.product_node)}</td>
      <td>${badge(r.owner)}</td><td>${esc(r.physical_topology)}</td></tr>`).join('')}</tbody></table></div>`;
}

function renderTrace(){
  const payload=state.run.run_trace, attempt=payload.attempt;
  const error=attempt.error?`<div class="stop"><b>Fail-closed stop</b>${detail('Recorded error',attempt.error)}</div>`:'';
  const events=payload.trace.map(row=>`<div class="event"><div class="event-title">
    <b>${esc(row.node_name)}</b>${badge(row.owner)}<span class="muted">${esc(row.timestamp)}</span></div>
    <div class="event-body">${kv([
      ['Key input',esc(row.key_input_summary)],['Key output',esc(row.key_output_summary)],
      ['Decision / reason',esc(row.decision_reason)],['Reason code',esc(JSON.stringify(row.reason_code))],
      ['Prompt version',esc(row.prompt_version)],['Provider / model',esc([row.provider,row.model_version].filter(Boolean).join(' / '))],
      ['Error / stop reason',esc(row.stop_reason||'—')]
    ])}${detail('Detailed sanitized SQLite JSON',{input_state:row.input_state,output_state:row.output_state,
      prompt_path:row.prompt_path,prompt_hash:row.prompt_hash,policy_version:row.policy_version})}</div></div>`).join('');
  document.querySelector('#trace').innerHTML=`<div class="card"><h2>Run Trace · ${esc(attempt.eval_run_id)}</h2>${error}
    <p class="muted">Rows are ordered by stored timestamp and audit_id. Prompt bodies and secret-like fields are redacted.</p>
    <div class="timeline">${events||'<p>No node audit rows stored.</p>'}</div></div>`;
}

function stateSummary(s){ if(!s||typeof s!=='object')return esc(s); return kv([
  ['Evidence status',esc(s.evidence_status)],['Tool calls',esc(`${s.tool_call_count} / ${s.max_tool_calls}`)],
  ['Tools already called',esc((s.tools_called||[]).join(' → '))],
  ['Previous result',esc((s.previous_tool_results||[]).slice(-1).map(x=>`${x.tool_name}: ${x.result_status} — ${x.result_summary}`).join('')||'None')]
]); }

function renderLoop(){
  const loop=state.run.agent_loop;
  if(!loop.entered){ document.querySelector('#loop').innerHTML=`<div class="card"><h2>NODE03 NOT ENTERED</h2>
    <div class="warn">Reason shown from stored evaluation/error data; the UI did not infer a route.</div>
    <h3>Recorded reason</h3><pre>${pretty(loop.reason)}</pre></div>`; return; }
  const steps=loop.steps.map(step=>`<div class="card loop-step"><h3>Step ${esc(step.sequence_number)} · ${esc(step.action)}</h3>
    ${stateSummary(step.current_state)}<hr>
    ${kv([
      ['Selected action',`<b>${esc(step.action)}</b>`],['Action reason (recorded)',esc(step.action_reason)],
      ['Query',esc(step.query)],['Tool',esc(step.tool_name)],
      ['Tool result',step.result_status?`<b>${esc(step.result_status)}</b> — ${esc(step.result_summary)}`:'No tool call (terminal action)'],
      ['Evidence status',esc(step.evidence_status)],['Tool call count before action',esc(step.tool_call_count)],
      ['Next action from next audit row',step.next_action?`<span class="arrow">→ ${esc(step.next_action)}</span>`:'—'],
      ['Stop reason',esc(step.stop_reason)]
    ])}${detail('Current State seen by selector',step.current_state)}</div>`).join('');
  document.querySelector('#loop').innerHTML=`<div class="card"><h2>NODE03 Dynamic Agent Loop</h2>
    <p class="muted">Each next action is joined from the next stored action-decision row. No trajectory is hard-coded.</p></div>${steps}
    <div class="card stop"><h3>Terminal evidence state</h3>${detail('Stored terminology_evidence_runs row',loop.terminal)}</div>`;
}

function renderDecision(){
  const d=state.run.final_decision, a=d.attempt;
  if(!d.route){ document.querySelector('#decision').innerHTML=`<div class="card"><h2>No final route stored</h2>
    <div class="stop">This attempt stopped fail-closed. The UI does not create a fallback route.</div>${detail('Recorded error',d.error)}</div>`; return; }
  const dims=(d.dimensions||[]).map(x=>`<tr><td>${esc(x.dimension)}</td><td><b>${esc(x.severity)}</b></td>
    <td>${esc(x.q1)}</td><td>${esc(x.q2)}</td><td>${esc(x.notes)}</td></tr>`).join('');
  const rel=(d.reliability||[]).map(x=>`<tr><td>${esc(x.dimension)}</td><td>${esc(x.case_risk)}</td>
    <td>${esc(x.verification_route)}</td><td>${esc(x.policy_reason)}</td><td>${esc(x.override_reason)}</td></tr>`).join('');
  document.querySelector('#decision').innerHTML=`<div class="grid"><div>
    <div class="card"><h2>Case Risk</h2><div class="route">${esc(d.risk?.risk_level)}</div>
      <p>${esc(d.risk?.reason)}</p>${detail('Recorded Risk row',d.risk)}</div>
    <div class="card"><h2>4D severity</h2><table><thead><tr><th>Dimension</th><th>Severity</th><th>Q1</th><th>Q2</th><th>Recorded notes</th></tr></thead><tbody>${dims}</tbody></table></div>
    <div class="card"><h2>Control results</h2>${detail('Recorded Post-Eval Control audit',d.control)}</div>
    <div class="card"><h2>Reliability Policy decisions</h2><table><thead><tr><th>Dimension</th><th>Risk</th><th>Decision</th><th>Policy reason</th><th>Override</th></tr></thead><tbody>${rel}</tbody></table></div>
  </div><div><div class="card"><h2>Final Route</h2><div class="route">${esc(d.route.final_policy_route)}</div></div>
    <div class="card"><h2>Why this route?</h2><p class="muted">Only stored route reason codes and NODE-05 audit are shown.</p>
      <div class="pill-list">${(d.route.route_reason_codes||[]).map(x=>`<span class="badge AGENT">${esc(x)}</span>`).join('')}</div>
      ${detail('Recorded NODE-05 audit',d.route.recorded_node_05_audit)}${detail('Full stored route row',d.route)}</div></div></div>`;
}

function renderRun(){
  const a=state.run.run_trace.attempt, status=document.querySelector('#runStatus');
  status.className=`status ${a.status}`; status.textContent=a.status;
  document.querySelector('#runTime').textContent=`${a.started_at} → ${a.completed_at||'incomplete'}`;
  renderTrace();renderLoop();renderDecision();
}

async function loadRun(){
  const id=document.querySelector('#attemptSelect').value;
  const response=await fetch(`/api/run?eval_run_id=${encodeURIComponent(id)}`);
  if(!response.ok)throw new Error(await response.text());
  state.run=await response.json(); renderRun();
}

function refreshAttempts(){
  const corpus=document.querySelector('#caseSelect').value;
  const attempts=state.bootstrap.attempts.filter(x=>x.corpus_id===corpus);
  document.querySelector('#attemptSelect').innerHTML=attempts.map(x=>`<option value="${esc(x.eval_run_id)}">
    attempt-${String(x.attempt_number).padStart(3,'0')} · ${esc(x.status)}${x.status==='ROUTED'?' · success':''}</option>`).join('');
  loadRun().catch(showError);
}
function showError(error){ document.querySelector('main').innerHTML=`<div class="card stop"><b>Inspector error:</b> ${esc(error.message)}</div>`; }

document.querySelectorAll('nav button').forEach(button=>button.onclick=()=>{
  document.querySelectorAll('nav button,.tab').forEach(x=>x.classList.remove('active'));
  button.classList.add('active');document.querySelector(`#${button.dataset.tab}`).classList.add('active');
});

fetch('/api/bootstrap').then(r=>r.json()).then(data=>{
  state.bootstrap=data; renderArchitecture();
  const cases=[...new Set(data.attempts.map(x=>x.corpus_id))];
  document.querySelector('#caseSelect').innerHTML=cases.map(x=>`<option>${esc(x)}</option>`).join('');
  document.querySelector('#caseSelect').onchange=refreshAttempts;
  document.querySelector('#attemptSelect').onchange=()=>loadRun().catch(showError);
  refreshAttempts();
}).catch(showError);
</script>
</body></html>"""


def _handler(store: ReadOnlyAuditStore, artifact_directory: Path) -> type[BaseHTTPRequestHandler]:
    class InspectorHandler(BaseHTTPRequestHandler):
        server_version = "Day1ReadOnlyInspector/1.0"

        def log_message(self, format: str, *args: object) -> None:
            # Keep localhost request logs concise and free of response data.
            print(f"Inspector: {self.address_string()} - {format % args}")

        def _headers(self, content_type: str, length: int) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self'")
            self.end_headers()

        def _send(self, body: bytes, content_type: str) -> None:
            self._headers(content_type, len(body))
            self.wfile.write(body)

        def _json(self, payload: object) -> None:
            self._send(
                json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _error(self, status: HTTPStatus, message: str) -> None:
            body = json.dumps({"error": message}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/":
                    self._send(HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if parsed.path == "/api/bootstrap":
                    self._json(
                        {
                            "attempts": store.list_attempts(),
                            "mapping": PRODUCT_ARCHITECTURE_MAPPING,
                            "runtime_differences": RUNTIME_DIFFERENCES,
                            "database": str(store.database_path),
                        }
                    )
                    return
                if parsed.path == "/api/run":
                    values = parse_qs(parsed.query).get("eval_run_id", [])
                    if len(values) != 1:
                        self._error(HTTPStatus.BAD_REQUEST, "eval_run_id is required")
                        return
                    self._json(store.run_view(values[0]))
                    return
                artifacts = {
                    "/architecture.svg": ("review_triage_graph.svg", "image/svg+xml"),
                    "/architecture.mmd": ("review_triage_graph.mmd", "text/plain; charset=utf-8"),
                    "/architecture.json": ("review_triage_graph.json", "application/json; charset=utf-8"),
                }
                if parsed.path in artifacts:
                    filename, content_type = artifacts[parsed.path]
                    self._send((artifact_directory / filename).read_bytes(), content_type)
                    return
                self._error(HTTPStatus.NOT_FOUND, "Not found")
            except KeyError as error:
                self._error(HTTPStatus.NOT_FOUND, str(error))
            except (OSError, ValueError, json.JSONDecodeError) as error:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(error))

    return InspectorHandler


def serve(
    *,
    database: str | Path = DEFAULT_DATABASE,
    artifact_directory: str | Path = DEFAULT_ARTIFACT_DIRECTORY,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Inspector is intentionally restricted to localhost")
    store = ReadOnlyAuditStore(database)
    artifacts = Path(artifact_directory).resolve()
    for filename in ("review_triage_graph.svg", "review_triage_graph.mmd", "review_triage_graph.json"):
        if not (artifacts / filename).is_file():
            raise FileNotFoundError(
                f"Missing architecture artifact {filename}; run "
                "python -m devtools.observability.architecture"
            )

    server = ThreadingHTTPServer((host, port), _handler(store, artifacts))
    url = f"http://{host}:{server.server_port}/"
    print(f"Day 1 Inspector (READ ONLY): {url}")
    print("Close this window or press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=str(DEFAULT_DATABASE))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--open-browser", action="store_true")
    arguments = parser.parse_args()
    serve(
        database=arguments.database,
        host=arguments.host,
        port=arguments.port,
        open_browser=arguments.open_browser,
    )


if __name__ == "__main__":
    main()
