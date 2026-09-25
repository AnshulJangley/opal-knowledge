"""
Compliance report generation over the router's immutable audit ledger.

Each framework gets an honest self-assessment: the controls this ledger really
covers (event logging, log integrity/protection via the HMAC chain and WORM
store, a server-held secret) versus items that are only *partial* here because
they belong to other layers of the stack (operator alerting, identity/access
attribution waiting on Keycloak, opal direct-access auditing, clock
sync). Statuses never overclaim: ``covered`` only when the ledger genuinely
provides the capability, ``partial`` otherwise, with an evidence line saying
what exists and what is missing. These reports are inputs to an audit, not a
certification.
"""

from typing import Any, Dict, List, Optional

# Version-bearing, read-only report; no pydantic needed (dicts only).

# CMMC 2.0 (Level 2) Audit & Accountability (AU) family.
_CMMC_CONTROLS: List[Dict[str, Any]] = [
    {
        "id": "AU.2.041",
        "title": "Audit logging mechanisms are active for every relevant event",
        "status": "covered",
        "evidence": (
            "The router appends every LLM interaction — chat requests, streamed/"
            "non-streamed responses, embedding calls, grounding retrieval — to the "
            "audit ledger, and every refused outbound dial (egress guard) as a "
            "chained `egress` record."
        ),
    },
    {
        "id": "SC.3.183",
        "title": "Deny network communications by default; allow by exception",
        "status": "covered",
        "evidence": (
            "Outbound egress is refused by default: the router may only dial "
            "loopback or an operator-entered allow-list (EGRESS_ALLOW / allow "
            "file); public destinations are refused even when listed. Refusals "
            "are recorded on the chain as `egress` entries and surfaced on the "
            "/network monitor page."
        ),
    },
    {
        "id": "AU.2.042",
        "title": "Create and safeguard audit records (non-repudiation)",
        "status": "covered",
        "evidence": (
            "Append-only WORM store; each record is HMAC-SHA256 chained to the one "
            "before it under a server-held key; verify() detects any alteration and "
            "reports the exact breaking sequence number."
        ),
    },
    {
        "id": "AU.2.043",
        "title": "Alert on audit-logging process failure",
        "status": "partial",
        "evidence": (
            "Append failures are logged to the router log; no operator alerting "
            "channel is wired yet."
        ),
    },
    {
        "id": "AU.2.044",
        "title": "Review and update logged events",
        "status": "partial",
        "evidence": (
            "Verification and review surface is the /audit page; periodic manual "
            "review is an operator procedure, not automated."
        ),
    },
]

# ITAR 22 CFR 120-130 recordkeeping posture for controlled technical data.
_ITAR_CONTROLS: List[Dict[str, Any]] = [
    {
        "id": "ITAR-rec-1",
        "title": "Record of access / release of controlled technical data",
        "status": "partial",
        "evidence": (
            "Knowledge-base retrieval (document titles + scores) is recorded on the "
            "router chain via grounding; direct opal access (agent curls, "
            "graph views) is not yet audited."
        ),
    },
    {
        "id": "ITAR-rec-2",
        "title": "Integrity and protection of records",
        "status": "covered",
        "evidence": (
            "WORM append-only ledger with an HMAC-SHA256 hash chain and a "
            "server-held secret; records are tamper-evident."
        ),
    },
    {
        "id": "ITAR-rec-3",
        "title": "Time and actor attribution on records",
        "status": "partial",
        "evidence": (
            "Each record carries a UTC timestamp; actor is the single OS user and "
            "conversation. Named user/role attribution awaits Keycloak SSO."
        ),
    },
]

