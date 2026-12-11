"""Dry-run preview of a severity rules edit (POST /api/severity-rules/preview)."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from contexto import pipeline
from contexto.memory.context_store import ContextStore, read_classification_inputs_sync
from contexto.pipeline import _reclassify_incidents
from contexto.severity import parse_policy_text, preview_reclassification
from tests.test_reclassify import _incident, _settings

CAP_AND_FLOOR = """
rules:
  - pattern: report_engine.py
    max_severity: LOW
  - pattern: archive_service.py
    severity: HIGH
"""


def _dump(db_path: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        inc = conn.execute(
            "SELECT incident_id, severity, severity_reason, digest_queued_at "
            "FROM incident_log ORDER BY incident_id"
        ).fetchall()
        audit = conn.execute("SELECT COUNT(*) FROM severity_changes").fetchone()
        return inc + [audit]
    finally:
        conn.close()


@pytest.fixture
def seeded(tmp_path: Path) -> ContextStore:
    """report (MEDIUM, KeyError), archive (LOW, queued for digest),
    billing (HIGH via keyword), a second archive row already alerted (not in
    the digest), and one legacy row with no stored inputs."""
    store = ContextStore(str(tmp_path / "c.db"))

    async def go():
        await store.init()
        await store.log_incident(_incident(1, "report_engine.py", "KeyError: k", 0))
        await store.log_incident(_incident(2, "archive_service.py", "OSError: d", 0))
        await store.queue_incident_for_digest("inc-2")
        await store.log_incident(_incident(3, "billing_logic.py", "ValueError: v", 0))
        await store.log_incident(_incident(5, "archive_service.py", "OSError: e", 0))
        legacy = _incident(4, "report_engine.py", "KeyError: k", 0)
        legacy.pop("error_type"), legacy.pop("classified_error_count")
        await store.log_incident(legacy)

    asyncio.run(go())
    return store


@pytest.fixture
def client(seeded: ContextStore, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_db_path", lambda: seeded.db_path)
    return app_module.app.test_client()


def test_parse_policy_text_reports_yaml_syntax_as_value_error():
    with pytest.raises(ValueError, match="invalid YAML"):
        parse_policy_text("rules: [\n  - pattern: x")
    with pytest.raises(ValueError, match=r"rules\[0\]: severity must be one of"):
        parse_policy_text("rules:\n  - pattern: x.py\n    severity: SEV1\n")
    assert parse_policy_text("").rules == ()  # empty file = built-in policy


def test_preview_summarises_moves_alerts_and_legacy(seeded: ContextStore):
    rows, legacy = read_classification_inputs_sync(seeded.db_path)
    out = preview_reclassification(rows, legacy, parse_policy_text(CAP_AND_FLOOR))
    assert (out["rule_count"], out["checked"], out["legacy_skipped"]) == (2, 4, 1)
    assert out["transitions"] == {"LOW->HIGH": 2, "MEDIUM->LOW": 1}
    # Highest new level first; only the digest-held upgrade alerts.
    moves = [(c["incident_id"], c["new_severity"], c["would_alert"]) for c in out["level_changes"]]
    assert sorted(moves[:2]) == [("inc-2", "HIGH", True), ("inc-5", "HIGH", False)]
    assert moves[2] == ("inc-1", "LOW", False)
    assert out["would_alert"] == 1
    assert out["reason_only"] == 0


def test_preview_matches_what_the_pipeline_then_applies(seeded: ContextStore):
    policy = parse_policy_text(CAP_AND_FLOOR)
    rows, legacy = read_classification_inputs_sync(seeded.db_path)
    preview = preview_reclassification(rows, legacy, policy)

    sent = []

    async def fake_notify(url, payload):
        sent.append(payload["incident_id"])
        return True

    with mock.patch.object(pipeline, "notify_slack", fake_notify):
        applied = asyncio.run(
            _reclassify_incidents(seeded, _settings(), policy, "rules reload #1")
        )
    applied_moves = {
        (c["incident_id"], c["old_severity"], c["new_severity"])
        for c in applied
        if c["old_severity"] != c["new_severity"]
    }
    previewed = {
        (c["incident_id"], c["old_severity"], c["new_severity"])
        for c in preview["level_changes"]
    }
    assert previewed == applied_moves
    assert sent == [c["incident_id"] for c in preview["level_changes"] if c["would_alert"]]


def test_api_preview_writes_nothing(client, seeded: ContextStore):
    before = _dump(seeded.db_path)
    res = client.post("/api/severity-rules/preview", json={"rules_yaml": CAP_AND_FLOOR})
    assert res.status_code == 200
    body = res.get_json()
    assert body["ok"] is True and body["would_alert"] == 1
    assert len(body["level_changes"]) == 3
    assert _dump(seeded.db_path) == before


def test_api_accepts_raw_yaml_body(client):
    res = client.post(
        "/api/severity-rules/preview",
        data=CAP_AND_FLOOR,
        content_type="application/x-yaml",
    )
    assert res.status_code == 200
    assert res.get_json()["transitions"] == {"LOW->HIGH": 2, "MEDIUM->LOW": 1}


def test_api_same_rules_as_stored_changes_nothing(client):
    # Rows were classified under the built-in policy, so previewing it is a no-op.
    body = client.post("/api/severity-rules/preview", json={"rules_yaml": ""}).get_json()
    assert body["ok"] and body["level_changes"] == [] and body["reason_only"] == 0


def test_api_rejects_invalid_rules_with_pipeline_message(client):
    res = client.post(
        "/api/severity-rules/preview",
        json={"rules_yaml": "rules:\n  - pattern: a.py\n    severity: HIGH\n    max_severity: LOW\n"},
    )
    assert res.status_code == 400
    assert res.get_json() == {
        "ok": False,
        "error": "severity rules[0]: severity HIGH is above max_severity LOW",
    }
    assert client.post("/api/severity-rules/preview", json={"yaml": "x"}).status_code == 400


def test_api_rejects_oversized_document(client):
    big = "# " + "x" * (64 * 1024) + "\n"
    res = client.post("/api/severity-rules/preview", data=big, content_type="text/plain")
    assert res.status_code == 413


def test_sync_reader_handles_db_without_inputs_columns(tmp_path: Path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE incident_log (incident_id TEXT, severity TEXT)")
    conn.commit(), conn.close()
    assert read_classification_inputs_sync(db) == ([], 0)
