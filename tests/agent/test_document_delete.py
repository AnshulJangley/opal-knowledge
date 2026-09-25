"""
Tests for DELETE /documents/{document_id} — tombstone-based delete
(roadmap item 18).

Covers the route semantics (204 / 404, idempotent-absent), the audit event,
and the best-effort Neo4j purge (a down graph must never fail the tombstone).
Plain-sync (``pytestmark = []``); async helpers are driven with ``asyncio.run``.
The DB-level read filtering (match_chunks / hybrid_search / get_document_chunks
hiding tombstoned documents) is verified separately against a disposable DB —
not here, where the pool is mocked.
"""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api

pytestmark = []


@pytest.fixture
def api_client():
    # No `with`: entering the context manager runs lifespan, which tries to
    # reach the real database. These tests exercise handlers, not startup.
    return TestClient(api.app)


def _audit_recorder():
    calls = []
    return calls, lambda kind, fields, **kw: calls.append((kind, fields, kw))


class TestDeleteRoute:
    def test_delete_returns_204_and_purges_graph(self, api_client, monkeypatch):
        calls, spy = _audit_recorder()
        monkeypatch.setattr(api.audit_feed, "fire", spy)
        with patch.object(
            api, "soft_delete_document", AsyncMock(return_value={"id": "d-1", "source": "report.md", "title": "Report"})
        ), patch.object(api, "_purge_graph_document", AsyncMock()) as purge:
            resp = api_client.delete("/documents/d-1")

        assert resp.status_code == 204
        assert resp.content == b""
        purge.assert_awaited_once_with("report.md")
        assert len(calls) == 1
        kind, fields, kw = calls[0]
        assert kind == "document_delete"
        assert fields["document_id"] == "d-1"
        assert fields["title"] == "Report"
        assert kw == {"source": "agent-direct"}

    def test_delete_title_fallback_key(self, api_client, monkeypatch):
        """When source is empty, the graph key falls back to the title."""
        calls, spy = _audit_recorder()
        monkeypatch.setattr(api.audit_feed, "fire", spy)
        with patch.object(
            api, "soft_delete_document", AsyncMock(return_value={"id": "d-1", "source": "", "title": "Untitled Report"})
        ), patch.object(api, "_purge_graph_document", AsyncMock()) as purge:
            resp = api_client.delete("/documents/d-1")
        assert resp.status_code == 204
        purge.assert_awaited_once_with("Untitled Report")

    def test_delete_missing_is_404(self, api_client, monkeypatch):
        with patch.object(api, "soft_delete_document", AsyncMock(return_value=None)), patch.object(
            api, "_purge_graph_document", AsyncMock()
        ) as purge:
            resp = api_client.delete("/documents/nope")
        assert resp.status_code == 404
        purge.assert_not_called()

    def test_delete_is_bearer_guarded_when_oidc_on(self, api_client, monkeypatch):
        """With OIDC enabled the protected /documents prefix requires a token."""
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(
            api,
            "authenticate_request",
            AsyncMock(side_effect=api.HTTPException(status_code=401, detail="Bearer token required")),
        )
        with patch.object(api, "soft_delete_document", AsyncMock(return_value={"id": "d-1", "source": "a.md", "title": "A"})):
            resp = api_client.delete("/documents/d-1")
        assert resp.status_code == 401


class TestPurgeGraphDocument:
    def test_no_graph_client_is_noop(self, monkeypatch):
        monkeypatch.setattr(api, "graph_client", SimpleNamespace(graphiti=None))
        asyncio.run(api._purge_graph_document("report.md"))  # must not raise

    def test_no_driver_is_noop(self, monkeypatch):
        monkeypatch.setattr(api, "graph_client", SimpleNamespace(graphiti=SimpleNamespace(driver=None)))
        asyncio.run(api._purge_graph_document("report.md"))

    def test_purges_the_same_uuid_graph_utils_derives(self, monkeypatch):
        driver = SimpleNamespace(execute_query=AsyncMock())
        monkeypatch.setattr(api, "graph_client", SimpleNamespace(graphiti=SimpleNamespace(driver=driver)))
        asyncio.run(api._purge_graph_document("report.md"))
        args = driver.execute_query.await_args
        query, kwargs = args.args[0], args.kwargs
        assert "MATCH (d:Document" in query
        assert "DELETE r, d" in query
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL, "agni:document:report.md"))
        assert kwargs["params"]["doc_uuid"] == expected

    def test_driver_failure_never_raises(self, monkeypatch):
        driver = SimpleNamespace(execute_query=AsyncMock(side_effect=RuntimeError("neo4j down")))
        monkeypatch.setattr(api, "graph_client", SimpleNamespace(graphiti=SimpleNamespace(driver=driver)))
        asyncio.run(api._purge_graph_document("report.md"))  # must not raise
