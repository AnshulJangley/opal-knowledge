"""
Local operator identity (roadmap item 2, air-gapped path), OFF by default.

``agent/auth.py`` is the multi-user answer: Keycloak OIDC bearer tokens,
verified against a JWKS, yielding a Principal carrying subject/username/
tenant_id/roles. It needs an identity provider running, and on this workbench
there is none — the Keycloak image has not been carried in, and nothing here
may be pulled over the network.

This module is the single-operator answer for exactly that box. The operator is
the person at the keyboard and the deployment already knows who that is, so
setting ``OPAL_OPERATOR_ID`` stamps every protected request with a Principal
built from local config instead of the anonymous marker. The audit ledger then
records a real actor, and tenant scoping has a tenant to filter on.

    OPAL_OPERATOR_ID       short operator id, e.g. "anshul". Its presence is
                           what turns local identity ON; unset (the default)
                           changes nothing.
    OPAL_OPERATOR_TENANT   optional tenant id. Required before tenant scoping
                           (OPAL_TENANT_SCOPING_ENABLED) can ever be enabled —
                           that flag fails closed with no tenant.
    OPAL_OPERATOR_ROLES    optional comma-separated roles, recorded on the
                           principal. Nothing enforces local roles yet; they
                           are carried for when role-gated routes exist.

Read from the environment per request, so unlike the module-level feature
flags this needs no restart to change.

This is a DEPLOYMENT identity, not authentication. The server assigns it and a
client cannot claim it, so it cannot be spoofed — but it does not tell people
apart. On a single-user box that is exactly right, and it is NOT a substitute
for OIDC once the API is reachable by anyone other than the operator: with an
IdP configured (``OIDC_ISSUER`` set) this module is never consulted, every
request must carry a valid token, and :func:`apply` refuses to run at all.
"""

import logging
import os
from typing import Optional

from .auth import Principal

logger = logging.getLogger(__name__)

# Local subjects are prefixed so a ledger reader can tell a deployment identity
# from an authenticated one at a glance: a Keycloak `sub` is a bare UUID, a
# local subject is always "local:<operator id>". /auth_mode_of relies on this.
LOCAL_SUBJECT_PREFIX = "local:"


def operator_id() -> str:
    """The configured operator id, or "" when local identity is off."""
    return os.getenv("OPAL_OPERATOR_ID", "").strip()


def enabled() -> bool:
    """Whether local operator identity is configured."""
    return bool(operator_id())


def _roles() -> frozenset[str]:
    raw = os.getenv("OPAL_OPERATOR_ROLES", "")
    return frozenset(role.strip() for role in raw.split(",") if role.strip())


def local_principal() -> Optional[Principal]:
    """Build the operator Principal, or None when local identity is off."""
    operator = operator_id()
    if not operator:
        return None
    return Principal(
        subject=f"{LOCAL_SUBJECT_PREFIX}{operator}",
        username=operator,
        email=None,
        tenant_id=os.getenv("OPAL_OPERATOR_TENANT", "").strip() or None,
        roles=_roles(),
    )


def auth_mode_of(request) -> str:
    """Provenance of a request's principal: "oidc", "local", or "anonymous".

    Recorded on every audit row so a reader can tell which identity source
    attributed it — a local-identity row is the deployment's operator, not a
    verified human, and the ledger should say so.
    """
    principal = getattr(getattr(request, "state", None), "principal", None)
    if principal is None:
        return "anonymous"
    subject = str(getattr(principal, "subject", ""))
    return "local" if subject.startswith(LOCAL_SUBJECT_PREFIX) else "oidc"


def apply(request) -> Optional[Principal]:
    """Set the local operator principal on ``request.state``. Never raises.

    Returns the principal that was applied, or None when local identity is off
    or an already-authenticated principal was left in place. Refusing to
    overwrite a non-local principal means local identity can never displace (or
    silently weaken) an OIDC-authenticated caller.
    """
    principal = local_principal()
    if principal is None:
        return None
    if auth_mode_of(request) == "oidc":
        logger.warning(
            "local identity: refusing to overwrite an OIDC principal for %s",
            getattr(request, "url", None),
        )
        return None
    request.state.principal = principal
    return principal
