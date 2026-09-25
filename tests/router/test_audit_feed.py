"""
Tests for POST /router/audit/ingest — the sibling-process audit feed.

The opal agent posts direct-access events here (roadmap item 13). The
ledger chain is single-writer, so the router appends on the caller's behalf
under its own lock; the endpoint is guarded by the ROUTER_INGEST_API_KEY
convention, the same as /router/audit/anchor.

Plain-sync (``pytestmark = []``), mirroring test_audit.py / test_grounding.py.
The ledger file and key are pointed at a pytest tmp dir via monkeypatched
config attributes — the real ``~/.openhands/audit/`` ledger is never touched.
"""

import json

import pytest
from fastapi.testclient import TestClient

from router import audit, config
from router.main import app


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Point the audit config at a throwaway tmp dir and set an ingest key."""
    monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
    monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
    monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", "test-ingest-key")
    audit.reset()
    return tmp_path


@pytest.fixture
def client(ledger):
    return TestClient(app)


def _read_all(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _post(client, payload, key="test-ingest-key"):
    headers = {"X-Session-API-Key": key} if key else {}
    return client.post("/router/audit/ingest", json=payload, headers=headers)


class TestAuditIngest:
    def test_disabled_when_key_not_configured(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
        monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
        monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
        monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", None)
        audit.reset()
        resp = _post(TestClient(app), {"kind": "document_read", "fields": {}})
        assert resp.status_code == 503
        assert resp.json()["detail"] == "audit ingest key not configured"

    def test_missing_key_rejected(self, client):
        assert _post(client, {"kind": "document_read", "fields": {}}, key=None).status_code == 401

    def test_wrong_key_rejected(self, client):
        assert _post(client, {"kind": "document_read", "fields": {}}, key="nope").status_code == 401

    def test_bearer_key_accepted(self, client):
        resp = client.post(
            "/router/audit/ingest",
            json={"kind": "document_read", "fields": {"resource": "search/hybrid"}},
            headers={"Authorization": "Bearer test-ingest-key"},
        )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_appends_chained_event(self, client):
        resp = _post(
            client,
            {
                "kind": "document_read",
                "source": "agent-direct",
                "conversation_id": "conv-1",
                "fields": {
                    "resource": "document",
                    "document_id": "doc-1",
                    "actor": "alice",
                    "outcome": "ok",
                },
            },
        )
        assert resp.status_code == 200
        seq = resp.json()["seq"]

        record = _read_all(config.ROUTER_AUDIT_FILE)[-1]
        assert record["seq"] == seq
        assert record["kind"] == "document_read"
        assert record["source"] == "agent-direct"
        assert record["conversation_id"] == "conv-1"
        # append_audit merges `fields` into the record body (not nested).
        assert record["resource"] == "document"
        assert record["document_id"] == "doc-1"
        assert record["actor"] == "alice"
        assert record["outcome"] == "ok"
        assert audit.verify()["ok"] is True

    def test_fields_source_cannot_override_top_level(self, client):
        resp = _post(
            client,
            {"kind": "document_read", "source": "agent-direct", "fields": {"source": "spoofed"}},
        )
        assert resp.status_code == 200
        record = _read_all(config.ROUTER_AUDIT_FILE)[-1]
        assert record["source"] == "agent-direct"

    def test_disabled_ledger_is_503(self, ledger, monkeypatch, client):
        monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", False)
        audit.reset()
        resp = _post(client, {"kind": "document_read", "fields": {}})
        assert resp.status_code == 503
        assert resp.json()["detail"] == "audit ledger unavailable"
