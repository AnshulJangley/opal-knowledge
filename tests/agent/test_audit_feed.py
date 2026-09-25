"""
Tests for the agent -> router audit feed (agent/audit_feed.py, roadmap item 13).

Verifies the fire-and-forget contract: a disabled feed is a silent no-op,
posts carry the right payload and ingest-key header, and a dead or slow router
never raises into the caller. Plain-sync (``pytestmark = []``); the async
functions are driven with ``asyncio.run`` so the file behaves identically with
or without pytest-asyncio. The instrumented routes are covered here too by
hitting /search/hybrid with the search tool mocked and the feed spy'd.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api
from agent import audit_feed
from agent.audit_feed import actor_of, feed_enabled, fire, post_audit_event

pytestmark = []

URL = "http://127.0.0.1:8060/router/audit/ingest"


@pytest.fixture
def api_client():
    # No `with`: entering the context manager runs lifespan, which tries to
    # reach the real database. These tests exercise handlers, not startup.
    return TestClient(api.app)


def _enable(monkeypatch, key="test-ingest-key"):
    monkeypatch.setattr(audit_feed, "INGEST_KEY", key)
    monkeypatch.setattr(audit_feed, "ROUTER_AUDIT_URL", URL)


class TestFeedConfig:
    def test_feed_disabled_without_key(self, monkeypatch):
        monkeypatch.setattr(audit_feed, "INGEST_KEY", "")
        monkeypatch.setattr(audit_feed, "ROUTER_AUDIT_URL", URL)
        assert feed_enabled() is False

    def test_feed_disabled_without_url(self, monkeypatch):
        monkeypatch.setattr(audit_feed, "INGEST_KEY", "k")
        monkeypatch.setattr(audit_feed, "ROUTER_AUDIT_URL", "")
        assert feed_enabled() is False

    def test_feed_enabled_with_both(self, monkeypatch):
        _enable(monkeypatch)
        assert feed_enabled() is True


class TestActorOf:
    def test_anonymous_when_no_principal(self):
        request = SimpleNamespace(state=SimpleNamespace())
        assert actor_of(request) == "anonymous"

    def test_principal_username_wins(self):
        principal = SimpleNamespace(username="alice", subject="sub-1")
        request = SimpleNamespace(state=SimpleNamespace(principal=principal))
        assert actor_of(request) == "alice"

    def test_principal_falls_back_to_subject(self):
        principal = SimpleNamespace(username=None, subject="sub-1")
        request = SimpleNamespace(state=SimpleNamespace(principal=principal))
        assert actor_of(request) == "sub-1"


class TestPostAuditEvent:
    def test_disabled_returns_false(self, monkeypatch):
        monkeypatch.setattr(audit_feed, "INGEST_KEY", "")
        assert asyncio.run(post_audit_event("document_read", {})) is False

    def test_posts_payload_and_returns_true(self, monkeypatch):
        _enable(monkeypatch)
        captured = {}

        class FakeResponse:
            status_code = 200

        class FakeClient:
            def __init__(self, timeout):
                captured["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json, headers):
                captured.update(url=url, json=json, headers=headers)
                return FakeResponse()

        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

        ok = asyncio.run(
            post_audit_event(
                "document_read",
                {"resource": "search/hybrid", "outcome": "ok"},
                source="agent-direct",
                conversation_id="conv-1",
            )
        )
        assert ok is True
        assert captured["url"] == URL
        assert captured["json"]["kind"] == "document_read"
        assert captured["json"]["source"] == "agent-direct"
        assert captured["json"]["conversation_id"] == "conv-1"
        assert captured["json"]["fields"] == {
            "resource": "search/hybrid",
            "outcome": "ok",
        }
        assert captured["headers"]["X-Session-API-Key"] == "test-ingest-key"

    def test_non_2xx_returns_false(self, monkeypatch):
        _enable(monkeypatch)

        class FakeResponse:
            status_code = 503

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json, headers):
                return FakeResponse()

        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
        assert asyncio.run(post_audit_event("document_read", {})) is False

    def test_network_failure_never_raises(self, monkeypatch):
        _enable(monkeypatch)

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json, headers):
                raise TimeoutError("router hung")

        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
        assert asyncio.run(post_audit_event("document_read", {})) is False


class TestFire:
    def test_fire_disabled_is_noop(self, monkeypatch):
        monkeypatch.setattr(audit_feed, "INGEST_KEY", "")
        monkeypatch.setattr(audit_feed, "ROUTER_AUDIT_URL", URL)
        calls = []
        monkeypatch.setattr(audit_feed, "post_audit_event", lambda *a, **k: calls.append(a))
        fire("document_read", {"resource": "x"})
        assert calls == []

    def test_fire_schedules_task_when_enabled(self, monkeypatch):
        _enable(monkeypatch)
        calls = []

        async def fake_post(kind, fields, **kw):
            calls.append((kind, fields, kw))
            return True

        monkeypatch.setattr(audit_feed, "post_audit_event", fake_post)

        async def main():
            fire("document_read", {"resource": "x"}, source="agent-direct")
            for _ in range(10):
                await asyncio.sleep(0)
                if calls:
                    break

        asyncio.run(main())
        assert len(calls) == 1
        kind, fields, kw = calls[0]
        assert kind == "document_read"
        assert fields == {"resource": "x"}
        assert kw == {"source": "agent-direct", "conversation_id": None}

    def test_fire_without_running_loop_drops_quietly(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(audit_feed, "post_audit_event", lambda *a, **k: None)
        # Called from a plain sync context: no running loop, no crash.
        fire("document_read", {})


class TestInstrumentedRoutes:
    def test_search_hybrid_fires_document_read(self, monkeypatch):
        """The route posts a direct-access event with actor filled in."""
        calls = []
        monkeypatch.setattr(audit_feed, "fire", lambda kind, fields, **kw: calls.append((kind, fields, kw)))
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=[])):
            client = TestClient(api.app)
            resp = client.post("/search/hybrid", json={"query": "tenant isolation", "limit": 5})

        assert resp.status_code == 200
        assert len(calls) == 1
        kind, fields, kw = calls[0]
        assert kind == "document_read"
        assert fields["resource"] == "search/hybrid"
        assert fields["query"] == "tenant isolation"
        assert fields["total_results"] == 0
        assert fields["actor"] == "anonymous"
        assert kw == {"source": "agent-direct"}

    def test_route_survives_disabled_feed(self, api_client):
        """With no feed configured the instrumented route still works."""
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=[])):
            resp = api_client.post("/search/hybrid", json={"query": "q", "limit": 3})
        assert resp.status_code == 200
