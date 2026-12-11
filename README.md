# ContextO

ContextO is an AI-powered SRE agent platform that correlates live application errors with GitHub source code, persists incidents in SQLite, generates regression tests, and can optionally re-run those tests when new commits touch previously failing files.

## Components

| Piece | Role |
| --- | --- |
| `app.py` | Demo Flask app that emits structured errors and serves `/api/logs`, `/api/incidents`, `/api/file-context`, `/api/rules-status`, and `/dashboard` (every cell escaped; traced error text is untrusted). |
| `live_tools_server.py` | FastMCP stdio server: `get_live_system_logs` (HTTP poll) and `get_recent_incidents` (SQLite). |
| `live_agent.py` | LangGraph ReAct tracer exposed as `run_tracer()` for reuse by the pipeline. |
| `contexto/pipeline.py` | Long-running orchestration loop: poll logs → trace → store → generate tests → commit guard. |
| `contexto/memory/context_store.py` | Async `aiosqlite` persistence for `file_context` and `incident_log`. |
| `contexto/notifications/slack_notifier.py` | Sends a Block Kit Slack message via Incoming Webhook whenever a new bug signature is correlated. |

## Setup

1. Create a virtual environment and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. Create a `.env` file in the project root with:

- `GOOGLE_API_KEY` — Gemini API key
- `GITHUB_OWNER`, `GITHUB_REPO` — target repository
- `GITHUB_PERSONAL_ACCESS_TOKEN` (or `GITHUB_PERSONAL_TOKEN`) — fine-scoped PAT for MCP GitHub server
- Optional: `LOG_SOURCE_URL` (default `http://127.0.0.1:5000/api/logs`), `POLL_INTERVAL`, `COMMIT_POLL_INTERVAL`, `DB_PATH`, `LLM_MODEL`
- Optional: `SLACK_WEBHOOK_URL` — Slack Incoming Webhook URL; when set, a Block Kit notification is posted for every new unique bug signature correlated
- Optional: `RECURRENCE_ALERT_INTERVAL` (default `10`) — a Slack recurrence alert fires every Nth time a known bug re-occurs; set to `0` to disable recurrence alerts entirely
- Optional: `RETRY_BASE_DELAY_SECONDS` (default `30`), `RETRY_MAX_ATTEMPTS` (default `5`) — backoff/attempt-cap for the failed-webhook retry queue; delay doubles each attempt (`RETRY_BASE_DELAY_SECONDS * 2^attempt`)
- Optional: `LOW_DIGEST_INTERVAL_HOURS` (default `0` = off) — when > 0, new LOW-severity incidents skip the per-incident Slack alert and are batched into one digest message every N hours (e.g. `24` for daily); HIGH/MEDIUM still alert immediately. Digest sends are logged to the webhook delivery log as `slack:low_digest`, and the dashboard shows how many incidents are currently held
- Optional: `SEVERITY_RULES_PATH` — YAML file overriding severity per file-path glob (see `severity_rules.example.yaml`). Each rule sets a `severity` floor and/or `max_severity` ceiling; first match wins, and a rule's `severity` floor replaces the built-in money/auth keyword check for that file. `high_count_threshold` / `medium_count_threshold` (defaults `5` / `2`) tune hit-count escalation. The file is validated at pipeline startup, so a typo fails loudly instead of mis-ranking incidents. After startup it is hot-reloaded: edits are picked up on the next poll tick (one `stat()` per tick, re-parsed only when mtime/size/inode change, so atomic-rename saves count), and a bad edit or a deleted file is logged once and ignored, keeping the last good policy instead of crashing or reverting to the built-in keyword rules. The pipeline mirrors what it is serving into a `rules_status` SQLite row (written only when it changes), exposed at `GET /api/rules-status` and as a banner at the top of `/dashboard`: rule count, thresholds, when the live rules were loaded, hot-reload count, and, in red, the rejected edit's error and time, so "serving last good rules" is visible without reading pipeline stdout. Every incident records a one-line `severity_reason` naming what decided its level (e.g. `rules[0] "tests/*" caps at LOW (would be HIGH: critical path keyword 'auth')`, `file seen 7x (>= 5)`), shown under the severity badge in Slack, `/dashboard`, and the React Incidents page When the rules change (a hot reload, or a pipeline restart with an edited file), existing incidents are re-classified with the error type and hit count recorded when they were first seen, so only the rules can move them; later recurrences are not folded in. Each change is appended to a `severity_changes` table, exposed at `GET /api/severity-changes` and listed under the rules banner on `/dashboard`. A LOW incident still waiting in the digest that becomes MEDIUM/HIGH is pulled out of the digest and sent to Slack on its own (`slack:reclassified`); downgrades never alert. Incidents logged before this feature have no stored inputs and are left as they are. To check an edit before saving it, paste the whole file into **Preview a rules edit** on `/dashboard` (or `POST /api/severity-rules/preview` with the YAML as the body, or JSON `{"rules_yaml": "..."}`): it runs the same replay against stored incidents without writing anything and returns which incidents would change level, how many changes are reason-only, how many would alert Slack, and how many older incidents could not be checked. An invalid file returns 400 with the exact error the pipeline would log; an empty document previews the built-in keyword policy.

3. Start the demo app (terminal 1):

```bash
python app.py
```

4. Run the pipeline (terminal 2). By default this also starts the **React UI** (`npm run dev` in `frontend/`) when `frontend/node_modules` exists — open **http://127.0.0.1:5173**. Skip the UI with `CONTEXTO_SKIP_UI=1`.

```bash
python -m contexto.pipeline
# or: CONTEXTO_SKIP_UI=1 python -m contexto.pipeline
```

5. Trigger an error from the Foster portal in the browser (`http://127.0.0.1:5000/`), then watch the pipeline logs. Open `http://127.0.0.1:5000/dashboard` for incidents and file context.

## Standalone tracer

```bash
python live_agent.py
```

Runs a minimal `run_tracer` demo (requires MCP subprocesses and valid API keys).

## Regression tests

Generated tests are written under `tests/regression/` by `commit_guard` when a commit touches a file that has stored `generated_tests`. Shared path setup lives in `tests/conftest.py`.

## Node / MCP

The same MCP layout as before is preserved: GitHub server via `npx @modelcontextprotocol/server-github` and the local `live_tools_server.py` subprocess. Ensure `npx` and `node` are on `PATH` (the code also prepends `/opt/homebrew/bin` on macOS).

## Database

SQLite file defaults to `contexto.db` in the working directory. Incidents are deduplicated on `trace_id` at insert time.

## React frontend (`frontend/`)

Single-page **ContextO** UI (Vite + React + Tailwind): Connect, Live trace, Incidents, and Test suite. It talks to the same Flask APIs (`/api/logs`, `/api/incidents`, `/api/file-context`, `/api/session-events`, `POST /api/generate-test`). Dev server proxies `/api` to Flask so you can use relative URLs like `/api/logs` or the default absolute `http://127.0.0.1:5000/api/logs` (CORS is enabled on `/api/*` in `app.py`).

### Run alongside Flask

Terminal 1 — API + demo logs:

```bash
python app.py
```

Terminal 2 — Vite dev server (from repo root):

```bash
cd frontend
npm install
npm run dev
```

Open **http://127.0.0.1:5173**. Use **Connect** to validate GitHub + log URLs, then **Start monitoring** to enable Live trace polling. Production build:

```bash
cd frontend
npm run build
```

Static output is written to `frontend/dist/` (serve with any static host, or point Vite preview at the same machine as Flask).
# testServerContextO
# testServerContextO
