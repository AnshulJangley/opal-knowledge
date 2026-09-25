"""
Model-server connections: the upstreams the router can forward to.

The router used to be single-upstream: one module-global client aimed at
OLLAMA_BASE_URL. This module turns that upstream into one entry of a
*connection store*, so additional OpenAI-compatible model servers (the GPU
boxes that will host the larger open-weight models) can be registered from
the control API / UI without a code change.

A connection is keyed by a slug (``[a-z0-9][a-z0-9-]*``). The slug ``local``
is reserved: it is always seeded from ``config.OLLAMA_BASE_URL`` and can
never be removed. A model id may be *qualified* as ``<slug>/<model>`` to pin
it to a specific server; a bare model id means ``local``.

Discovery is explicitly peer-scoped: a pasted base URL that resolves outside
the permitted networks (the same RFC1918/loopback allow-list the rest of the
stack uses, see ``agent/netscope.py``) is refused — consistent with the
air-gapped deployment rule. Storage mirrors ``registry.py``'s style: a
thread-locked JSON file read at call time, so tests can point it at a temp
path.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from agent.netscope import get_allowed_networks, is_client_allowed

from . import config
from . import egress

logger = logging.getLogger(__name__)

LOCAL_SLUG = "local"
LOCAL_NAME = "Local Ollama"

# Long timeout for forwarded model calls (streaming agent turns can run for
# minutes); short connect timeout so an unreachable server fails fast.
FORWARD_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
# Discovery probes must be quick — they run on control/health paths.
DISCOVER_TIMEOUT = httpx.Timeout(8.0, connect=5.0)

# How stale a successful probe may be before a control path re-probes, and
# how long a failed probe is kept before a retry is allowed.
STALE_AFTER_SECONDS = 30.0
RETRY_AFTER_FAIL_SECONDS = 5.0

_lock = threading.Lock()
# In-memory last-probe timestamps (monotonic), so the file stays the durable
# record and we only touch the network when a probe is actually stale.
_last_probe: Dict[str, float] = {}


def _file() -> Path:
    return Path(config.ROUTER_CONNECTIONS_FILE)


def _local_default() -> Dict[str, Any]:
    """The `local` connection, seeded from the operator's OLLAMA_BASE_URL."""
    return {
        "name": LOCAL_NAME,
        "base_url": config.OLLAMA_BASE_URL,
        "kind": None,  # unknown until first successful probe
        "enabled": True,
        "discovered_models": [],
        "checked_at": None,
        "error": None,
    }


def _read_raw() -> Dict[str, Any]:
    """Raw connection file contents, or an empty store on any error."""
    with _lock:
        path = _file()
        if not path.exists():
            return {"connections": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("connection store root is not an object")
            return data
        except (json.JSONDecodeError, ValueError, OSError) as e:
            logger.error("Could not read connections %s: %s", path, e)
            return {"connections": {}}


def _blank_conn() -> Dict[str, Any]:
    return {
        "name": "",
        "base_url": "",
        "kind": None,
        "enabled": True,
        "discovered_models": [],
        "checked_at": None,
        "error": None,
    }


def _coerce_conn(raw: Any) -> Dict[str, Any]:
    """Normalize an arbitrary stored value into a well-formed connection."""
    conn = _blank_conn()
    if isinstance(raw, dict):
        conn.update(
            {
                "name": str(raw.get("name") or ""),
                "base_url": str(raw.get("base_url") or ""),
                "kind": raw.get("kind"),
                "enabled": bool(raw.get("enabled", True)),
                "checked_at": raw.get("checked_at"),
                "error": raw.get("error"),
            }
        )
        models = raw.get("discovered_models")
        if isinstance(models, list):
            conn["discovered_models"] = [m for m in models if isinstance(m, str)]
    return conn


def load_connections() -> Dict[str, Dict[str, Any]]:
    """All connections, keyed by slug, with `local` always present.

    `local`'s base_url is authoritative from the environment each load: if
    the operator changes OLLAMA_BASE_URL, local follows (and its cached
    model list is dropped so the next probe repopulates it).
    """
    data = _read_raw()
    raw = data.get("connections", {})
    connections: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw, dict):
        for slug, value in raw.items():
            if not isinstance(slug, str) or not slug:
                continue
            connections[slug] = _coerce_conn(value)

    local = _local_default()
    existing = connections.get(LOCAL_SLUG)
    if existing:
        if existing["base_url"] != local["base_url"]:
            existing["base_url"] = local["base_url"]
            existing["kind"] = None
            existing["discovered_models"] = []
            existing["checked_at"] = None
            existing["error"] = None
        existing["name"] = local["name"]
        existing["enabled"] = True  # local is always usable
        connections[LOCAL_SLUG] = existing
    else:
        connections[LOCAL_SLUG] = local
    return connections


