"""
App-side tenant isolation (roadmap item 9 / D3), OFF by default.

``OPAL_TENANT_SCOPING_ENABLED`` (1/true/yes/on) turns on fail-closed tenant
filtering for database-backed reads and search. Tenant ownership lives in
``documents.tenant_id`` (migration 001_tenants_rls.sql). That migration is
GATED — never applied to the live database without sign-off — so this module
fails CLOSED when the column is absent: with scoping on, a query whose tenant
cannot be proven is answered with zero results, never with a leak.

Rules (same spirit as the 001 GUC helper ``_current_tenant_id()`` returning
NULL -> 0 rows):
  * enabled + no tenant context  -> zero results (fail closed)
  * enabled + tenant + column    -> results restricted to that tenant
  * enabled + tenant + NO column -> zero results + loud log (isolation cannot
                                    be proven without the schema)
  * disabled (default)           -> changes nothing

Search results are filtered after retrieval by one batched ownership query
rather than injecting tenant predicates into match_chunks/hybrid_search, so
this module stays additive and testable while 001 is gated. Graph results
carry no document_id (Neo4j facts are corpus-level), so graph search is gated
only on the presence of a tenant context.

Note: the documents.tenant_id column probe is cached per process; if an
operator applies 001 after startup, restart the worker to clear the cache.
"""

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Module-level so tests can monkeypatch the flag.
OPAL_TENANT_SCOPING_ENABLED = os.getenv("OPAL_TENANT_SCOPING_ENABLED", "")

_tenant_column_cache: Optional[bool] = None


def enabled() -> bool:
    """Whether tenant scoping is on."""
    return OPAL_TENANT_SCOPING_ENABLED.strip().lower() in {"1", "true", "yes", "on"}


def tenant_of(request) -> Optional[str]:
    """The caller's tenant_id from request.state.principal, else None."""
    principal = getattr(getattr(request, "state", None), "principal", None)
    return getattr(principal, "tenant_id", None) if principal else None


def graph_allowed(request) -> bool:
    """Graph search passes only with a tenant context when scoping is on.

    Graph facts are corpus-level (no document_id to filter on), so with
    scoping on and no tenant we cannot isolate the caller — fail closed to
    zero results rather than leak shared facts.
    """
    if not enabled():
        return True
    return bool(tenant_of(request))


async def _tenant_column_exists() -> bool:
    """Whether documents.tenant_id exists (migration 001 applied). Cached."""
    global _tenant_column_cache
    if _tenant_column_cache is not None:
        return _tenant_column_cache
    from .db_utils import db_pool

    try:
        async with db_pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'documents' "
                "AND column_name = 'tenant_id'"
            )
        _tenant_column_cache = bool(found)
    except Exception:  # noqa: BLE001 — fail closed when the probe fails
        logger.exception("documents.tenant_id column probe failed; failing closed")
        _tenant_column_cache = False
    return _tenant_column_cache


async def filter_results(
    request,
    results: List[Dict[str, Any]],
    *,
    id_key: str = "document_id",
) -> List[Dict[str, Any]]:
    """Restrict DB-backed results to the caller's tenant (fail-closed).

    Pass-through when disabled. With scoping on, results whose document does
    not belong to the tenant — or whose tenant/column cannot be established —
    are dropped (zero results, never a leak).
    """
    if not enabled():
        return results

    tenant_id = tenant_of(request)
    if not tenant_id:
        logger.warning(
            "tenant scoping enabled but no tenant context; returning zero results"
        )
        return []

    # Without documents.tenant_id we cannot prove isolation -> fail closed.
    if not await _tenant_column_exists():
        logger.error(
            "tenant scoping enabled but documents.tenant_id missing "
            "(001 not applied); returning zero results"
        )
        return []

    doc_ids: List[Any] = []
    for r in results:
        did = r.get(id_key)
        if did and did not in doc_ids:
            doc_ids.append(did)
    if not doc_ids:
        return []

    from .db_utils import db_pool

    try:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id::text AS id FROM documents "
                "WHERE id = ANY($1::uuid[]) AND tenant_id = $2",
                doc_ids,
                tenant_id,
            )
    except Exception:  # noqa: BLE001 — fail closed when the check fails
        logger.exception("tenant filter query failed; failing closed")
        return []

    allowed = {str(row["id"]) for row in rows}
    return [r for r in results if str(r.get(id_key) or "") in allowed]


async def allow_document(request, document: Optional[Dict[str, Any]]) -> bool:
    """Whether a single-document read is permitted (fail-closed).

    False when disabled-tenant, tenant missing, column missing, document
    absent, the ownership check fails, or the document belongs to another
    tenant. True only when the caller's tenant owns the document (or scoping
    is off entirely).
    """
    if not enabled():
        return True
    tenant_id = tenant_of(request)
    if not tenant_id or document is None:
        return False
    if not await _tenant_column_exists():
        return False
    doc_id = document.get("id") if isinstance(document, dict) else None
    if not doc_id:
        return False

    from .db_utils import db_pool

    try:
        async with db_pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT 1 FROM documents WHERE id = $1::uuid AND tenant_id = $2",
                    doc_id,
                    tenant_id,
                )
            )
    except Exception:  # noqa: BLE001 — fail closed when the check fails
        logger.exception("tenant document check failed; failing closed")
        return False
