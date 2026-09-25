"""
Unit tests for agent.auth (Keycloak OIDC) with a locally-generated JWKS.

Roadmap item 12 precursor: prove the validator's behaviour *before* a real
Keycloak realm exists. Every token is forged against a key we generate here,
and the network-facing ``PyJWKClient`` is replaced by a fake that serves only
those keys, so nothing in this file touches the wire (air-gap safe). The real
Keycloak integration test in a disposable ``kc.sh start-dev`` realm stays a
follow-up once an offline image is available.

``authenticate_request`` is exercised via ``asyncio.run`` from plain sync
tests so this module has no pytest-asyncio dependency.
"""

import asyncio
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from starlette.requests import Request

from agent import auth

ISSUER = "http://keycloak.test/realms/opal"
AUDIENCE = "agentic-rag"
KID = "test-key-1"


class _FakeJwksClient:
    """No-network stand-in for :class:`jwt.PyJWKClient`.

    Resolves a token's ``kid`` header against a fixed dict of keys; any
    exception here is treated by ``validate_token`` as a 401, exactly as a real
    JWKS fetch/parse failure would be.
    """

    def __init__(self, keys: dict[str, object]):
        self._keys = dict(keys)

    def get_signing_key_from_jwt(self, token: str) -> SimpleNamespace:
        kid = jwt.get_unverified_header(token).get("kid")
        try:
            public_key = self._keys[kid]
        except KeyError:
            raise KeyError(f"no signing key for kid {kid!r}") from None
        return SimpleNamespace(key=public_key)


def _make_token(
    private_key,
    *,
    kid: str = KID,
    sub: str = "u-1",
    username: str = "alice",
    email: str | None = "alice@corp.test",
    tenant_id: str | None = None,
    department: str | None = None,
    realm_roles: tuple[str, ...] = (),
    resource_roles: tuple[str, ...] = (),
    iss: str | None = None,
    aud: str | None = None,
    exp_delta: int = 3600,
    drop: tuple[str, ...] = (),
    **extra,
) -> str:
    """Forge an RS256 access token the fake JWKS client will accept."""
    now = int(time.time())
    claims: dict = {
        "iss": iss or ISSUER,
        "aud": aud or AUDIENCE,
        "sub": sub,
        "iat": now,
        "exp": now + exp_delta,
    }
    if username is not None:
        claims["preferred_username"] = username
    if email is not None:
        claims["email"] = email
    if tenant_id is not None:
        claims["tenant_id"] = tenant_id
    elif department is not None:
        claims["department"] = department
    if realm_roles:
        claims["realm_access"] = {"roles": list(realm_roles)}
    if resource_roles:
        claims["resource_access"] = {AUDIENCE: {"roles": list(resource_roles)}}
    claims.update(extra)
    for key in drop:
        claims.pop(key, None)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture(autouse=True)
def _oidc_env(monkeypatch):
    """Deterministic OIDC config for every test; restored on teardown."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("OIDC_JWKS_URL", raising=False)
    monkeypatch.delenv("OIDC_REQUIRED_ROLES", raising=False)


@pytest.fixture
def jwks(monkeypatch):
    """Install a fake JWKS client keyed by ``KID``; yield the private key."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    monkeypatch.setattr(auth, "_jwks_client", lambda url: _FakeJwksClient({KID: public_key}))
    return private_key


def _request(authorization: str | None = None) -> Request:
    """Build a minimal ASGI request with an optional Authorization header."""
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("latin-1")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/search/hybrid",
        "raw_path": b"/search/hybrid",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 51234),
        "server": ("keycloak.test", 80),
    }
    return Request(scope)


# --- validate_token: happy paths -------------------------------------------------


def test_validate_token_maps_claims(jwks):
    principal = auth.validate_token(
        _make_token(
            jwks,
            sub="u-42",
            username="bob",
            email="bob@corp.test",
            tenant_id="eng-7",
        )
    )

    assert principal.subject == "u-42"
    assert principal.username == "bob"
    assert principal.email == "bob@corp.test"
    assert principal.tenant_id == "eng-7"
    assert principal.roles == frozenset()