def save_connections(connections: Dict[str, Dict[str, Any]]) -> None:
    """Persist the whole connection store to disk."""
    with _lock:
        path = _file()
        payload = {"connections": connections}
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def get_connection(slug: str) -> Optional[Dict[str, Any]]:
    """One connection, or None if the slug is unknown."""
    return load_connections().get(slug)


# ── URL validation + peer scope ─────────────────────────────────────────────


def normalize_base_url(base_url: str) -> str:
    """Validate a pasted base URL and return it origin-only, no trailing slash.

    Raises ValueError with a human reason on anything unusable.
    """
    value = (base_url or "").strip()
    if not value:
        raise ValueError("base_url is required")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("base_url must start with http:// or https://")
    if "@" in parsed.netloc:
        raise ValueError("base_url must not contain credentials")
    if not parsed.hostname:
        raise ValueError("base_url has no host")
    if parsed.path not in ("", "/"):
        raise ValueError("base_url must be a server origin, not a path")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain a query or fragment")
    netloc = parsed.netloc
    # urlsplit keeps brackets for IPv6 hosts; netloc round-trips them.
    return f"{parsed.scheme}://{netloc}".rstrip("/")


def _resolve_host_ips(host: str, port: int) -> List[str]:
    """All IPs a host currently resolves to (best-effort)."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return []
    seen: List[str] = []
    for _family, _type, _proto, _canonname, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in seen:
            seen.append(ip)
    return seen


def is_allowed_upstream(base_url: str) -> Tuple[bool, str]:
    """Whether a base URL is safe for the router to dial.

    Returns ``(ok, reason)``. The URL must parse and every address the host
    resolves to must fall inside the permitted networks (loopback/RFC1918/
    link-local by default). A hostname that resolves anywhere public — or
    cannot be resolved at all — is refused rather than allowed: DNS
    rebinding would otherwise turn a pasted name into an arbitrary egress.
    """
    try:
        parsed = urlsplit(normalize_base_url(base_url))
    except ValueError as e:
        return False, str(e)
    host = parsed.hostname
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False, "base_url has an invalid port"
    if host is None:
        return False, "base_url has no host"
    ips = _resolve_host_ips(host, port)
    if not ips:
        return False, f"could not resolve {host!r}"
    networks = get_allowed_networks()
    for ip in ips:
        if not is_client_allowed(ip, networks):
            return False, (
                f"{host} resolves to {ip}, which is outside the permitted "
                "networks (air-gap rule)"
            )
    return True, ""


# ── Discovery ───────────────────────────────────────────────────────────────


async def discover(base_url: str) -> Dict[str, Any]:
    """Probe a base URL and list its models.

    Returns ``{ok, kind, models, error}``. ``kind`` is ``"ollama"`` when the
    server speaks Ollama's native /api/tags, else ``"openai"`` for a generic
    OpenAI-compatible /v1/models server. Errors are strings, never raised.
    """
    try:
        origin = normalize_base_url(base_url)
    except ValueError as e:
        return {"ok": False, "kind": None, "models": [], "error": str(e)}

    ok, reason = is_allowed_upstream(origin)
    if not ok:
        return {"ok": False, "kind": None, "models": [], "error": reason}

    # Egress allow-list: a probe is itself an outbound dial, so it may only
    # reach loopback or an operator-entered server. The refusal (if any) is
    # recorded on the audit chain before this probe returns — discover never
    # opens a socket to an unlisted destination.
    decision = egress.classify_url(origin)
    if not decision["allowed"]:
        egress.record_refused(
            target=origin,
            reason=decision["reason"],
            component="probe",
            host=decision["host"],
            port=decision["port"],
        )
        return {
            "ok": False,
            "kind": None,
            "models": [],
            "error": f"egress refused: {decision['reason']}",
        }

    transport_error: Optional[Exception] = None

    async def _probe(path: str, kind: str) -> Optional[Dict[str, Any]]:
        """One discovery attempt. Returns a result, or None if this server
        shape is absent. Transport failures are remembered so an unreachable
        server is reported as such rather than "no endpoints found"."""
        nonlocal transport_error
        try:
            response = await client.get(path)
            if response.status_code == 200:
                payload = response.json()
                items = payload.get("models", payload.get("data"))
                if isinstance(items, list):
                    ids = sorted(
                        {
                            (m.get("name") if kind == "ollama" else m.get("id"))
                            for m in items
                            if isinstance(m, dict)
                            and (m.get("name") if kind == "ollama" else m.get("id"))
                        }
                    )
                    if ids or kind == "ollama":
                        return {
                            "ok": True,
                            "kind": kind,
                            "models": ids,
                            "error": None,
                        }
        except (httpx.HTTPError, ValueError) as e:
            if isinstance(e, httpx.RequestError) and transport_error is None:
                transport_error = e
        return None

    try:
        async with httpx.AsyncClient(
            base_url=origin, timeout=DISCOVER_TIMEOUT
        ) as client:
            # Ollama's native /api/tags first — it also tells us the kind.
            result = await _probe("/api/tags", "ollama")
            if result is None:
                # A plain OpenAI-compatible server has no /api/tags; an empty
                # model list on a real Ollama would have been a hit above.
                result = await _probe("/v1/models", "openai")
    except httpx.HTTPError as e:
        if isinstance(e, httpx.RequestError) and transport_error is None:
            transport_error = e

    if result is not None:
        return result
    if transport_error is not None:
        return {
            "ok": False,
            "kind": None,
            "models": [],
            "error": f"connection failed: {transport_error}",
        }
    return {
        "ok": False,
        "kind": None,
        "models": [],
        "error": (
            "no OpenAI-compatible endpoints found "
            "(expected /v1/models or Ollama /api/tags)"
        ),
    }


# ── Store mutations ─────────────────────────────────────────────────────────


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32]
    base = base or "server"
    taken = set(load_connections())
    slug = base
    i = 2
    while slug in taken:
        slug = f"{base}-{i}"
        i += 1
    return slug


def _public_conn(conn: Dict[str, Any]) -> Dict[str, Any]:
    """A connection record shaped for API responses (all fields, no nesting)."""
    return {
        "slug": conn.get("_slug", ""),
        "name": conn.get("name", ""),
        "base_url": conn.get("base_url", ""),
        "kind": conn.get("kind"),
        "enabled": bool(conn.get("enabled", True)),
        "reachable": (
            conn.get("kind") is not None and conn.get("error") is None
        ),
        "models": conn.get("discovered_models", []),
        "checked_at": conn.get("checked_at"),
        "error": conn.get("error"),
    }


def create_connection(name: str, base_url: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """Persist a new connection from a successful discovery result."""
    connections = load_connections()
    slug = _slugify(name)
    now = _now_iso()
    connections[slug] = {
        "name": name or slug,
        "base_url": base_url,
        "kind": result.get("kind"),
        "enabled": True,
        "discovered_models": result.get("models", []),
        "checked_at": now,
        "error": None,
    }
    _last_probe[slug] = _now_mono()
    save_connections(connections)
    conn = connections[slug]
    conn["_slug"] = slug
    return _public_conn(conn)


def update_connection(slug: str, name: Optional[str] = None, enabled: Optional[bool] = None) -> Dict[str, Any]:
    """Rename or enable/disable a connection. base_url is immutable post-create."""
    connections = load_connections()
    if slug not in connections:
        raise KeyError(slug)
    if slug == LOCAL_SLUG and enabled is False:
        raise ValueError("the local connection cannot be disabled")
    conn = connections[slug]
    if name is not None and str(name).strip():
        conn["name"] = str(name).strip()
    if enabled is not None:
        conn["enabled"] = bool(enabled)
    connections[slug] = conn
    save_connections(connections)
    conn["_slug"] = slug
    return _public_conn(conn)


def remove_connection(slug: str) -> bool:
    """Delete a connection. The local connection can never be removed."""
    if slug == LOCAL_SLUG:
        raise ValueError("the local connection cannot be removed")
    connections = load_connections()
    if slug not in connections:
        return False
    del connections[slug]
    _last_probe.pop(slug, None)
    save_connections(connections)
    return True


def record_discovery(slug: str, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Merge a probe result into a stored connection and persist it."""
    connections = load_connections()
    if slug not in connections:
        return None
    conn = connections[slug]
    conn["kind"] = result.get("kind")
    conn["discovered_models"] = result.get("models", [])
    conn["error"] = result.get("error")
    conn["checked_at"] = _now_iso() if result.get("ok") else None
    _last_probe[slug] = _now_mono()
    connections[slug] = conn
    save_connections(connections)
    conn["_slug"] = slug
    return _public_conn(conn)


