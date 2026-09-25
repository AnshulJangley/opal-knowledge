"""
Outbound egress guard for the opal agent — "no external calls, ever."

The router (:8060) guards the dials *it* owns; this module guards the dials the
opal agent owns: the OpenAI-compatible model and embedding HTTP clients it
builds for chat, vector search and the (optional) Graphiti graph build. The
policy is the same ``agent.netscope`` classifier the router uses, and the same
operator allow-list file (``~/.openhands/egress/allow.json`` + ``EGRESS_ALLOW``)
governs both — so one list is all the operator maintains.

Design constraints (mirroring ``router/egress.py``):

* **Standard library only** at import; ``httpx`` is imported lazily inside the
  best-effort reporter so merely importing the agent never depends on it.
* **Deterministic and refuse-closed, before any socket opens.** Every client
  factory calls ``guard_http_base_url`` (or ``guard_url``) *before* building the
  client. Loopback is allowed with no DNS and no lock; an allow-listed LAN peer
  pays a cached lookup; a public address is refused even if it is listed.
* **Fail closed at startup.** The two factories run at import time (the RAG
  agent and the embedding client are module-level), so a deployment left on the
  latent ``api.openai.com`` defaults refuses to start with an actionable error
  instead of quietly dialling the cloud on the first request.
* **Never break an allowed call.** The allowed path is a string/IP test; nothing
  is reported, recorded or logged for it. Only refusals and the one-time startup
  scope summary touch the network or the log.
* **Reversible.** ``OPAL_EGRESS_ENABLED=0`` restores old behaviour (an
  explicit operator opt-out, matching the router's ``ROUTER_EGRESS_ENABLED``).

Scope honesty: the model/embedding HTTP endpoints — the cloud-AI egress risk —
are gated in code at the client factories and are *fatal* at startup. The local
datastores (Postgres ``DATABASE_URL``, Neo4j ``NEO4J_URI``) are dialled by their
drivers, not by these clients, so they cannot be gated at the same boundary;
``validate_outbound`` still checks them at startup and records any refusal, so a
public database address is surfaced loudly rather than silently dialled. The
/network page shows the same honest scope note.

Refusals and the startup scope are reported best-effort to the router's
``POST /router/egress/report`` (the watcher + router feed the /network monitor
reads), chained into the audit ledger there. With no router or no ingest key the
agent logs locally only — reporting must never delay or break the agent.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from agent.netscope import (
    egress_allows,
    egress_allows_url,
    is_loopback_host,
    parse_allow_entry,
    parse_allow_entries,
    reset_egress_cache,
    split_host_port,
)

logger = logging.getLogger("agent.agent_egress")

# The latent defaults already present in providers.py / graph_utils.py. Kept
# here so the guard, the factories and the startup validator all read one value.
LLM_DEFAULT_BASE = "https://api.openai.com/v1"
EMBEDDING_DEFAULT_BASE = "https://api.openai.com/v1"

_state_lock = threading.Lock()
_state: Dict[str, Any] = {}


# ── enablement + effective config ────────────────────────────────────────────


def enabled() -> bool:
    """Is the agent egress guard on right now? Default on."""
    value = os.getenv("OPAL_EGRESS_ENABLED", "1").strip().lower()
    return value not in ("0", "false", "no", "off", "")


def llm_base_url() -> str:
    """Effective LLM base URL (env or the latent cloud default)."""
    return os.getenv("LLM_BASE_URL", LLM_DEFAULT_BASE)


def embedding_base_url() -> str:
    """Effective embedding base URL (env or the latent cloud default)."""
    return os.getenv("EMBEDDING_BASE_URL", EMBEDDING_DEFAULT_BASE)


def neo4j_uri() -> str:
    return os.getenv("NEO4J_URI", "bolt://localhost:7687")


def database_url() -> str:
    return os.getenv("DATABASE_URL", "")


# ── allow-list loading (same file + env the router uses) ────────────────────


def allow_file_path() -> Path:
    """The shared allow-list file: env override, else ~/.openhands/egress."""
    explicit = os.getenv("ROUTER_EGRESS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    base = os.getenv("OPAL_EGRESS_DIR", "").strip()
    if base:
        return Path(base) / "allow.json"
    return Path.home() / ".openhands" / "egress" / "allow.json"


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


def _read_allow_file(path: Path) -> List[Dict[str, Any]]:
    """Entries from the shared JSON allow-list file, if present and valid."""
    try:
        if not path.exists():
            return []
        # utf-8-sig tolerates a UTF-8 BOM — PS5.1 Set-Content -Encoding utf8
        # writes one, and an operator-edited file must stay readable.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read egress allow-list %s: %s", path, exc)
        return []
    raw_entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(raw_entries, list):
        logger.warning("Egress allow-list %s has no entries list", path)
        return []
    entries: List[Dict[str, Any]] = []
    for raw in raw_entries:
        if isinstance(raw, str):
            entry = parse_allow_entry(raw)
            if entry is not None:
                entries.append(entry)
        else:
            logger.warning("Ignoring non-string allow-list entry in %s", path)
    return entries


def _allow_entries() -> List[Dict[str, Any]]:
    """Operator allow-list: env EGRESS_ALLOW merged with the shared file.

    The file is re-read when its mtime changes, so an operator edit takes effect
    without a restart; env is parsed per call (cheap).
    """
    env_entries = parse_allow_entries(os.getenv("EGRESS_ALLOW", "") or "")
    env_raw = {e.get("raw") for e in env_entries}

    path = allow_file_path()
    mtime = _file_mtime(path)
    with _state_lock:
        cached = _state.get("allow_file")
        if cached and cached[0] == path and cached[1] == mtime:
            file_entries = cached[2]
        else:
            file_entries = _read_allow_file(path)
            _state["allow_file"] = (path, mtime, file_entries)
    merged = list(env_entries)
    seen = set(env_raw)
    for entry in file_entries:
        if entry.get("raw") not in seen:
            merged.append(entry)
            seen.add(entry.get("raw"))
    return merged


def reset() -> None:
    """Drop cached allow-list state (tests)."""
    with _state_lock:
        _state.clear()
    reset_egress_cache()


# ── classification ───────────────────────────────────────────────────────────


def classify_url(base_url: str) -> Dict[str, Any]:
    """Classify an http(s) base URL: ``{allowed, reason, host, port}``."""
    try:
        parsed = urlsplit((base_url or "").strip())
    except ValueError:
        return {"allowed": False, "reason": "unparseable destination", "host": None, "port": None}
    host = parsed.hostname
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return {"allowed": False, "reason": "invalid port in destination", "host": host, "port": None}
    allowed, reason = egress_allows_url(
        base_url,
        allow_entries=_allow_entries(),
        enabled=enabled(),
    )
    return {"allowed": allowed, "reason": reason, "host": host, "port": port}


def classify_uri(uri: str) -> Dict[str, Any]:
    """Classify any dial target — http(s) URL or ``scheme://host[:port]`` URI.

    Used for ``bolt://`` and ``postgresql://`` style datastore URIs, which are
    not http(s): the host/port are pulled out and classified by
    ``netscope.egress_allows`` directly.
    """
    try:
        parsed = urlsplit((uri or "").strip())
    except ValueError:
        return {"allowed": False, "reason": "unparseable destination", "host": None, "port": None}
    if parsed.hostname:
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return {"allowed": False, "reason": "invalid port in destination", "host": parsed.hostname, "port": None}
        allowed, reason = egress_allows(
            parsed.hostname,
            port,
            allow_entries=_allow_entries(),
            enabled=enabled(),
        )
        return {"allowed": allowed, "reason": reason, "host": parsed.hostname, "port": port}
    return {"allowed": False, "reason": "destination has no host", "host": None, "port": None}


class EgressRefusedError(Exception):
    """Raised when an agent outbound target is not egress-allowable.

    Carries the target, the environment variable that names it and the reason,
    so a startup failure tells the operator exactly which knob to fix.
    """

    def __init__(self, target: str, reason: str, var: Optional[str] = None) -> None:
        super().__init__(f"egress guard refused {target}: {reason}")
        self.target = target
        self.reason = reason
        self.var = var


def guard_http_base_url(
    base_url: str,
    *,
    var: Optional[str] = None,
    component: str = "unknown",
) -> Dict[str, Any]:
    """Refuse (raise) unless the agent may dial ``base_url`` as an OpenAI client.

    Called before every client factory constructs a client, so the refusal is
    deterministic and happens before any socket could open. Loopback (the real
    deploy: local Ollama/embeddings) is allowed with no I/O and is never
    reported.
    """
    decision = classify_url(base_url)
    if decision["allowed"]:
        return decision
    record_refused(
        target=base_url,
        reason=decision["reason"],
        component=component,
        host=decision["host"],
        port=decision["port"],
        var=var,
    )
    raise EgressRefusedError(base_url, decision["reason"], var=var)


def guard_uri(
    uri: str,
    *,
    var: Optional[str] = None,
    component: str = "unknown",
    fatal: bool = True,
) -> Dict[str, Any]:
    """``guard_http_base_url`` but for any scheme; refuse only if ``fatal``.

    The datastore URIs (bolt/postgres) cannot be gated at a client boundary the
    way the OpenAI factories are, so startup validation calls this with
    ``fatal=False``: a refused datastore is recorded and surfaced, not raised.
    """
    decision = classify_uri(uri)
    if decision["allowed"] or not enabled():
        return decision
    record_refused(
        target=uri,
        reason=decision["reason"],
        component=component,
        host=decision["host"],
        port=decision["port"],
        var=var,
    )
    if fatal:
        raise EgressRefusedError(uri, decision["reason"], var=var)
    return decision


# ── recording (best-effort → router feed + local log, never raising) ────────


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _router_report_url() -> Optional[str]:
    router = os.getenv("OPAL_ROUTER_URL", "").strip() or "http://127.0.0.1:8060"
    return router.rstrip("/") + "/router/egress/report"


def _report_to_router(event: Dict[str, Any]) -> None:
    """POST one observation to the router's egress sink, best-effort.

    No router / no ingest key / any failure ⇒ local log only. Uses a fresh sync
    httpx client with a tight timeout so reporting can never hang the agent.
    """
    ingest_key = os.getenv("ROUTER_INGEST_API_KEY", "").strip() or os.getenv("OPAL_INGEST_KEY", "").strip()
    if not ingest_key:
        return
    try:
        import httpx

        resp = httpx.post(
            _router_report_url(),
            headers={"X-Session-API-Key": ingest_key},
            json={"events": [event]},
            timeout=1.5,
        )
        if resp.status_code not in (200, 201):
            logger.debug("egress report to router returned http %s", resp.status_code)
    except Exception as exc:  # noqa: BLE001 — reporting must never raise
        logger.debug("Could not report egress event to router: %s", exc)


def record_refused(
    target: str,
    reason: str,
    component: str,
    host: Optional[str] = None,
    port: Optional[int] = None,
    var: Optional[str] = None,
) -> None:
    """Record a refusal: local warning log + best-effort router feed."""
    logger.warning(
        "egress guard: refusing %s %s (%s) — %s. Set %s to a loopback/LAN "
        "endpoint or add it to the egress allow-list (EGRESS_ALLOW).",
        component,
        target,
        var or "endpoint",
        reason,
        var or "the endpoint",
    )
    event = {
        "source": "fieldline",
        "action": "refused",
        "component": component,
        "target": target,
        "host": host,
        "port": port,
        "reason": reason,
    }
    if var:
        event["var"] = var
    _report_to_router(event)


# ── startup scope validation ─────────────────────────────────────────────────


def outbound_endpoints() -> List[Dict[str, Any]]:
    """The agent's configured dial targets and how each is classified.

    Model/embedding HTTP endpoints are ``fatal`` (the cloud-AI risk, gated at
    the client factories); the local datastores are not gated at a client
    boundary and are surfaced as warnings instead.
    """
    endpoints: List[Dict[str, Any]] = []

    def _http(url: str, var: str, component: str, fatal: bool) -> None:
        d = classify_url(url)
        endpoints.append(
            {
                "var": var,
                "endpoint": url,
                "component": component,
                "allowed": d["allowed"],
                "reason": d["reason"],
                "fatal": fatal,
            }
        )

    def _uri(uri: str, var: str, component: str, fatal: bool) -> None:
        d = classify_uri(uri)
        endpoints.append(
            {
                "var": var,
                "endpoint": uri,
                "component": component,
                "allowed": d["allowed"],
                "reason": d["reason"],
                "fatal": fatal,
            }
        )

    _http(llm_base_url(), "LLM_BASE_URL", "agent-llm", fatal=True)
    _http(embedding_base_url(), "EMBEDDING_BASE_URL", "agent-embedding", fatal=True)
    _uri(neo4j_uri(), "NEO4J_URI", "graph", fatal=False)
    db = database_url()
    if db:
        _uri(db, "DATABASE_URL", "database", fatal=False)
    return endpoints


def validate_outbound() -> Dict[str, Any]:
    """Startup scope summary for the lifespan log + the router feed.

    Returns ``{enabled, guard_file, endpoints:[...]}``. Does not raise: the
    fatal model/embedding refusals have already raised at client construction
    (module import) long before startup completes; this surfaces every endpoint
    decision (including datastores) in one readable place.
    """
    endpoints = outbound_endpoints()
    return {
        "enabled": enabled(),
        "allow_file": str(allow_file_path()),
        "endpoints": endpoints,
    }


def log_startup_scope() -> Dict[str, Any]:
    """Log one compact scope line and report refusals to the router feed."""
    summary = validate_outbound()
    parts = []
    for ep in summary["endpoints"]:
        state = "allowed" if ep["allowed"] else ("REFUSED" if ep["fatal"] else "refused(non-fatal)")
        parts.append(f"{ep['var']}={ep['endpoint']} -> {state}")
        if not ep["allowed"]:
            record_refused(
                target=ep["endpoint"],
                reason=ep["reason"],
                component=ep["component"],
                var=ep["var"],
            )
    logger.info(
        "Agent egress scope: guard=%s allow_file=%s | %s",
        summary["enabled"],
        summary["allow_file"],
        " | ".join(parts) or "(none)",
    )
    return summary
