"""Rules-file status: PolicyReloader.status() -> rules_status row -> /api/rules-status."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path

import pytest

from contexto.memory.context_store import ContextStore, read_rules_status_sync
from contexto.severity import PolicyReloader

CAP_ARCHIVE = 'rules:\n  - pattern: "archive_service.py"\n    max_severity: LOW\n'
TWO_RULES = CAP_ARCHIVE + '  - pattern: "report_engine.py"\n    severity: HIGH\n'


def _write(path: Path, text: str, mtime_ns: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.fixture
def rules(tmp_path: Path) -> Path:
    p = tmp_path / "rules.yaml"
    _write(p, CAP_ARCHIVE, 1_000_000_000_000)
    return p


def test_status_without_rules_file_reports_builtin_policy():
    st = PolicyReloader("", log=lambda m: None).status()
    assert st["path"] == ""
    assert st["rule_count"] == 0
    assert st["last_error"] is None and st["error_at"] is None
    assert st["reloads"] == 0 and st["loaded_at"]


def test_rejected_edit_is_reported_and_cleared_by_a_fix(rules: Path):
    r = PolicyReloader(str(rules), log=lambda m: None)
    first = r.status()
    assert first["rule_count"] == 1 and first["last_error"] is None

    _write(rules, "rules: [{pattern: x, severity: SEV1}]", 2_000_000_000_000)
    r.current()
    bad = r.status()
    assert "rules[0]" in bad["last_error"] and bad["error_at"]
    # Last good policy is what's still being served, and it says so.
    assert bad["rule_count"] == 1
    assert bad["loaded_at"] == first["loaded_at"]
    assert bad["reloads"] == 0
    assert bad != first

    # Polling the same bad revision again doesn't change the snapshot,
    # so the pipeline won't rewrite the row every tick.
    r.current()
    assert r.status() == bad

    _write(rules, TWO_RULES, 3_000_000_000_000)
    r.current()
    good = r.status()
    assert good["last_error"] is None and good["error_at"] is None
    assert good["rule_count"] == 2 and good["reloads"] == 1


def test_missing_file_is_reported(rules: Path):
    r = PolicyReloader(str(rules), log=lambda m: None)
    rules.unlink()
    r.current()
    st = r.status()
    assert st["last_error"] == f"{rules} is missing"
    assert st["rule_count"] == 1


def test_fixing_back_to_same_rules_clears_error_without_counting_a_reload(rules: Path):
    r = PolicyReloader(str(rules), log=lambda m: None)
    _write(rules, "rules: [", 2_000_000_000_000)
    r.current()
    assert r.status()["last_error"]
    _write(rules, CAP_ARCHIVE, 3_000_000_000_000)
    r.current()
    st = r.status()
    assert st["last_error"] is None and st["error_at"] is None and st["reloads"] == 0


def test_store_round_trip_upserts_single_row(tmp_path: Path, rules: Path):
    db = tmp_path / "ctx.db"
    store = ContextStore(str(db))
    asyncio.run(store.init())
    assert read_rules_status_sync(db) is None

    r = PolicyReloader(str(rules), log=lambda m: None)
    asyncio.run(store.write_rules_status(r.status()))
    _write(rules, "rules: [{pattern: x, severity: SEV1}]", 2_000_000_000_000)
    r.current()
    asyncio.run(store.write_rules_status(r.status()))

    row = read_rules_status_sync(db)
    assert row["id"] == 1 and row["updated_at"]
    for k, v in r.status().items():
        assert row[k] == v, k
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rules_status").fetchone()[0] == 1


def test_reader_tolerates_db_from_before_rules_status(tmp_path: Path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE incident_log (incident_id TEXT PRIMARY KEY)")
    assert read_rules_status_sync(db) is None


def test_api_and_dashboard(tmp_path: Path, rules: Path, monkeypatch):
    db = tmp_path / "api.db"
    monkeypatch.setenv("DB_PATH", str(db))
    import app as app_module

    monkeypatch.setattr(app_module, "_db_path", lambda: str(db))
    asyncio.run(ContextStore(str(db)).init())
    client = app_module.app.test_client()

    assert client.get("/api/rules-status").get_json() is None

    r = PolicyReloader(str(rules), log=lambda m: None)
    asyncio.run(ContextStore(str(db)).write_rules_status(r.status()))
    got = client.get("/api/rules-status").get_json()
    assert got["path"] == str(rules) and got["rule_count"] == 1

    html = client.get("/dashboard").get_data(as_text=True)
    assert 'id="rules-status"' in html and "/api/rules-status" in html
    # No raw interpolation of DB values left in the dashboard template.
    for raw in ("${(r.", "${r.line_number", "${r.error_count", "${sev}", "${r.id}"):
        assert raw not in html, raw