async def refresh_connection(slug: str) -> Dict[str, Any]:
    """Re-probe one stored connection and persist the outcome."""
    conn = get_connection(slug)
    if conn is None:
        raise KeyError(slug)
    result = await discover(conn["base_url"])
    updated = record_discovery(slug, result)
    assert updated is not None  # conn existed a moment ago
    return updated


# ── Probing on demand (with staleness guard) ────────────────────────────────


async def maybe_refresh() -> None:
    """Re-probe each enabled connection whose cached result is stale.

    Called from control/health paths so status endpoints reflect reality
    without probing on every single request (model listing does not probe).
    A connection that was never probed is probed now. Concurrent callers may
    overlap harmlessly — each probe result is merged independently, last
    write wins, and staleness keeps repeats from happening back-to-back.
    """
    now = _now_mono()
    for slug, conn in load_connections().items():
        if not conn.get("enabled", True):
            continue
        last = _last_probe.get(slug)
        if last is not None:
            stale_after = (
                STALE_AFTER_SECONDS
                if conn.get("error") is None
                else RETRY_AFTER_FAIL_SECONDS
            )
            if now - last < stale_after:
                continue
        result = await discover(conn["base_url"])
        record_discovery(slug, result)


# ── Qualified model ids + resolution ────────────────────────────────────────


