"""
Tests for DB-level append-only audit (agent/audit_db.py, roadmap item 10).

Verifies the contract: disabled is a silent no-op; enabled inserts an
append-only row and chains a kind=db_audit event to the router ledger
fire-and-forget; an insert failure still chains (stored=False) without
raising; a hung router feed never blocks the request. Plain-sync
(``pytestmark = []``) matching tests/agent/test_audit_feed.py.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api
from agent import audit_db, audit_feed

pytestmark = []


@pytest.fixture
def api_client():
    # No `with`: entering the context manager runs lifespan, which tries to
    # reach the real database. These tests exercise handlers, not startup.
    return TestClient(api.app)


def _enable(monkeypatch, value="1"):
    monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", value)


class TestEnabled:
    def test_off_by_default(self, monkeypatch):
        monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", "")
        assert audit_db.enabled() is False

    def test_on_with_1(self, monkeypatch):
        _enable(monkeypatch)
        assert audit_db.enabled() is True

    def test_off_with_garbage(self, monkeypatch):
        monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", "maybe")
        assert audit_db.enabled() is False


class TestRecord:
    def test_disabled_inserts_and_fires_nothing(self, monkeypatch):
        monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", "")
        calls = []
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        monkeypatch.setattr(audit_feed, "fire", lambda *a, **k: calls.append((a, k)))
        ok = asyncio.run(audit_db.record("document_read", "documents/1", actor="alice"))
        assert ok is False
        assert calls == []

    def test_enabled_inserts_and_chains(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        fired = []
        monkeypatch.setattr(
            audit_feed, "fire", lambda kind, fields, **kw: fired.append((kind, fields, kw))
        )
        ok = asyncio.run(
            audit_db.record("document_read", "documents/1", actor="alice", payload={"n": 1})
        )
        assert ok is True
        assert audit_db._insert.await_args.args == (
            "alice",
            "document_read",
            "documents/1",
            {"n": 1},  # _insert receives the dict; json.dumps happens inside it
        )
        assert len(fired) == 1
        kind, fields, kw = fired[0]
        assert kind == "db_audit"
        assert fields["resource"] == "documents/1"
        assert fields["action"] == "document_read"
        assert fields["actor"] == "alice"
        assert fields["payload"] == {"n": 1}
        assert fields["stored"] is True
        assert kw == {"source": "agent-db"}

    def test_insert_failure_still_chains_no_raise(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=False))
        fired = []
        monkeypatch.setattr(
            audit_feed, "fire", lambda kind, fields, **kw: fired.append((kind, fields, kw))
        )
        ok = asyncio.run(audit_db.record("search", "/search/hybrid", actor="alice"))
        assert ok is False
        assert len(fired) == 1
        assert fired[0][1]["stored"] is False

    def test_actor_from_request_principal(self, monkeypatch):
        _enable(monkeypatch)
        principal = SimpleNamespace(username="bob", subject="sub-9")
        request = SimpleNamespace(state=SimpleNamespace(principal=principal))
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        monkeypatch.setattr(audit_feed, "fire", lambda *a, **k: None)
        ok = asyncio.run(audit_db.record("document_read", "documents/2", request=request))
        assert ok is True
        assert audit_db._insert.await_args.args[0] == "bob"

    def test_missing_principal_anonymous(self, monkeypatch):
        _enable(monkeypatch)
        request = SimpleNamespace(state=SimpleNamespace())
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        monkeypatch.setattr(audit_feed, "fire", lambda *a, **k: None)
        asyncio.run(audit_db.record("document_read", "documents/2", request=request))
        assert audit_db._insert.await_args.args[0] == "anonymous"


class TestInstrumentedRoutes:
    def test_search_hybrid_audited_when_enabled(self, monkeypatch):
        _enable(monkeypatch)
        fired = []
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        monkeypatch.setattr(
            audit_feed, "fire", lambda kind, fields, **kw: fired.append((kind, fields, kw))
        )
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=[])):
            client = TestClient(api.app)
            resp = client.post("/search/hybrid", json={"query": "q", "limit": 3})

        assert resp.status_code == 200
        db_events = [f for f in fired if f[0] == "db_audit"]
        assert len(db_events) == 1
        fields = db_events[0][1]
        assert fields["resource"] == "/search/hybrid"
        assert fields["action"] == "POST /search/hybrid"
        assert fields["actor"] == "anonymous"
        assert fields["stored"] is True
        assert db_events[0][2] == {"source": "agent-db"}

    def test_no_audit_when_disabled(self, monkeypatch):
        monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", "")
        fired = []
        monkeypatch.setattr(
            audit_feed, "fire", lambda kind, fields, **kw: fired.append((kind, fields, kw))
        )
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=[])):
            client = TestClient(api.app)
            resp = client.post("/search/hybrid", json={"query": "q", "limit": 3})

        assert resp.status_code == 200
        # The route's pre-existing direct-access audit still fires; the DB
        # audit must not. Assert no db_audit kind reached the feed.
        assert [f for f in fired if f[0] == "db_audit"] == []

    def test_health_not_audited(self, monkeypatch):
        _enable(monkeypatch)
        fired = []
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))
        monkeypatch.setattr(
            audit_feed, "fire", lambda kind, fields, **kw: fired.append((kind, fields, kw))
        )
        client = TestClient(api.app)
        resp = client.get("/health")
        assert resp.status_code == 200
        assert fired == []

    def test_hung_router_never_blocks_request(self, monkeypatch):
        """A stuck router feed must not delay or fail the request (item 10)."""
        _enable(monkeypatch)
        monkeypatch.setattr(audit_db, "_insert", AsyncMock(return_value=True))

        async def hang(*args, **kwargs):
            await asyncio.sleep(3600)

        monkeypatch.setattr(audit_feed, "post_audit_event", hang)
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=[])):
            client = TestClient(api.app)
            resp = client.post("/search/hybrid", json={"query": "q", "limit": 3})

        assert resp.status_code == 200
