import asyncio
import datetime
import os
import traceback
import uuid

import archive_service
import billing_logic
import notification_service
import pricing_engine
import report_engine
import user_service
from flask import Flask, jsonify, render_template_string, request

from contexto.severity import parse_policy_text, preview_reclassification

from contexto.memory.context_store import (
    ContextStore,
    count_pending_digest_sync,
    count_recent_manual_retries_sync,
    read_all_file_contexts_sync,
    read_classification_inputs_sync,
    read_recent_incidents_sync,
    read_recent_webhook_log_sync,
    read_recent_webhook_retries_sync,
    read_recent_severity_changes_sync,
    read_rules_status_sync,
    retry_webhook_now_sync,
    snooze_incident_sync,
)

app = Flask(__name__)


@app.after_request
def _cors_api(resp):
    if request.path.startswith("/api"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def _db_path() -> str:
    try:
        from config import get_settings

        return get_settings().db_path
    except Exception:  # noqa: BLE001
        return os.getenv("DB_PATH", "contexto.db")


def _ensure_schema() -> None:
    async def _go() -> None:
        store = ContextStore(_db_path())
        await store.init()

    asyncio.run(_go())


_ensure_schema()

# This simulates our persistent log database
logs_db = []


def _log_scenario_error(event: str, fn, expected_file: str):
    """Run fn(), capture real traceback in this repo, append to logs_db, return JSON error."""
    trace_id = str(uuid.uuid4())[:8]
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        tb = traceback.extract_tb(e.__traceback__)
        frame = None
        for fr in reversed(tb):
            if fr.filename.endswith(expected_file):
                frame = fr
                break
        if frame is None:
            frame = tb[-1]
        err = "".join(traceback.format_exception_only(type(e), e)).strip()
        logs_db.append(
            {
                "timestamp": datetime.datetime.now().isoformat(),
                "trace_id": trace_id,
                "event": event,
                "error": err,
                "file": os.path.basename(frame.filename),
                "line": frame.lineno,
                "function": frame.name,
            }
        )
        return jsonify({"status": "error", "trace_id": trace_id}), 500
    return jsonify({"status": "ok", "trace_id": trace_id}), 200


@app.route("/")
def index():
    return render_template_string(
        """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Acme Business Portal</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, sans-serif;
      background: #0d0d0d;
      color: #d4d4d8;
      min-height: 100vh;
    }
    header {
      border-bottom: 1px solid #27272a;
      padding: 1.25rem 1.5rem;
      background: #141414;
    }
    header h1 { margin: 0; font-size: 1.25rem; font-weight: 600; color: #fafafa; }
    header p { margin: 0.35rem 0 0; font-size: 0.8rem; color: #71717a; }
    main { padding: 1.5rem; max-width: 1100px; margin: 0 auto; }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 1rem;
    }
    .card {
      border: 1px solid #27272a;
      background: #141414;
      padding: 1rem;
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
    }
    .card h2 { margin: 0; font-size: 0.95rem; color: #fafafa; }
    .card p.desc { margin: 0; font-size: 0.75rem; color: #71717a; line-height: 1.4; flex: 1; }
    button.action {
      border: 1px solid #3f3f46;
      background: #18181b;
      color: #d4d4d8;
      padding: 0.5rem 0.75rem;
      font-size: 0.8rem;
      cursor: pointer;
      text-align: left;
    }
    button.action:hover:not(:disabled) { border-color: #52525b; color: #fafafa; }
    button.action:disabled { opacity: 0.5; cursor: wait; }
    .out { font-family: ui-monospace, monospace; font-size: 0.7rem; color: #a1a1aa; min-height: 2.5rem; word-break: break-all; }
    .out.err { color: #f87171; }
    .out.ok { color: #4ade80; }
  </style>
</head>
<body>
  <header>
    <h1>Acme Business Portal</h1>
    <p>Demo flows — each action logs a production-style exception for ContextO tracing.</p>
  </header>
  <main>
    <div class="grid" id="grid"></div>
  </main>
  <script>
    const cards = [
      { id: 'c1', title: 'Invoice processing', desc: 'Quarterly invoice tax calculation for configured customers.', url: '/api/process-invoice?id=8821' },
      { id: 'c2', title: 'User profile load', desc: 'Fetch profile fields for support and billing (legacy email key).', url: '/api/load-profile?user_id=99' },
      { id: 'c3', title: 'Export report', desc: 'Build revenue export for finance (XLSX / CSV).', url: '/api/export-report?format=xlsx' },
      { id: 'c4', title: 'Send notification', desc: 'Dispatch outbound message on email or Slack channel.', url: '/api/send-notification?channel=email' },
      { id: 'c5', title: 'Apply discount', desc: 'Apply promotional code at checkout.', url: '/api/apply-discount?code=SAVE50' },
      { id: 'c6', title: 'Archive records', desc: 'Soft-delete records before a cutoff date.', url: '/api/archive-records?before=2024-01-01' },
    ];
    const grid = document.getElementById('grid');
    cards.forEach(cfg => {
      const el = document.createElement('div');
      el.className = 'card';
      el.id = cfg.id;
      el.innerHTML = '<h2>' + cfg.title + '</h2><p class="desc">' + cfg.desc + '</p>' +
        '<button class="action" type="button">Run</button><div class="out"></div>';
      grid.appendChild(el);
      const btn = el.querySelector('button');
      const out = el.querySelector('.out');
      btn.addEventListener('click', () => {
        btn.disabled = true;
        out.textContent = 'Loading…';
        out.className = 'out';
        fetch(cfg.url).then(r => r.json().then(j => ({ ok: r.ok, j }))).then(({ ok, j }) => {
          btn.disabled = false;
          if (j && j.trace_id) {
            out.className = 'out ' + (ok ? 'ok' : 'err');
            out.textContent = (ok ? 'OK ' : 'Error ') + 'trace_id: ' + j.trace_id;
          } else {
            out.className = 'out err';
            out.textContent = 'Unexpected response';
          }
        }).catch(e => {
          btn.disabled = false;
          out.className = 'out err';
          out.textContent = String(e);
        });
      });
    });
  </script>
</body>
</html>
        """
    )


@app.route("/api/process-invoice")
def process_invoice():
    return _log_scenario_error(
        "INVOICE_PROCESS_CLICK",
        lambda: billing_logic.process_invoice(str(request.args.get("id", "8821"))),
        "billing_logic.py",
    )


@app.route("/api/load-profile")
def load_profile():
    return _log_scenario_error(
        "PROFILE_LOAD_CLICK",
        lambda: user_service.load_user_profile(request.args.get("user_id", "99")),
        "user_service.py",
    )


@app.route("/api/export-report")
def export_report():
    return _log_scenario_error(
        "EXPORT_REPORT_CLICK",
        lambda: report_engine.generate_export(request.args.get("format", "xlsx")),
        "report_engine.py",
    )


@app.route("/api/send-notification")
def send_notification_route():
    return _log_scenario_error(
        "SEND_NOTIFICATION_CLICK",
        lambda: notification_service.send_notification(
            request.args.get("channel", "email")
        ),
        "notification_service.py",
    )


@app.route("/api/apply-discount")
def apply_discount_route():
    return _log_scenario_error(
        "APPLY_DISCOUNT_CLICK",
        lambda: pricing_engine.apply_discount(request.args.get("code", "SAVE50")),
        "pricing_engine.py",
    )


@app.route("/api/archive-records")
def archive_records_route():
    return _log_scenario_error(
        "ARCHIVE_RECORDS_CLICK",
        lambda: archive_service.archive_records(
            request.args.get("before", "2024-01-01")
        ),
        "archive_service.py",
    )

@app.route('/api/logs')
def get_logs():
    return jsonify(logs_db)


@app.route("/api/incidents")
def get_incidents():
    rows = read_recent_incidents_sync(_db_path(), limit=50)
    return jsonify(rows)


@app.route("/api/file-context")
def get_file_context():
    rows = read_all_file_contexts_sync(_db_path())
    return jsonify(rows)


@app.route("/api/webhook-log")
def get_webhook_log():
    rows = read_recent_webhook_log_sync(_db_path(), limit=50)
    return jsonify(rows)


@app.route("/api/webhook-retries")
def get_webhook_retries():
    rows = read_recent_webhook_retries_sync(_db_path(), limit=50)
    return jsonify(rows)


@app.route("/api/webhook-log/manual-retry-count")
def get_manual_retry_count():
    count = count_recent_manual_retries_sync(_db_path(), hours=168)
    return jsonify({"count": count, "window_hours": 168})


@app.route("/api/incidents/digest-pending-count")
def get_digest_pending_count():
    count = count_pending_digest_sync(_db_path())
    return jsonify({"count": count})


@app.route("/api/rules-status")
def get_rules_status():
    """Which severity rules the pipeline is serving, and the last rejected edit.

    Written by the pipeline process (PolicyReloader.status()); null until the
    pipeline has started at least once against this DB.
    """
    return jsonify(read_rules_status_sync(_db_path()))


@app.route("/api/severity-changes")
def get_severity_changes():
    """Incidents whose severity or reason was re-computed after a rules change."""
    return jsonify(read_recent_severity_changes_sync(_db_path(), limit=10))


MAX_RULES_PREVIEW_BYTES = 64 * 1024


@app.route("/api/severity-rules/preview", methods=["POST", "OPTIONS"])
def preview_severity_rules():
    """Dry-run a severity rules edit against stored incidents; writes nothing.

    Body: the rules YAML as-is (any content type), or JSON
    {"rules_yaml": "..."}. An empty document previews the built-in keyword
    policy, i.e. what unsetting SEVERITY_RULES_PATH would do.

    The comparison is against each incident's *stored* severity, which is
    what the pipeline applied under the rules it is serving now, so the
    answer is exactly what the pipeline's reload replay would change.
    Invalid rules return 400 with the same message the pipeline would log.
    """
    if request.method == "OPTIONS":
        return ("", 204)
    if (request.content_length or 0) > MAX_RULES_PREVIEW_BYTES:
        return jsonify({"ok": False, "error": "rules document too large"}), 413
    if request.is_json:
        body = request.get_json(silent=True)
        text = body.get("rules_yaml") if isinstance(body, dict) else None
        if not isinstance(text, str):
            return jsonify({"ok": False, "error": "expected JSON {\"rules_yaml\": \"...\"}"}), 400
    else:
        text = request.get_data(as_text=True)
    if len(text.encode("utf-8")) > MAX_RULES_PREVIEW_BYTES:
        return jsonify({"ok": False, "error": "rules document too large"}), 413
    try:
        policy = parse_policy_text(text)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    rows, legacy = read_classification_inputs_sync(_db_path())
    return jsonify({"ok": True, **preview_reclassification(rows, legacy, policy)})


@app.route("/api/webhook-retries/<int:retry_id>/retry-now", methods=["POST", "OPTIONS"])
def retry_webhook_now_route(retry_id):
    if request.method == "OPTIONS":
        return ("", 204)
    found = retry_webhook_now_sync(_db_path(), retry_id)
    if not found:
        return jsonify({"ok": False, "error": "retry row not found or not exhausted"}), 404
    return jsonify({"ok": True, "retry_id": retry_id, "status": "pending"})


@app.route("/api/session-events")
def session_events():
    """Optional session stream; empty until wired to a real source."""
    return jsonify([])


@app.route("/api/incidents/<incident_id>/snooze", methods=["POST", "OPTIONS"])
def snooze_incident_route(incident_id):
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    minutes = max(1, int(body.get("minutes", 60)))
    found = snooze_incident_sync(_db_path(), incident_id, minutes)
    if not found:
        return jsonify({"ok": False, "error": "incident not found"}), 404
    return jsonify({"ok": True, "incident_id": incident_id, "snoozed_minutes": minutes})


@app.route("/api/generate-test", methods=["POST", "OPTIONS"])
def generate_test():
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    return jsonify(
        {
            "ok": True,
            "message": "Stub: connect pipeline / LLM to honor this request.",
            "file_path": body.get("file_path"),
            "scenario": (body.get("scenario") or "")[:2000],
        }
    )


@app.route("/dashboard")
def dashboard():
    return render_template_string(
        """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>ContextO Dashboard</title>
  <style>
    :root {
      --bg: #0d1117;
      --panel: #161b22;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
    }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header {
      padding: 1.25rem 1.5rem;
      border-bottom: 1px solid var(--border);
      background: var(--panel);
    }
    h1 { margin: 0; font-size: 1.25rem; font-weight: 600; }
    p.sub { margin: 0.35rem 0 0; color: var(--muted); font-size: 0.9rem; }
    main { padding: 1.25rem 1.5rem 2rem; }
    h2 { font-size: 1rem; margin: 1.5rem 0 0.75rem; color: var(--muted); font-weight: 600; }
    table {
      width: 100%;
      border-collapse: collapse;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
    }
    th, td {
      text-align: left;
      padding: 0.65rem 0.75rem;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
      font-size: 0.85rem;
    }
    th { color: var(--muted); font-weight: 600; background: #131820; }
    tr:last-child td { border-bottom: none; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 0.8rem; }
    .why { color: var(--muted); font-size: 0.7rem; font-weight: 400; max-width: 22rem; white-space: normal; }
    .rules {
      margin: 1rem 0 0;
      padding: 0.6rem 0.8rem;
      border: 1px solid var(--border);
      border-left-width: 4px;
      border-radius: 6px;
      background: var(--panel);
      font-size: 0.85rem;
    }
    .preview { margin: 0 0 1rem; }
    .preview summary { cursor: pointer; color: var(--muted); }
    .preview textarea { width: 100%; box-sizing: border-box; margin: 0.5rem 0; font-family: ui-monospace, monospace; background: transparent; color: inherit; border: 1px solid #333; }
    .preview .err { color: #f87171; white-space: pre-wrap; }
    .preview .muted { color: var(--muted); font-size: 0.85rem; }
    .rules.ok { border-left-color: #4ade80; }
    .rules.bad { border-left-color: #f87171; }
    .rules.idle { border-left-color: var(--muted); color: var(--muted); }
    .changes { margin: -0.5rem 0 1.25rem; font-size: 0.8rem; color: var(--muted); }
    .changes li { margin: 0.15rem 0; }
    .rules .err { margin-top: 0.35rem; color: #f87171; white-space: pre-wrap; }
    .pill {
      display: inline-block;
      padding: 0.1rem 0.45rem;
      border-radius: 999px;
      background: #21262d;
      color: var(--accent);
      font-size: 0.75rem;
    }
  </style>
</head>
<body>
  <header>
    <h1>ContextO <span class="pill">refresh 15s (AJAX)</span></h1>
    <p class="sub">Recent incidents and per-file memory from SQLite</p>
  </header>
  <main>
    <div id="rules-status" class="rules idle">Severity rules: …</div>
    <div id="severity-changes" class="changes" hidden></div>
    <details id="rules-preview" class="preview">
      <summary>Preview a rules edit (dry run, nothing is saved)</summary>
      <textarea id="rules-preview-text" rows="8" spellcheck="false"
        placeholder="rules:&#10;  - pattern: report_engine.py&#10;    max_severity: LOW"></textarea>
      <div><button type="button" onclick="previewRules()">Preview</button>
        <span class="muted">Paste the full rules file you are about to save.</span></div>
      <div id="rules-preview-result"></div>
    </details>
    <h2>Recent incidents <span class="pill" id="digest-pending-count">held for LOW digest: …</span></h2>
    <table>
      <thead>
        <tr>
          <th>trace_id</th>
          <th>severity</th>
          <th>file</th>
          <th>line</th>
          <th>root_cause</th>
          <th>timestamp</th>
        </tr>
      </thead>
      <tbody id="incidents-body"></tbody>
    </table>

    <h2>File context</h2>
    <table>
      <thead>
        <tr>
          <th>file</th>
          <th>errors</th>
          <th>tests</th>
          <th>last_seen</th>
        </tr>
      </thead>
      <tbody id="context-body"></tbody>
    </table>

    <h2>Webhook delivery log <span class="pill" id="manual-retry-count">manual retries (7d): …</span></h2>
    <table>
      <thead>
        <tr>
          <th>kind</th>
          <th>status</th>
          <th>trace_id</th>
          <th>detail</th>
          <th>sent_at</th>
        </tr>
      </thead>
      <tbody id="webhook-body"></tbody>
    </table>

    <h2>Webhook retry queue</h2>
    <table>
      <thead>
        <tr>
          <th>kind</th>
          <th>status</th>
          <th>attempt</th>
          <th>trace_id</th>
          <th>next_attempt_at</th>
          <th>last_error</th>
          <th></th>
        </tr>
      </thead>
      <tbody id="retry-body"></tbody>
    </table>
  </main>
  <script>
    async function load() {
      const [inc, ctx, hooks, retries, manualRetries, digestPending, rules, sevChanges] = await Promise.all([
        fetch('/api/incidents').then(r => r.json()),
        fetch('/api/file-context').then(r => r.json()),
        fetch('/api/webhook-log').then(r => r.json()),
        fetch('/api/webhook-retries').then(r => r.json()),
        fetch('/api/webhook-log/manual-retry-count').then(r => r.json()),
        fetch('/api/incidents/digest-pending-count').then(r => r.json()),
        fetch('/api/rules-status').then(r => r.json()),
        fetch('/api/severity-changes').then(r => r.json()),
      ]);
      document.getElementById('digest-pending-count').textContent =
        `held for LOW digest: ${digestPending.count ?? 0}`;
      document.getElementById('manual-retry-count').textContent =
        `manual retries (7d): ${manualRetries.count ?? 0}`;
      const SEV_COLOR = { HIGH: '#f87171', MEDIUM: '#fbbf24', LOW: '#4ade80' };
      // Every value below comes from SQLite and much of it from traced error
      // text, so all of it is escaped before going into innerHTML.
      const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[c]));
      renderRules(rules, esc);
      renderSeverityChanges(sevChanges, esc, SEV_COLOR);
      const ib = document.getElementById('incidents-body');
      ib.innerHTML = (inc || []).map(r => {
        const sev = (r.severity || 'LOW').toUpperCase();
        const color = SEV_COLOR[sev] || SEV_COLOR.LOW;
        return `<tr>
          <td class="mono">${esc(r.trace_id)}</td>
          <td class="mono"><span style="color:${color};font-weight:600">${esc(sev)}</span>${
            r.severity_reason ? `<div class="why">${esc(r.severity_reason)}</div>` : ''}</td>
          <td class="mono">${esc(r.file_path)}</td>
          <td class="mono">${esc(r.line_number)}</td>
          <td class="mono">${esc((r.root_cause || '').substring(0, 400))}</td>
          <td class="mono">${esc(r.created_at)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="6">No incidents yet</td></tr>';

      const cb = document.getElementById('context-body');
      cb.innerHTML = (ctx || []).map(r => {
        const n = Array.isArray(r.generated_tests) ? r.generated_tests.length : 0;
        return `<tr>
          <td class="mono">${esc(r.file_path)}</td>
          <td class="mono">${esc(r.error_count ?? 0)}</td>
          <td class="mono">${n}</td>
          <td class="mono">${esc(r.updated_at)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="4">No file context yet</td></tr>';

      const wb = document.getElementById('webhook-body');
      wb.innerHTML = (hooks || []).map(r => {
        const ok = !!r.success;
        return `<tr>
          <td class="mono">${esc(r.kind)}</td>
          <td class="mono" style="color:${ok ? '#4ade80' : '#f87171'};font-weight:600">${ok ? 'OK' : 'FAILED'}</td>
          <td class="mono">${esc(r.trace_id)}</td>
          <td class="mono">${esc(r.detail)}</td>
          <td class="mono">${esc(r.sent_at)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="5">No webhook deliveries yet</td></tr>';

      const STATUS_COLOR = { pending: '#fbbf24', succeeded: '#4ade80', exhausted: '#f87171' };
      const rb = document.getElementById('retry-body');
      rb.innerHTML = (retries || []).map(r => {
        const status = r.status || 'pending';
        const color = STATUS_COLOR[status] || STATUS_COLOR.pending;
        const action = status === 'exhausted'
          ? `<button class="mono" onclick="retryNow(${Number(r.id)})">Retry now</button>`
          : '';
        return `<tr>
          <td class="mono">${esc(r.kind)}</td>
          <td class="mono" style="color:${color};font-weight:600">${esc(status.toUpperCase())}</td>
          <td class="mono">${esc(r.attempt ?? 0)}/${esc(r.max_attempts)}</td>
          <td class="mono">${esc(r.trace_id)}</td>
          <td class="mono">${esc(r.next_attempt_at)}</td>
          <td class="mono">${esc(r.last_error)}</td>
          <td>${action}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="7">No retries queued</td></tr>';
    }
    function renderRules(st, esc) {
      const el = document.getElementById('rules-status');
      if (!st) {
        el.className = 'rules idle';
        el.textContent = 'Severity rules: pipeline has not reported yet (start it to see which rules are live).';
        return;
      }
      const thresholds = `HIGH at ${esc(st.high_count_threshold)}+ hits, MEDIUM at ${esc(st.medium_count_threshold)}+`;
      if (!st.path) {
        el.className = 'rules ok';
        el.innerHTML = `Severity rules: built-in keyword policy (SEVERITY_RULES_PATH not set) &middot; ${thresholds}`;
        return;
      }
      const live = `<span class="mono">${esc(st.path)}</span> &middot; ${esc(st.rule_count)} rules &middot; ${thresholds}` +
        ` &middot; loaded ${esc(st.loaded_at)}` + (st.reloads ? ` &middot; ${esc(st.reloads)} hot reloads` : '');
      if (st.last_error) {
        el.className = 'rules bad';
        el.innerHTML = `<strong>Severity rules file rejected at ${esc(st.error_at)}; still serving last good rules.</strong> ` +
          live + `<div class="err mono">${esc(st.last_error)}</div>`;
      } else {
        el.className = 'rules ok';
        el.innerHTML = `Severity rules: ${live}`;
      }
    }
    function renderSeverityChanges(rows, esc, SEV_COLOR) {
      const el = document.getElementById('severity-changes');
      const moves = (rows || []).filter(r => r.old_severity !== r.new_severity);
      if (!moves.length) { el.hidden = true; el.innerHTML = ''; return; }
      const sev = s => `<span style="color:${SEV_COLOR[s] || 'inherit'};font-weight:600">${esc(s)}</span>`;
      el.hidden = false;
      el.innerHTML = 'Re-classified after rules changes:<ul>' + moves.map(r =>
        `<li class="mono">${esc(r.changed_at)} &middot; ${esc(r.file_path)} ${sev(r.old_severity)} &rarr; ${sev(r.new_severity)}` +
        ` <span title="${esc(r.cause)}">(${esc(r.new_reason)})</span></li>`).join('') + '</ul>';
    }
    async function previewRules() {
      const SEV_COLOR = { HIGH: '#f87171', MEDIUM: '#fbbf24', LOW: '#4ade80' };
      const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[c]));
      const out = document.getElementById('rules-preview-result');
      out.textContent = 'Checking…';
      let res;
      try {
        const r = await fetch('/api/severity-rules/preview', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rules_yaml: document.getElementById('rules-preview-text').value }),
        });
        res = await r.json();
      } catch (e) {
        out.innerHTML = `<div class="err">Preview failed: ${esc(e)}</div>`;
        return;
      }
      if (!res.ok) {
        out.innerHTML = `<div class="err">Would be rejected: ${esc(res.error)}</div>`;
        return;
      }
      const sev = s => `<span style="color:${SEV_COLOR[s] || 'inherit'};font-weight:600">${esc(s)}</span>`;
      const moves = res.level_changes || [];
      let html = `<p class="mono">${esc(res.rule_count)} rules &middot; checked ${esc(res.checked)} incidents` +
        ` &middot; ${esc(moves.length)} would change level, ${esc(res.reason_only)} reason only` +
        ` &middot; ${esc(res.would_alert)} would alert Slack` +
        (res.legacy_skipped ? ` &middot; ${esc(res.legacy_skipped)} older incidents not checked` : '') + '</p>';
      if (moves.length) {
        html += '<ul>' + moves.map(c =>
          `<li class="mono">${esc(c.file_path)} ${sev(c.old_severity)} &rarr; ${sev(c.new_severity)}` +
          ` (${esc(c.new_reason)})${c.would_alert ? ' &middot; <strong>alerts</strong>' : ''}</li>`).join('') + '</ul>';
      }
      out.innerHTML = html;
    }
    async function retryNow(retryId) {
      await fetch(`/api/webhook-retries/${retryId}/retry-now`, { method: 'POST' });
      load();
    }
    load();
    setInterval(load, 15000);
  </script>
</body>
</html>
        """
    )


if __name__ == '__main__':
    # Using 127.0.0.1 explicitly and disabling the reloader can help stability
    app.run(host='127.0.0.1', port=5000, debug=False)