def parse_qualified(model_id: str) -> Tuple[Optional[str], str]:
    """Split ``<slug>/<model>`` into (slug, model).

    Only a leading segment that names a *known* connection counts as a slug
    (``local`` included). Anything else — including ``openai/auto`` — is a
    bare model id on local.
    """
    if isinstance(model_id, str) and "/" in model_id:
        head, rest = model_id.split("/", 1)
        if head == LOCAL_SLUG:
            return LOCAL_SLUG, rest
        if head in load_connections():
            return head, rest
    return None, model_id if isinstance(model_id, str) else ""


def identity(slug: str, model: str) -> str:
    """Canonical display/registry id for a (slug, model) pair.

    Bare on `local` (backward compatible with today's registry entries and
    decision logs); qualified everywhere else so two servers can host the
    same model without colliding.
    """
    return model if slug == LOCAL_SLUG else f"{slug}/{model}"


def resolve_route_value(
    value: Optional[str], enabled_only: bool = True
) -> Optional[Tuple[str, str]]:
    """Resolve a registry route/tool value to (conn_slug, model).

    Returns None when the value is empty, names an unknown connection, or
    names a disabled connection (when ``enabled_only``). A bare value always
    resolves to ``local`` — the local connection is always enabled.
    """
    if not value:
        return None
    slug, model = parse_qualified(value)
    if slug is not None:
        conn = get_connection(slug)
        if conn is None:
            return None
        if enabled_only and not conn.get("enabled", True):
            return None
        return slug, model
    if isinstance(value, str) and "/" in value:
        # A leading segment that looks like a connection slug but is not one of
        # the known connections is a stale qualified id (its server was
        # disconnected) — not a bare local model. Leave it unresolvable so the
        # caller falls back to the role's default instead of asking `local`
        # for a model named "<unknown>/<model>".
        return None
    return LOCAL_SLUG, value


def resolve_explicit(model_id: Optional[str]) -> Optional[Tuple[str, str]]:
    """Resolve a client's model id to a pinned (conn_slug, model).

    A request pins a model only when it is *qualified* to a known, enabled
    connection (``gpu1/llama3.3-70b``). ``None`` means "not pinned — let the
    router auto-select". Registered route values are not consulted here;
    ``main.py`` checks those against the registry, preserving today's rule
    that an explicit name matching a registered model is honoured.
    """
    requested = (model_id or "").strip()
    if not requested or requested in ("auto", "Auto"):
        return None
    slug, model = parse_qualified(requested)
    if slug is not None:
        conn = get_connection(slug)
        if conn is not None and conn.get("enabled", True):
            return slug, model
    return None


# ── Forwarding clients ──────────────────────────────────────────────────────

# Forwarding clients are created per request rather than cached at module
# level: the router is low-traffic and uvicorn runs one event loop, so the
# per-call setup cost is negligible and there is no client lifecycle to get
# wrong across reloads or test loops. For local Ollama the OS/loopback layer
# gives connection reuse anyway.


def make_forward_client(base_url: str) -> httpx.AsyncClient:
    """A fresh client aimed at one connection's origin.

    The egress guard runs here — the final gate before any model-forward
    socket can open. A destination that is not loopback and not on the
    operator egress allow-list raises ``EgressRefusedError`` (the refusal is
    recorded on the audit chain first, and the request path turns the error
    into a clean 403). Loopback targets — the real traffic — short-circuit
    with no DNS and no lock.
    """
    egress.require_allowed(base_url, component="forward")
    return httpx.AsyncClient(base_url=base_url, timeout=FORWARD_TIMEOUT)


# ── time helpers ────────────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now_mono() -> float:
    return time.monotonic()
