"""Endpoint tests for the failure modes that previously slipped through.

Each test corresponds to a bug that produced a wrong answer rather than a
loud one: a hardcoded Neo4j address, a health endpoint that asserted the
LLM was fine, an exception handler that itself raised, and a path-traversal
check that ran after the filesystem probe.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api


@pytest.fixture
def api_client():
    # No `with`: entering the context manager runs lifespan, which tries to
    # reach the real database. These tests exercise handlers, not startup.
    return TestClient(api.app)


class TestAddressParsing:
    def test_bolt_uri_split(self):
        assert api._split_host_port("bolt://neo4j.institute.edu:7687", 7687) == (
            "neo4j.institute.edu",
            7687,
        )

    def test_missing_port_uses_default(self):
        assert api._split_host_port("bolt://neo4j-host", 7687) == ("neo4j-host", 7687)

    def test_http_url_with_path(self):
        assert api._split_host_port("http://10.0.0.5:11434/v1", 11434) == (
            "10.0.0.5",
            11434,
        )

    def test_bracketed_ipv6(self):
        assert api._split_host_port("bolt://[::1]:7687", 7687) == ("::1", 7687)

    def test_bracketed_ipv6_without_port(self):
        assert api._split_host_port("bolt://[fe80::1]", 7687) == ("fe80::1", 7687)

    def test_neo4j_address_follows_env(self, monkeypatch):
        # The bug this guards: /graph probed 127.0.0.1:7687 regardless of
        # NEO4J_URI, so a remote Neo4j always reported "not available".
        monkeypatch.setenv("NEO4J_URI", "bolt://neo4j.institute.edu:7999")
        assert api._neo4j_address() == ("neo4j.institute.edu", 7999)

    def test_llm_address_follows_env(self, monkeypatch):
        monkeypatch.setenv("LLM_BASE_URL", "http://10.0.0.9:11434/v1")
        assert api._llm_address() == ("10.0.0.9", 11434)


class TestHealth:
    def test_reports_each_probe_independently(self, api_client):
        with patch.object(api, "test_connection", AsyncMock(return_value=True)), patch.object(
            api, "_probe_tcp", AsyncMock(side_effect=[True, False])
        ):
            body = api_client.get("/health").json()

        assert body["database"] is True
        assert body["graph_database"] is True
        # llm_connection used to be hardcoded True; it must follow the probe.
        assert body["llm_connection"] is False
        assert body["status"] == "degraded"

    def test_healthy_only_when_everything_answers(self, api_client):
        with patch.object(api, "test_connection", AsyncMock(return_value=True)), patch.object(
            api, "_probe_tcp", AsyncMock(return_value=True)
        ):
            body = api_client.get("/health").json()
        assert body["status"] == "healthy"

    def test_unhealthy_when_nothing_answers(self, api_client):
        with patch.object(api, "test_connection", AsyncMock(return_value=False)), patch.object(
            api, "_probe_tcp", AsyncMock(return_value=False)
        ):
            body = api_client.get("/health").json()
        assert body["status"] == "unhealthy"
        assert body["database"] is False

    def test_probe_exception_counts_as_down(self, api_client):
        # gather(return_exceptions=True) hands back the exception object; it
        # must read as False rather than as a truthy value.
        with patch.object(
            api, "test_connection", AsyncMock(side_effect=RuntimeError("pool gone"))
        ), patch.object(api, "_probe_tcp", AsyncMock(return_value=False)):
            body = api_client.get("/health").json()
        assert body["database"] is False
        assert body["status"] == "unhealthy"

    def test_graph_probe_not_pinned_to_startup_flag(self, api_client):
        # Graph init is deferred, so app.state.graph_ok stays None ("not yet
        # probed") until /health runs; /health must not inherit that.
        api.app.state.graph_ok = None
        with patch.object(api, "test_connection", AsyncMock(return_value=True)), patch.object(
            api, "_probe_tcp", AsyncMock(return_value=True)
        ):
            body = api_client.get("/health").json()
        assert body["graph_database"] is True


class TestStartupReporting:
    def test_boot_log_does_not_claim_graph_is_down(self, caplog):
        # Neo4j is never probed at startup — graph init is deferred — so the
        # boot log must say that rather than printing `graph=False`, which
        # reads as "probed and down". /health probes it for real later.
        async def boot():
            async with api.lifespan(api.app):
                return api.app.state.graph_ok

        with patch.object(api, "initialize_database", AsyncMock()), patch.object(
            api, "test_connection", AsyncMock(return_value=True)
        ), patch.object(api, "close_database", AsyncMock()), patch.object(
            api, "close_graph", AsyncMock()
        ), caplog.at_level("INFO", logger="agent.api"):
            graph_ok = asyncio.run(boot())

        assert graph_ok is None, "startup must not report the graph as down"
        assert "graph=deferred" in caplog.text
        assert "graph=False" not in caplog.text


class TestLoginAudit:
    """B6: identity-tied login events.

    OIDC-only by construction — with no IdP configured there is no
    authentication step to record — so these drive the OIDC branch with a fake
    validator rather than a real token (the same honest limit as B2/B3).

    Assertions filter on ``action``: AuditDbMiddleware calls ``audit_db.record``
    for protected paths too, so counting every call would fold its row in.
    """

    @staticmethod
    def _auth_as(subject="user-1", username="alice", tenant_id="tenant-a",
                 roles=("agent_user",)):
        principal = SimpleNamespace(
            subject=subject,
            username=username,
            email=None,
            tenant_id=tenant_id,
            roles=frozenset(roles),
        )

        async def fake_authenticate(request):
            request.state.principal = principal
            return principal

        return fake_authenticate

    @staticmethod
    def _login_calls(recorded):
        return [c for c in recorded.await_args_list if c.args and c.args[0] == "login"]

    def test_a_validated_token_records_one_login(self, monkeypatch, api_client):
        api._LOGIN_AUDITED.clear()
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(api, "authenticate_request", self._auth_as())
        recorded = AsyncMock(return_value=True)
        monkeypatch.setattr(api.audit_db, "record", recorded)

        api_client.get("/documents")

        logins = self._login_calls(recorded)
        assert len(logins) == 1
        assert logins[0].args[1] == "session/user-1", "resource names the subject"
        payload = logins[0].kwargs["payload"]
        assert payload["roles"] == ["agent_user"]
        assert payload["tenant"] == "tenant-a"
        assert payload["subject"] == "user-1"

    def test_repeat_requests_from_one_session_record_once(self, monkeypatch, api_client):
        # Per subject, not per request, or the ledger grows with request rate.
        api._LOGIN_AUDITED.clear()
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(api, "authenticate_request", self._auth_as())
        recorded = AsyncMock(return_value=True)
        monkeypatch.setattr(api.audit_db, "record", recorded)

        for _ in range(3):
            api_client.get("/documents")

        assert len(self._login_calls(recorded)) == 1

    def test_a_second_subject_records_its_own_login(self, monkeypatch, api_client):
        api._LOGIN_AUDITED.clear()
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        recorded = AsyncMock(return_value=True)
        monkeypatch.setattr(api.audit_db, "record", recorded)

        monkeypatch.setattr(api, "authenticate_request", self._auth_as(subject="u1"))
        api_client.get("/documents")
        monkeypatch.setattr(api, "authenticate_request", self._auth_as(subject="u2"))
        api_client.get("/documents")

        resources = {c.args[1] for c in self._login_calls(recorded)}
        assert resources == {"session/u1", "session/u2"}

    def test_no_login_without_oidc(self, monkeypatch, api_client):
        # Local identity has no authentication step, so nothing is recorded.
        api._LOGIN_AUDITED.clear()
        monkeypatch.setattr(api, "oidc_enabled", lambda: False)
        recorded = AsyncMock(return_value=True)
        monkeypatch.setattr(api.audit_db, "record", recorded)

        api_client.get("/documents")

        assert self._login_calls(recorded) == []

    def test_a_public_route_records_no_login(self, monkeypatch, api_client):
        api._LOGIN_AUDITED.clear()
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(api, "authenticate_request", self._auth_as())
        recorded = AsyncMock(return_value=True)
        monkeypatch.setattr(api.audit_db, "record", recorded)

        api_client.get("/health")

        assert self._login_calls(recorded) == []


class TestCorsPreflightUnderOidc:
    """B13: a preflight carries no credentials, so it must not be refused.

    With OIDC on, IdentityMiddleware answered the preflight with 401 — and
    because it sat outside CORSMiddleware, that 401 went out with no CORS
    headers either, so the browser reported an opaque CORS failure and the
    real request never ran.
    """

    @staticmethod
    def _oidc_on(monkeypatch):
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(
            api,
            "authenticate_request",
            AsyncMock(
                side_effect=api.HTTPException(
                    status_code=401, detail="Bearer token required"
                )
            ),
        )

    def test_preflight_is_answered_not_refused(self, monkeypatch):
        self._oidc_on(monkeypatch)
        client = TestClient(api.app)
        response = client.options(
            "/search/vector",
            headers={
                "Origin": "http://localhost:3001",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code == 200
        assert (
            response.headers["access-control-allow-origin"]
            == "http://localhost:3001"
        )

    def test_a_real_request_without_a_token_is_still_401(self, monkeypatch):
        # Only the preflight is exempt; the guard itself is not weakened.
        self._oidc_on(monkeypatch)
        client = TestClient(api.app)
        response = client.post(
            "/search/vector",
            json={"query": "x"},
            headers={"Origin": "http://localhost:8000"},
        )
        assert response.status_code == 401
        # The 401 must carry CORS headers too, or the browser hides the status.
        assert (
            response.headers["access-control-allow-origin"] == "http://localhost:8000"
        )


class TestChatFailureIsNotAnAnswer:
    """A failed turn must not be reported as, or stored as, the reply."""

    def test_agent_failure_is_a_500_not_a_200(self):
        # It used to answer HTTP 200 and hand the error string back as the
        # assistant's reply.
        client = TestClient(api.app, raise_server_exceptions=False)
        with patch.object(
            api, "get_or_create_session", AsyncMock(return_value="s1")
        ), patch.object(
            api.rag_agent, "run", AsyncMock(side_effect=RuntimeError("ollama refused"))
        ):
            response = client.post("/chat", json={"message": "hi"})

        assert response.status_code == 500
        assert "ollama refused" not in response.text
        assert "I encountered an error" not in response.text

    @pytest.mark.asyncio
    async def test_failed_turn_is_not_persisted(self):
        # Persisting the error as the assistant turn put it in front of the
        # model as context on every later turn in that session.
        with patch.object(
            api, "get_conversation_context", AsyncMock(return_value=[])
        ), patch.object(
            api.rag_agent, "run", AsyncMock(side_effect=RuntimeError("boom"))
        ), patch.object(api, "save_conversation_turn", AsyncMock()) as saved:
            with pytest.raises(RuntimeError):
                await api.execute_agent(message="hi", session_id="s1")

        saved.assert_not_called()


class TestGraphEndpoint:
    def test_rejects_out_of_range_limit(self, api_client):
        assert api_client.get("/graph?limit=0").status_code == 400
        assert api_client.get("/graph?limit=1001").status_code == 400

    def test_unreachable_neo4j_names_the_address(self, api_client, monkeypatch):
        monkeypatch.setenv("NEO4J_URI", "bolt://neo4j.institute.edu:7687")
        with patch.object(api, "_probe_tcp", AsyncMock(return_value=False)):
            response = api_client.get("/graph")
        assert response.status_code == 503
        # The message must say where it looked, or a misconfigured NEO4J_URI
        # is indistinguishable from a stopped database.
        assert "neo4j.institute.edu:7687" in response.json()["detail"]

    def test_returns_snapshot_when_reachable(self, api_client):
        snapshot = {
            "nodes": [],
            "edges": [],
            "query": None,
            "total_nodes": 0,
            "total_edges": 0,
        }
        with patch.object(api, "_probe_tcp", AsyncMock(return_value=True)), patch.object(
            api.graph_client, "get_graph_snapshot", AsyncMock(return_value=snapshot)
        ):
            response = api_client.get("/graph")
        assert response.status_code == 200
        assert response.json()["total_nodes"] == 0


class TestFolderIngest:
    def test_traversal_is_refused_before_touching_the_filesystem(self, api_client):
        # Containment must be checked first: probing .is_dir() on an
        # escaping path reveals whether an out-of-tree directory exists.
        response = api_client.post(
            "/documents/ingest/folder", json={"folder": "../../Windows"}
        )
        assert response.status_code == 400
        assert "inside the repository" in response.json()["detail"]

    def test_absolute_path_outside_repo_is_refused(self, api_client):
        response = api_client.post(
            "/documents/ingest/folder", json={"folder": "C:/Windows"}
        )
        assert response.status_code == 400

    def test_missing_in_repo_folder_is_404(self, api_client):
        response = api_client.post(
            "/documents/ingest/folder", json={"folder": "no_such_folder_here"}
        )
        assert response.status_code == 404


class TestUploadValidation:
    def test_unsupported_extension_is_refused(self, api_client):
        response = api_client.post(
            "/documents/ingest",
            files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
        )
        assert response.status_code == 400
        assert "Unsupported file type" in response.json()["detail"]

    def test_pdf_upload_passes_gate_and_reaches_pipeline(
        self, api_client, tmp_path, monkeypatch
    ):
        # A scanned PDF is a supported type, so the extension gate must let it
        # through to the (faked) ingestion pipeline. The upload dir is diverted
        # to tmp_path so the test never writes into the real repo documents/.
        monkeypatch.setattr(api, "UPLOAD_DIR", tmp_path)
        pipeline = Mock()
        pipeline.ingest_file = AsyncMock(
            return_value=SimpleNamespace(
                errors=[],
                document_id="doc-pdf-1",
                title="scan",
                chunks_created=2,
                entities_extracted=1,
                relationships_created=0,
                processing_time_ms=42,
            )
        )
        monkeypatch.setattr(
            api, "_get_ingestion_pipeline", AsyncMock(return_value=pipeline)
        )

        response = api_client.post(
            "/documents/ingest",
            files={"file": ("scan.pdf", b"%PDF-1.4 minimal", "application/pdf")},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["document_id"] == "doc-pdf-1"
        assert body["chunks_created"] == 2
        pipeline.ingest_file.assert_awaited_once_with(str(tmp_path / "scan.pdf"))


class TestGlobalExceptionHandler:
    def test_returns_a_json_response_not_a_model(self):
        # Returning the bare pydantic model made Starlette raise while
        # handling the original error, so the client saw a dropped
        # connection instead of a 500.
        @api.app.get("/__boom__", include_in_schema=False)
        async def boom():
            raise RuntimeError("kaboom")

        try:
            client = TestClient(api.app, raise_server_exceptions=False)
            response = client.get("/__boom__")
            assert response.status_code == 500
            body = response.json()
            # Neither the exception text nor its class name may reach the
            # client: both name internals (a driver module, a schema error).
            assert body["error_type"] != "RuntimeError"
            assert "kaboom" not in body["error"]
            assert "RuntimeError" not in json.dumps(body)
            assert body["request_id"]
        finally:
            api.app.router.routes = [
                route
                for route in api.app.router.routes
                if getattr(route, "path", None) != "/__boom__"
            ]
