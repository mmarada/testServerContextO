"""Re-classifying stored incidents when the severity rules change."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from config import Settings
from contexto import pipeline
from contexto.memory.context_store import (
    ContextStore,
    read_recent_severity_changes_sync,
)
from contexto.pipeline import _incident_row, _reclassify, _reclassify_incidents
from contexto.severity import DEFAULT_POLICY, policy_from_dict

CAP_REPORTS = policy_from_dict(
    {"rules": [{"pattern": "report_engine.py", "max_severity": "LOW"}]}
)
FLOOR_ARCHIVE = policy_from_dict(
    {"rules": [{"pattern": "archive_service.py", "severity": "HIGH"}]}
)


def _settings(**overrides):
    kw = dict(
        GITHUB_PERSONAL_ACCESS_TOKEN="x",
        GITHUB_OWNER="o",
        GITHUB_REPO="r",
        GOOGLE_API_KEY="k",
        SLACK_WEBHOOK_URL="https://hooks.example/test",
    )
    kw.update(overrides)
    return Settings(**kw)


def _incident(n: int, file_path: str, error: str, count: int, policy=DEFAULT_POLICY):
    trace = {
        "incident_id": f"inc-{n}",
        "trace_id": f"t-{n}",
        "file_path": file_path,
        "line_number": 10 + n,
        "root_cause": "boom",
        "created_at": f"2026-12-03T00:00:0{n}+00:00",
    }
    return _incident_row(trace, {"error": error}, count, policy)


@pytest.fixture
def store(tmp_path: Path) -> ContextStore:
    s = ContextStore(str(tmp_path / "c.db"))
    asyncio.run(s.init())
    return s


def _severities(store: ContextStore) -> dict[str, tuple[str, str]]:
    conn = sqlite3.connect(store.db_path)
    try:
        return {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT incident_id, severity, severity_reason FROM incident_log"
            )
        }
    finally:
        conn.close()


def test_incident_row_records_classification_inputs():
    row = _incident(1, "report_engine.py", "KeyError: 'x'", 3)
    assert row["error_type"] == "KeyError"
    assert row["classified_error_count"] == 3


def test_reclassify_uses_stored_count_not_later_hits():
    row = _incident(1, "report_engine.py", "KeyError: 'x'", 0)
    stored = {**row}
    assert stored["severity"] == "MEDIUM"  # KeyError is a common runtime error
    # Same policy -> nothing to do, however many hits arrived since.
    assert _reclassify([stored], DEFAULT_POLICY) == []
    [change] = _reclassify([stored], CAP_REPORTS)
    assert (change["old_severity"], change["new_severity"]) == ("MEDIUM", "LOW")
    assert 'rules[0] "report_engine.py" caps at LOW' in change["new_reason"]


def test_reason_only_change_is_reported():
    a = policy_from_dict({"rules": [{"pattern": "x.py", "severity": "LOW"},
                                    {"pattern": "archive_service.py", "severity": "HIGH"}]})
    row = _incident(1, "archive_service.py", "OSError: disk", 0, a)
    assert row["severity_reason"].startswith('rules[1]')
    [change] = _reclassify([row], FLOOR_ARCHIVE)
    assert change["old_severity"] == change["new_severity"] == "HIGH"
    assert change["new_reason"].startswith('rules[0]')


def test_apply_updates_rows_audits_and_skips_legacy(store: ContextStore):
    async def go():
        await store.log_incident(_incident(1, "report_engine.py", "KeyError: k", 0))
        await store.log_incident(_incident(2, "archive_service.py", "OSError: d", 0))
        legacy = _incident(3, "report_engine.py", "KeyError: k", 0)
        legacy.pop("error_type"), legacy.pop("classified_error_count")
        await store.log_incident(legacy)
        return await _reclassify_incidents(store, _settings(SLACK_WEBHOOK_URL=""),
                                           CAP_REPORTS, "rules reload #1")

    changes = asyncio.run(go())
    assert [c["incident_id"] for c in changes] == ["inc-1"]
    sev = _severities(store)
    assert sev["inc-1"][0] == "LOW"
    assert sev["inc-2"][0] == "LOW"  # unaffected, still keyword-free LOW
    assert sev["inc-3"][0] == "MEDIUM"  # legacy row left alone
    [audit] = read_recent_severity_changes_sync(store.db_path)
    assert audit["incident_id"] == "inc-1"
    assert (audit["old_severity"], audit["new_severity"]) == ("MEDIUM", "LOW")
    assert audit["cause"] == "rules reload #1"


def test_stale_change_is_not_applied(store: ContextStore):
    async def go():
        await store.log_incident(_incident(1, "report_engine.py", "KeyError: k", 0))
        rows, _ = await store.get_classification_inputs()
        changes = _reclassify(rows, CAP_REPORTS)
        conn = sqlite3.connect(store.db_path)
        conn.execute("UPDATE incident_log SET severity = 'HIGH'")
        conn.commit(), conn.close()
        return await store.apply_severity_changes(changes, "x")

    asyncio.run(go())
    assert _severities(store)["inc-1"][0] == "HIGH"
    assert read_recent_severity_changes_sync(store.db_path) == []


def test_upgraded_digest_incident_is_released_and_alerted(store: ContextStore):
    sent = []

    async def fake_notify(url, payload):
        sent.append(payload)
        return True

    async def go():
        inc = _incident(1, "archive_service.py", "OSError: d", 0)
        assert inc["severity"] == "LOW"
        await store.log_incident(inc)
        await store.queue_incident_for_digest("inc-1")
        with mock.patch.object(pipeline, "notify_slack", fake_notify):
            await _reclassify_incidents(store, _settings(), FLOOR_ARCHIVE, "rules reload #1")
        return await store.get_pending_digest_incidents(), await store.get_recent_webhook_log()

    pending, log = asyncio.run(go())
    assert pending == []
    assert len(sent) == 1 and sent[0]["severity"] == "HIGH"
    assert log[0]["kind"] == "slack:reclassified" and log[0]["success"] == 1


def test_downgrade_keeps_already_digested_and_alerted_rows_quiet(store: ContextStore):
    sent = []

    async def fake_notify(url, payload):
        sent.append(payload)
        return True

    async def go():
        await store.log_incident(_incident(1, "report_engine.py", "KeyError: k", 0))
        with mock.patch.object(pipeline, "notify_slack", fake_notify):
            await _reclassify_incidents(store, _settings(), CAP_REPORTS, "startup")

    asyncio.run(go())
    assert sent == []
    assert _severities(store)["inc-1"][0] == "LOW"


def test_reader_tolerates_db_without_table(tmp_path: Path):
    db = tmp_path / "old.db"
    sqlite3.connect(db).close()
    assert read_recent_severity_changes_sync(db) == []


def test_api_endpoint_returns_changes(store: ContextStore, monkeypatch):
    import app as app_module

    async def go():
        await store.log_incident(_incident(1, "report_engine.py", "KeyError: k", 0))
        await _reclassify_incidents(store, _settings(SLACK_WEBHOOK_URL=""), CAP_REPORTS, "startup")

    asyncio.run(go())
    monkeypatch.setattr(app_module, "_db_path", lambda: store.db_path)
    body = app_module.app.test_client().get("/api/severity-changes").get_json()
    assert [r["new_severity"] for r in body] == ["LOW"]