def test_validate_token_unions_realm_and_resource_roles(jwks):
    principal = auth.validate_token(
        _make_token(
            jwks,
            realm_roles=("agent_user", "engineering"),
            resource_roles=("finance",),
        )
    )

    assert principal.roles == frozenset({"agent_user", "engineering", "finance"})


def test_validate_token_tenant_falls_back_to_department(jwks):
    principal = auth.validate_token(
        _make_token(jwks, department="legal")
    )

    assert principal.tenant_id == "legal"


def test_validate_token_tenant_none_without_tenant_claims(jwks):
    principal = auth.validate_token(_make_token(jwks))

    assert principal.tenant_id is None


# --- validate_token: required roles -----------------------------------------------


def test_validate_token_required_role_from_realm_roles(jwks, monkeypatch):
    monkeypatch.setenv("OIDC_REQUIRED_ROLES", "engineering")

    principal = auth.validate_token(
        _make_token(jwks, realm_roles=("engineering",))
    )

    assert "engineering" in principal.roles


def test_validate_token_required_role_from_resource_roles(jwks, monkeypatch):
    monkeypatch.setenv("OIDC_REQUIRED_ROLES", "finance")

    principal = auth.validate_token(
        _make_token(jwks, resource_roles=("finance",))
    )

    assert "finance" in principal.roles


def test_validate_token_403_when_roles_missing(jwks, monkeypatch):
    monkeypatch.setenv("OIDC_REQUIRED_ROLES", "finance")

    with pytest.raises(HTTPException) as err:
        auth.validate_token(_make_token(jwks, realm_roles=("agent_user",)))

    assert err.value.status_code == 403


def test_validate_token_403_when_token_has_no_roles_at_all(jwks, monkeypatch):
    monkeypatch.setenv("OIDC_REQUIRED_ROLES", "agent_user")

    with pytest.raises(HTTPException) as err:
        auth.validate_token(_make_token(jwks))

    assert err.value.status_code == 403


# --- validate_token: 401 matrix ---------------------------------------------------


def test_validate_token_rejects_unknown_kid(jwks):
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _make_token(foreign, kid="some-other-key")

    with pytest.raises(HTTPException) as err:
        auth.validate_token(token)

    assert err.value.status_code == 401


def test_validate_token_rejects_wrong_audience(jwks):
    token = _make_token(jwks, aud="some-other-client")

    with pytest.raises(HTTPException) as err:
        auth.validate_token(token)

    assert err.value.status_code == 401


def test_validate_token_rejects_wrong_issuer(jwks):
    token = _make_token(jwks, iss="http://evil.test/realms/opal")

    with pytest.raises(HTTPException) as err:
        auth.validate_token(token)

    assert err.value.status_code == 401


def test_validate_token_rejects_expired(jwks):
    token = _make_token(jwks, exp_delta=-60)

    with pytest.raises(HTTPException) as err:
        auth.validate_token(token)

    assert err.value.status_code == 401


def test_validate_token_rejects_missing_required_claims(jwks):
    token = _make_token(jwks, drop=("exp",))

    with pytest.raises(HTTPException) as err:
        auth.validate_token(token)

    assert err.value.status_code == 401


def test_validate_token_rejects_garbage(jwks):
    with pytest.raises(HTTPException) as err:
        auth.validate_token("not.a.jwt")

    assert err.value.status_code == 401


# --- authenticate_request ----------------------------------------------------------


def test_authenticate_disabled_returns_none(monkeypatch):
    monkeypatch.delenv("OIDC_ISSUER")

    principal = asyncio.run(auth.authenticate_request(_request()))

    assert principal is None


def test_authenticate_requires_bearer_when_enabled():
    with pytest.raises(HTTPException) as err:
        asyncio.run(auth.authenticate_request(_request()))

    assert err.value.status_code == 401


def test_authenticate_sets_principal_on_request(jwks):
    request = _request(f"Bearer {_make_token(jwks, realm_roles=('agent_user',))}")

    principal = asyncio.run(auth.authenticate_request(request))

    assert principal is not None
    assert principal.subject == "u-1"
    assert request.state.principal is principal


def test_authenticate_rejects_invalid_token(jwks):
    request = _request("Bearer not.a.jwt")

    with pytest.raises(HTTPException) as err:
        asyncio.run(auth.authenticate_request(request))

    assert err.value.status_code == 401