# ISO/IEC 27001:2022 Annex A — logging & monitoring controls.
_ISO_CONTROLS: List[Dict[str, Any]] = [
    {
        "id": "A.12.4.1",
        "title": "Event logging",
        "status": "covered",
        "evidence": (
            "Router records LLM requests/responses and grounding decisions with "
            "timestamps, route, model, and content hashes, plus egress-guard "
            "refusals of out-of-allow-list destinations."
        ),
    },
    {
        "id": "A.13.1.1",
        "title": "Network controls",
        "status": "covered",
        "evidence": (
            "Services bind per BIND_SCOPE with a client-network filter; outbound "
            "dials are refused unless loopback or on the operator egress "
            "allow-list (deny-by-default, permit by exception)."
        ),
    },
    {
        "id": "A.12.4.2",
        "title": "Protection of log information",
        "status": "covered",
        "evidence": (
            "Append-only WORM file, HMAC-SHA256 chained, key held server-side and "
            "out of the repo tree; no update/delete path exists."
        ),
    },
    {
        "id": "A.12.4.3",
        "title": "Administrator and operator logs",
        "status": "partial",
        "evidence": (
            "Operator model-server changes (connect/disconnect/route reassignment) "
            "are not yet chained; only LLM-path events are."
        ),
    },
    {
        "id": "A.12.4.4",
        "title": "Clock synchronisation",
        "status": "partial",
        "evidence": (
            "Timestamps come from the host UTC clock; the air-gapped box has no NTP "
            "source configured."
        ),
    },
]

_CONTROLS = {
    "cmmc": ("CMMC 2.0 Level 2 — Audit & Accountability (AU)", _CMMC_CONTROLS),
    "itar": ("ITAR (22 CFR 120-130) — recordkeeping posture", _ITAR_CONTROLS),
    "iso27001": ("ISO/IEC 27001:2022 Annex A — logging & monitoring", _ISO_CONTROLS),
}

_DISCLAIMER = (
    "Self-assessment generated from the router audit ledger. It is an input to "
    "an audit, not a certification, and should be read with the partial items "
    "above in mind."
)


def _identity(value: Any) -> Any:
    """Accessor that tolerates a dict or already-resolved control entry."""
    return value


def build_report(records: List[Dict[str, Any]], standard: str) -> Dict[str, Any]:
    """Build a framework report over a list of chained ledger records."""
    label, controls = _CONTROLS.get(standard, _CONTROLS["cmmc"])

    by_kind: Dict[str, int] = {}
    by_category: Dict[str, int] = {}
    by_operation: Dict[str, int] = {}
    grounded_turns = 0
    docs_retrieved = 0
    distinct_docs: set = set()
    seals = 0
    egress_refused = 0
    egress_observed = 0
    egress_actions: Dict[str, int] = {}
    egress_components: Dict[str, int] = {}
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None

    for record in records:
        kind = record.get("kind")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        ts = record.get("ts")
        if ts:
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

        category = record.get("category")
        if category:
            by_category[category] = by_category.get(category, 0) + 1
        operation = record.get("operation")
        if operation:
            by_operation[operation] = by_operation.get(operation, 0) + 1

        if kind == "seal":
            seals += 1
        if kind == "egress":
            action = record.get("action") or "observed"
            egress_actions[action] = egress_actions.get(action, 0) + 1
            if action == "refused":
                egress_refused += 1
            else:
                egress_observed += 1
            component = record.get("component") or "unknown"
            egress_components[component] = egress_components.get(component, 0) + 1
        grounding = record.get("grounding")
        if isinstance(grounding, dict) and grounding.get("triggered"):
            grounded_turns += 1
            docs = grounding.get("documents") or []
            docs_retrieved += len(docs)
            for doc in docs:
                if isinstance(doc, dict) and doc.get("title"):
                    distinct_docs.add(doc["title"])

    return {
        "standard": standard,
        "framework": label,
        "ledger": "router",
        "generated_at": _now_iso(),
        "window": {"from_ts": first_ts, "to_ts": last_ts},
        "counts": {
            "entries": len(records),
            "by_kind": by_kind,
            "by_category": by_category,
            "by_operation": by_operation,
            "grounding": {
                "grounded_turns": grounded_turns,
                "docs_retrieved": docs_retrieved,
                "distinct_documents": len(distinct_docs),
            },
            "seals": seals,
            "egress": {
                "refused": egress_refused,
                "observed": egress_observed,
                "by_action": egress_actions,
                "by_component": egress_components,
            },
        },
        "control_refs": [_identity(c) for c in controls],
        "disclaimer": _DISCLAIMER,
    }


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def router_report(standard: str = "cmmc") -> Dict[str, Any]:
    """Build the report straight from the configured ledger file + chain check."""
    from . import audit, config

    if standard not in _CONTROLS:
        raise ValueError(
            f"Unknown framework '{standard}'; valid: {sorted(_CONTROLS)}"
        )
    entries = audit.read_entries(0, 10**9)
    report = build_report(entries, standard)
    report["integrity"] = audit.verify()
    return report
