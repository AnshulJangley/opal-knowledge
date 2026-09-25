"""
Tests for app-side tenant scoping (agent/tenant_scope.py, roadmap item 9 / D3).

Verifies the fail-closed contract: disabled is a pass-through; enabled with no
tenant context returns zero results; enabled with the documents.tenant_id
column missing (001 not applied) returns zero results; enabled with tenant +
column filters to owned documents. Route-level: GET /documents/{id} reads as
404 when the caller's tenant is unknown, search results are restricted.
Plain-sync (``pytestmark = []``) matching the other agent tests.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api
from agent import tenant_scope

pytestmark = []


@pytest.fixture
def api_client():
    return TestClient(api.app)


def _enable(monkeypatch, value="1"):
    monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", value)


def _request(tenant_id=None, username="alice"):
    principal = SimpleNamespace(username=username, subject="sub-1", tenant_id=tenant_id)
    return SimpleNamespace(state=SimpleNamespace(principal=principal))


class TestEnabled:
    def test_off_by_default(self, monkeypatch):
        monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", "")
        assert tenant_scope.enabled() is False

    def test_on_with_1(self, monkeypatch):
        _enable(monkeypatch)
        assert tenant_scope.enabled() is True


class TestFilterResults:
    def test_disabled_returns_all(self, monkeypatch):
        monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", "")
        results = [{"document_id": "d1"}, {"document_id": "d2"}]
        request = _request(tenant_id="tenant-1")
        assert asyncio.run(tenant_scope.filter_results(request, results)) == results

    def test_enabled_no_tenant_fails_closed_empty(self, monkeypatch):
        _enable(monkeypatch)
        results = [{"document_id": "d1"}]
        request = _request(tenant_id=None)
        assert asyncio.run(tenant_scope.filter_results(request, results)) == []

    def test_enabled_column_missing_fails_closed(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=False))
        results = [{"document_id": "d1"}]
        request = _request(tenant_id="tenant-1")
        assert asyncio.run(tenant_scope.filter_results(request, results)) == []

    def test_enabled_filters_to_owned_documents(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=True))
        results = [{"document_id": "d1"}, {"document_id": "d2"}]
        with patch("agent.db_utils.db_pool") as mock_pool:
            mock_conn = AsyncMock()
            mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
            mock_conn.fetch.return_value = [{"id": "d1"}]
            request = _request(tenant_id="tenant-1")
            filtered = asyncio.run(tenant_scope.filter_results(request, results))
        assert filtered == [{"document_id": "d1"}]

    def test_enabled_empty_results_skips_query(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=True))
        with patch("agent.db_utils.db_pool") as mock_pool:
            mock_conn = AsyncMock()
            mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
            request = _request(tenant_id="tenant-1")
            filtered = asyncio.run(tenant_scope.filter_results(request, []))
        assert filtered == []
        mock_conn.fetch.assert_not_awaited()

    def test_enabled_ownership_query_failure_fails_closed(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=True))
        results = [{"document_id": "d1"}]
        with patch("agent.db_utils.db_pool") as mock_pool:
            mock_conn = AsyncMock()
            mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
            mock_conn.fetch.side_effect = RuntimeError("db down")
            request = _request(tenant_id="tenant-1")
            filtered = asyncio.run(tenant_scope.filter_results(request, results))
        assert filtered == []


class TestAllowDocument:
    def test_disabled_allows(self, monkeypatch):
        monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", "")
        request = _request(tenant_id=None)
        assert asyncio.run(tenant_scope.allow_document(request, {"id": "d1"})) is True

    def test_enabled_no_tenant_denied(self, monkeypatch):
        _enable(monkeypatch)
        request = _request(tenant_id=None)
        assert asyncio.run(tenant_scope.allow_document(request, {"id": "d1"})) is False

    def test_enabled_column_missing_denied(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=False))
        request = _request(tenant_id="tenant-1")
        assert asyncio.run(tenant_scope.allow_document(request, {"id": "d1"})) is False

    def test_enabled_owner_allowed(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=True))
        with patch("agent.db_utils.db_pool") as mock_pool:
            mock_conn = AsyncMock()
            mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
            mock_conn.fetchval.return_value = 1
            request = _request(tenant_id="tenant-1")
            assert asyncio.run(tenant_scope.allow_document(request, {"id": "d1"})) is True

    def test_enabled_non_owner_denied(self, monkeypatch):
        _enable(monkeypatch)
        monkeypatch.setattr(tenant_scope, "_tenant_column_exists", AsyncMock(return_value=True))
        with patch("agent.db_utils.db_pool") as mock_pool:
            mock_conn = AsyncMock()
            mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
            mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
            mock_conn.fetchval.return_value = None
            request = _request(tenant_id="tenant-1")
            assert asyncio.run(tenant_scope.allow_document(request, {"id": "d1"})) is False


class TestGraphGate:
    def test_disabled_allows(self, monkeypatch):
        monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", "")
        assert tenant_scope.graph_allowed(_request(tenant_id=None)) is True

    def test_enabled_requires_tenant(self, monkeypatch):
        _enable(monkeypatch)
        assert tenant_scope.graph_allowed(_request(tenant_id=None)) is False
        assert tenant_scope.graph_allowed(_request(tenant_id="tenant-1")) is True


class TestInstrumentedRoutes:
    def test_document_read_fails_closed_without_tenant(self, monkeypatch):
        _enable(monkeypatch)
        with patch.object(api, "get_document", AsyncMock(return_value={"id": "doc-1", "title": "T"})):
            client = TestClient(api.app)
            resp = client.get("/documents/doc-1")
        assert resp.status_code == 404

    def test_document_read_allowed_when_disabled(self, monkeypatch):
        monkeypatch.setattr(tenant_scope, "OPAL_TENANT_SCOPING_ENABLED", "")
        with patch.object(api, "get_document", AsyncMock(return_value={"id": "doc-1", "title": "T"})):
            client = TestClient(api.app)
            resp = client.get("/documents/doc-1")
        assert resp.status_code == 200

    def test_search_hybrid_fails_closed_without_tenant(self, monkeypatch):
        """Route-level: scoping on + no tenant context -> zero results.

        TestClient requests carry no principal (OIDC off), which is exactly
        the fail-closed branch; the positive filtering path is covered by
        TestFilterResults.
        """
        _enable(monkeypatch)
        results = [
            {"document_id": "d1", "content": "a"},
            {"document_id": "d2", "content": "b"},
        ]
        with patch.object(api, "hybrid_search_tool", AsyncMock(return_value=results)):
            client = TestClient(api.app)
            resp = client.post("/search/hybrid", json={"query": "q", "limit": 10})
        assert resp.status_code == 200
        assert resp.json()["total_results"] == 0
