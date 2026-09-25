"""
DB-level append-only audit (roadmap item 10), OFF by default.

When ``OPAL_DB_AUDIT_ENABLED`` is set (1/true/yes/on), every audited action
appends an immutable row to the ``audit_events`` table (sql/migrations/
003_audit_events.sql — trigger-refuses UPDATE/DELETE) and chains the same
event to the router HMAC ledger as a fire-and-forget POST with kind
``db_audit`` and source ``agent-db``.

Contract (mirrors agent/audit_feed.py):
  * disabled        -> record() is a silent no-op returning False
  * enabled         -> DB insert awaited (never raises), router chain
                       fire-and-forget (never blocks, never fails the request)
  * insert failure  -> still chains to the router with stored=False, returns
                       False, never raises into the caller

The migration is GATED — 003 is never applied to the live database without
sign-off — so this module is inert until the operator both enables the flag
and applies the migration.
"""

import json
import logging
import os
from typing import Any, Dict, Optional

from . import audit_feed

logger = logging.getLogger(__name__)

# Module-level so tests can monkeypatch the flag exactly like audit_feed's
# INGEST_KEY / ROUTER_AUDIT_URL.
OPAL_DB_AUDIT_ENABLED = os.getenv("OPAL_DB_AUDIT_ENABLED", "")


def enabled() -> bool:
    """Whether DB-level audit is on."""
    return OPAL_DB_AUDIT_ENABLED.strip().lower() in {"1", "true", "yes", "on"}


async def _insert(actor: str, action: str, resource: str, payload: Dict[str, Any]) -> bool:
    """Append one row to audit_events. Never raises."""
    try:
        from .db_utils import db_pool

        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO audit_events (actor, action, resource, payload)
                VALUES ($1, $2, $3, $4::jsonb)
                """,
                actor,
                action,
                resource,
                json.dumps(payload),
            )
        return True
    except Exception:  # noqa: BLE001 — audit must never fail the request
        logger.exception("audit_events insert failed for %s %s", action, resource)
        return False


async def record(
    action: str,
    resource: str,
    *,
    request=None,
    actor: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> bool:
    """Append a DB audit row and chain the event to the router ledger.

    Args:
        action:   short verb, e.g. "document_read" or "POST /search/hybrid"
        resource: what was acted on, e.g. "/search/hybrid" or "documents/1"
        request:  the Starlette Request (used for the actor when ``actor`` is
                  not given; ``request.state.principal`` wins, else anonymous)
        actor:    explicit actor string (wins over ``request``)
        payload:  extra JSON-serializable context

    Returns True when the DB row was stored, False when disabled or the insert
    failed. Never raises.
    """
    if not enabled():
        return False
    if actor is None:
        actor = "anonymous" if request is None else audit_feed.actor_of(request)
    payload = dict(payload) if payload else {}
    stored = await _insert(actor, action, resource, payload)
    # Fire-and-forget chain to the router ledger; a disabled feed, dead router,
    # or slow post never fails or delays the request being recorded.
    audit_feed.fire(
        "db_audit",
        {
            "resource": resource,
            "action": action,
            "actor": actor,
            "payload": payload,
            "stored": stored,
        },
        source="agent-db",
    )
    return stored
