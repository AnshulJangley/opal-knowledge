"""
Fire-and-forget audit feed: agent -> router ledger (roadmap item 13).

The immutable ledger (``router/audit.py``) is a **single-writer** chain: the
router process holds the HMAC key and the cached tail, and every append happens
under its lock. A second process appending to the same JSONL would compute its
``prev_hash`` from a stale tail and fork the chain — so the agent never touches
the ledger file directly. It posts events over HTTP to the router's
``POST /router/audit/ingest`` endpoint (guarded by the shared
``ROUTER_INGEST_API_KEY`` convention, the same as /router/audit/anchor), and the
router appends on the agent's behalf.

Standing rule: **the audit path must never fail or delay the request it
records.** Every function here is fire-and-forget — a dead or slow router, an
unset key, or a serialization error drops the event with a logged warning and
the caller proceeds untouched. The feed is entirely opt-in via two env vars:

    ROUTER_INGEST_API_KEY   the shared ingest key (must match the router's)
    ROUTER_AUDIT_URL        router audit endpoint; defaults to the standard
                            local router at :8060
"""

import asyncio
import logging
import os
from typing import Any, Dict, Optional

from . import agent_egress

logger = logging.getLogger(__name__)

ROUTER_AUDIT_URL = os.getenv(
    "ROUTER_AUDIT_URL", "http://127.0.0.1:8060/router/audit/ingest"
)
INGEST_KEY = os.getenv("ROUTER_INGEST_API_KEY", "")

# Hard cap on the whole outbound attempt. The recorded request is normally not
# delayed at all (fire-and-forget task); this only bounds the orphaned task.
_FEED_TIMEOUT_S = 1.0


def feed_enabled() -> bool:
    """The feed is live only when the router URL and ingest key are both set.

    With no key configured the feed is silently off, which keeps the audit
    path inert on installs that have not enabled it.
    """
    return bool(ROUTER_AUDIT_URL and INGEST_KEY)


def actor_of(request: Any) -> str:
    """Best-known actor for a request: the OIDC principal when auth is on,
    otherwise the anonymous marker."""
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        return getattr(principal, "username", None) or getattr(
            principal, "subject", "anonymous"
        )
    return "anonymous"


async def post_audit_event(
    kind: str,
    fields: Dict[str, Any],
    *,
    source: str = "agent-direct",
    conversation_id: Optional[str] = None,
) -> bool:
    """Post one event to the router ledger. Never raises.

    Returns whether the router accepted it; ``False`` when the feed is
    disabled or the post failed (logged, not raised). Tests can await this
    directly; the request path uses :func:`fire` instead.
    """
    if not feed_enabled():
        return False
    # The audit sink is an outbound dial like every other the agent makes, so it
    # obeys the same policy: loopback, or an operator allow-list entry. The
    # check is non-fatal -- this path must never raise into the request it
    # records -- so a refused destination drops the event with the guard's own
    # logged refusal (component=audit-feed) instead of posting off-box.
    if agent_egress.enabled() and not agent_egress.guard_uri(
        ROUTER_AUDIT_URL,
        var="ROUTER_AUDIT_URL",
        component="audit-feed",
        fatal=False,
    )["allowed"]:
        return False
    try:
        import httpx

        payload = {
            "kind": kind,
            "source": source,
            "conversation_id": conversation_id,
            "fields": fields,
        }
        async with httpx.AsyncClient(timeout=_FEED_TIMEOUT_S) as client:
            resp = await client.post(
                ROUTER_AUDIT_URL,
                json=payload,
                headers={"X-Session-API-Key": INGEST_KEY},
            )
        if resp.status_code >= 300:
            logger.warning(
                "audit feed: router returned %s for kind=%s", resp.status_code, kind
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - audit must never raise into the caller
        logger.warning("audit feed: dropped event kind=%s: %s", kind, exc)
        return False


def fire(
    kind: str,
    fields: Dict[str, Any],
    *,
    source: str = "agent-direct",
    conversation_id: Optional[str] = None,
) -> None:
    """Schedule a fire-and-forget post to the ledger. Never blocks, never raises."""
    if not feed_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("audit feed: no running loop, dropping kind=%s", kind)
        return
    loop.create_task(
        post_audit_event(kind, fields, source=source, conversation_id=conversation_id)
    )
