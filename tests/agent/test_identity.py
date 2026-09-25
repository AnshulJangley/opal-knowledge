"""
Tests for local operator identity (agent/identity.py, roadmap item 2).

Covers the air-gapped identity path that replaces "anonymous" attribution when
no IdP is configured: off unless ``OPAL_OPERATOR_ID`` is set; when set, a
Principal built from local config is stamped on ``request.state`` so the audit
records a real actor; an OIDC principal is never displaced; ``auth_mode_of``
reports provenance for the ledger. The middleware tests run against a stub app
(no database), asserting the real ordering — identity outside audit — so the
audit sees the principal the identity middleware just set.

Plain-sync (``pytestmark = []``) matching the other agent tests.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import agent.api as api
from agent import audit_db, identity
from agent.api import AuditDbMiddleware, IdentityMiddleware

pytestmark = []


@pytest.fixture
def api_client():
    return TestClient(api.app)


def _request(principal=None, with_state=True):
    """A stand-in Request exposing only what identity.py touches."""
    if not with_state:
        return SimpleNamespace()
    return SimpleNamespace(state=SimpleNamespace(**({"principal": principal} if principal else {})))


def _stub_app():
    """The production middleware pair around one protected route."""
    app = FastAPI()

    @app.get("/documents")
    def _documents():
        return {"ok": True}

    @app.get("/health")
    def _health():
        return {"ok": True}

    # Same registration order as agent/api.py: identity ends up outermost, so
    # it resolves the principal before the audit middleware reads it.
    app.add_middleware(AuditDbMiddleware)
    app.add_middleware(IdentityMiddleware)
    return app


@pytest.fixture
def stub_client():
    return TestClient(_stub_app())


class TestEnabled:
    def test_off_by_default(self, monkeypatch):
        monkeypatch.delenv("OPAL_OPERATOR_ID", raising=False)
        assert identity.enabled() is False

    def test_on_with_operator_id(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        assert identity.enabled() is True

    def test_whitespace_only_id_is_off(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "   ")
        assert identity.enabled() is False

    def test_local_principal_none_when_off(self, monkeypatch):
        monkeypatch.delenv("OPAL_OPERATOR_ID", raising=False)
        assert identity.local_principal() is None


class TestLocalPrincipal:
    def test_subject_and_username(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        principal = identity.local_principal()
        assert principal.subject == "local:anshul"
        assert principal.username == "anshul"

    def test_tenant_defaults_to_none(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.delenv("OPAL_OPERATOR_TENANT", raising=False)
        assert identity.local_principal().tenant_id is None

    def test_tenant_is_honoured(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setenv("OPAL_OPERATOR_TENANT", "engineering")
        assert identity.local_principal().tenant_id == "engineering"

    def test_blank_tenant_is_none(self, monkeypatch):
        """A blank tenant must not read as a real one — scoping fails closed."""
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setenv("OPAL_OPERATOR_TENANT", "  ")
        assert identity.local_principal().tenant_id is None

    def test_roles_are_split_and_stripped(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setenv("OPAL_OPERATOR_ROLES", " agent_user , engineering ,, ")
        assert identity.local_principal().roles == frozenset({"agent_user", "engineering"})

    def test_no_roles_is_empty(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.delenv("OPAL_OPERATOR_ROLES", raising=False)
        assert identity.local_principal().roles == frozenset()


class TestApply:
    def test_sets_the_principal(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        request = _request()
        applied = identity.apply(request)
        assert applied is not None
        assert request.state.principal is applied
        assert request.state.principal.username == "anshul"

    def test_noop_when_disabled(self, monkeypatch):
        monkeypatch.delenv("OPAL_OPERATOR_ID", raising=False)
        request = _request()
        assert identity.apply(request) is None
        assert not hasattr(request.state, "principal")

    def test_refuses_to_overwrite_an_oidc_principal(self, monkeypatch):
        """Local identity must never displace an authenticated caller."""
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        oidc = SimpleNamespace(username="alice", subject="8f14e45f-ceea-467a")
        request = _request(principal=oidc)
        assert identity.apply(request) is None
        assert request.state.principal is oidc

    def test_refreshes_a_local_principal(self, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        request = _request(principal=SimpleNamespace(username="anshul", subject="local:anshul"))
        applied = identity.apply(request)
        assert applied is not None
        assert request.state.principal.username == "anshul"


class TestAuthModeOf:
    def test_anonymous_without_a_principal(self):
        assert identity.auth_mode_of(_request()) == "anonymous"

    def test_anonymous_without_state(self):
        assert identity.auth_mode_of(_request(with_state=False)) == "anonymous"

    def test_local_for_a_local_subject(self):
        principal = SimpleNamespace(username="anshul", subject="local:anshul")
        assert identity.auth_mode_of(_request(principal=principal)) == "local"

    def test_oidc_for_a_keycloak_subject(self):
        principal = SimpleNamespace(username="alice", subject="8f14e45f-ceea-467a")
        assert identity.auth_mode_of(_request(principal=principal)) == "oidc"


class TestMiddleware:
    """Identity resolves before audit, so the audit names a real actor."""

    def _record(self, monkeypatch):
        """Enable the DB audit and capture the insert without touching a DB."""
        monkeypatch.setattr(audit_db, "OPAL_DB_AUDIT_ENABLED", "1")
        insert = AsyncMock(return_value=True)
        monkeypatch.setattr(audit_db, "_insert", insert)
        monkeypatch.setattr(audit_db.audit_feed, "fire", lambda *a, **k: None)
        return insert

    def test_audited_route_records_the_operator_as_actor(self, stub_client, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setattr(api, "oidc_enabled", lambda: False)
        insert = self._record(monkeypatch)

        assert stub_client.get("/documents").status_code == 200

        assert insert.await_args.args[0] == "anshul"

    def test_audit_row_records_the_identity_source(self, stub_client, monkeypatch):
        """Provenance rides on the payload so local rows can't be mistaken."""
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setattr(api, "oidc_enabled", lambda: False)
        insert = self._record(monkeypatch)

        stub_client.get("/documents")

        assert insert.await_args.args[3]["auth"] == "local"

    def test_actor_is_anonymous_without_operator_config(self, stub_client, monkeypatch):
        monkeypatch.delenv("OPAL_OPERATOR_ID", raising=False)
        monkeypatch.setattr(api, "oidc_enabled", lambda: False)
        insert = self._record(monkeypatch)

        stub_client.get("/documents")

        assert insert.await_args.args[0] == "anonymous"
        assert insert.await_args.args[3]["auth"] == "anonymous"

    def test_public_routes_are_not_audited(self, stub_client, monkeypatch):
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setattr(api, "oidc_enabled", lambda: False)
        insert = self._record(monkeypatch)

        assert stub_client.get("/health").status_code == 200

        insert.assert_not_awaited()

    def test_oidc_on_refuses_an_unauthenticated_request(self, stub_client, monkeypatch):
        """With an IdP configured, local identity is never a fallback."""
        monkeypatch.setenv("OPAL_OPERATOR_ID", "anshul")
        monkeypatch.setattr(api, "oidc_enabled", lambda: True)
        monkeypatch.setattr(
            api,
            "authenticate_request",
            AsyncMock(side_effect=api.HTTPException(status_code=401, detail="Bearer token required")),
        )

        response = stub_client.get("/documents")

        assert response.status_code == 401
        assert response.json()["detail"] == "Bearer token required"
