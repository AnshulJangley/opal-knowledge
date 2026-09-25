"""Keycloak OIDC authentication for the local RAG API."""

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

import jwt
from fastapi import HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient

from . import agent_egress


bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    subject: str
    username: Optional[str]
    email: Optional[str]
    tenant_id: Optional[str]
    roles: frozenset[str]


def oidc_enabled() -> bool:
    return bool(os.getenv("OIDC_ISSUER", "").strip())


def _issuer() -> str:
    return os.environ["OIDC_ISSUER"].rstrip("/")


def _audience() -> str:
    return os.getenv("OIDC_AUDIENCE", "agentic-rag").strip()


def _jwks_url() -> str:
    return os.getenv(
        "OIDC_JWKS_URL",
        f"{_issuer()}/protocol/openid-connect/certs",
    )


@lru_cache(maxsize=4)
def _jwks_client(url: str) -> PyJWKClient:
    """A JWKS client for ``url``, refused if the egress guard disallows it.

    ``PyJWKClient`` fetches over HTTP on first use, so it is an outbound dial
    like any other and obeys the same policy: loopback, or an operator
    allow-list entry (a LAN Keycloak). A refusal raises here and is turned into
    a 401 by ``validate_token``'s handler -- fail closed, never a silent dial.
    """
    agent_egress.guard_http_base_url(
        url, var="OIDC_JWKS_URL", component="auth-jwks"
    )
    return PyJWKClient(url)


def _roles(claims: dict[str, Any]) -> frozenset[str]:
    roles = set(claims.get("realm_access", {}).get("roles", []))
    audience = _audience()
    roles.update(
        claims.get("resource_access", {}).get(audience, {}).get("roles", [])
    )
    return frozenset(str(role) for role in roles)


def validate_token(token: str) -> Principal:
    try:
        signing_key = _jwks_client(_jwks_url()).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=_audience(),
            issuer=_issuer(),
            options={"require": ["sub", "exp", "iat"]},
        )
    except Exception as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Keycloak access token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error

    required_roles = {
        role.strip()
        for role in os.getenv("OIDC_REQUIRED_ROLES", "").split(",")
        if role.strip()
    }
    token_roles = _roles(claims)
    if required_roles and not required_roles.intersection(token_roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Keycloak role is not permitted",
        )

    return Principal(
        subject=str(claims["sub"]),
        username=claims.get("preferred_username"),
        email=claims.get("email"),
        tenant_id=claims.get("tenant_id") or claims.get("department"),
        roles=token_roles,
    )


async def authenticate_request(request: Request) -> Optional[Principal]:
    """Authenticate protected API requests when OIDC is configured."""
    if not oidc_enabled():
        return None

    credentials: HTTPAuthorizationCredentials | None = await bearer_scheme(request)
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer token required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    principal = validate_token(credentials.credentials)
    request.state.principal = principal
    return principal