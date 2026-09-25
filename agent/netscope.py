"""Network scoping for the opal stack.

The deployment requirement is narrow: the services must be reachable from
this machine (isolated / air-gapped install) or from the institute's own
network, and from nowhere else. Two knobs express that, and both default
closed:

    BIND_SCOPE=loopback | lan     (default: loopback)
    ALLOWED_NETWORKS=10.0.0.0/8,192.168.0.0/16   (CIDRs, default: private)

`loopback` binds 127.0.0.1 — nothing off-box can reach the service at all,
which is what an isolated single-machine install wants. `lan` binds
0.0.0.0 so the institute's own hosts can reach it, and then every request
is filtered against ALLOWED_NETWORKS by `ClientNetworkMiddleware`, so
binding wide does not mean serving wide.

CORS follows the same rule: an explicit origin allowlist, never "*".
A wildcard origin with credentials is rejected by browsers anyway, and on
a shared institute network it would let any page on any host drive the
API with the user's cookies.

The helpers carry no framework or app state, so both `agent/api.py` and
`router/main.py` import the same policy rather than each inventing one.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
ALL_INTERFACES = "0.0.0.0"

SCOPE_LOOPBACK = "loopback"
SCOPE_LAN = "lan"
VALID_SCOPES = (SCOPE_LOOPBACK, SCOPE_LAN)

# RFC1918 + loopback + link-local. These are the ranges an institute LAN
# actually uses; a public address is never in this set, so the default
# refuses internet-routable clients even if the port is somehow exposed.
DEFAULT_ALLOWED_NETWORKS: tuple[str, ...] = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)


def _split_env(name: str) -> List[str]:
    """Comma/whitespace separated env var as a list of non-empty values."""
    raw = os.getenv(name, "")
    return [part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()]


def get_bind_scope() -> str:
    """Configured bind scope, defaulting to the closed option."""
    scope = os.getenv("BIND_SCOPE", SCOPE_LOOPBACK).strip().lower()
    if scope not in VALID_SCOPES:
        logger.warning(
            "Unknown BIND_SCOPE %r; falling back to %s", scope, SCOPE_LOOPBACK
        )
        return SCOPE_LOOPBACK
    return scope


def resolve_bind_host(explicit: Optional[str] = None) -> str:
    """Host to bind the server to.

    `explicit` (an operator-set APP_HOST/ROUTER_HOST) always wins, so an
    existing deployment that pins its own address keeps working. Otherwise
    the scope decides, and the default is loopback — never 0.0.0.0 by
    accident.
    """
    if explicit and explicit.strip():
        return explicit.strip()
    return ALL_INTERFACES if get_bind_scope() == SCOPE_LAN else LOOPBACK_HOST


def get_allowed_networks() -> List[ipaddress._BaseNetwork]:
    """Parsed ALLOWED_NETWORKS, or the private-range default."""
    configured = _split_env("ALLOWED_NETWORKS") or list(DEFAULT_ALLOWED_NETWORKS)
    networks: List[ipaddress._BaseNetwork] = []
    for entry in configured:
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.error("Ignoring invalid ALLOWED_NETWORKS entry %r", entry)
    if not networks:
        logger.error(
            "ALLOWED_NETWORKS produced no usable networks; falling back to loopback only"
        )
        networks = [ipaddress.ip_network("127.0.0.0/8")]
    return networks


def _is_ip_peer(host: Optional[str]) -> bool:
    """Whether a peer address is a real IP (i.e. arrived over the network)."""
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def is_client_allowed(
    client_host: Optional[str],
    networks: Optional[Sequence[ipaddress._BaseNetwork]] = None,
) -> bool:
    """Whether a client address falls inside the allowed networks.

    An unparseable or missing address is refused rather than allowed: the
    only callers that legitimately have no peer address are in-process
    test clients, which are handled by the middleware's own exemption.
    """
    if not client_host:
        return False
    try:
        address = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    # An IPv4 client arriving over a dual-stack socket shows up as
    # ::ffff:10.0.0.5; compare it as the IPv4 address it really is so
    # plain 10.0.0.0/8 rules match.
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    for network in networks if networks is not None else get_allowed_networks():
        if address.version == network.version and address in network:
            return True
    return False


def get_allowed_origins(default_ports: Iterable[int] = ()) -> List[str]:
    """Browser origins permitted to call the API.

    Defaults to localhost/127.0.0.1 on the given ports — enough for the
    bundled workbench and a local opal, and nothing else. Set
    ALLOWED_ORIGINS to the institute's own host(s) for a LAN install.
    """
    configured = _split_env("ALLOWED_ORIGINS")
    if configured:
        return [origin.rstrip("/") for origin in configured]

    origins: List[str] = []
    for port in default_ports:
        origins.append(f"http://localhost:{port}")
        origins.append(f"http://127.0.0.1:{port}")
    return origins


def describe_scope() -> str:
    """One-line summary for the startup log."""
    scope = get_bind_scope()
    networks = ", ".join(str(n) for n in get_allowed_networks())
    return f"bind_scope={scope} allowed_networks=[{networks}]"


class ClientNetworkMiddleware(BaseHTTPMiddleware):
    """Refuse requests from outside the allowed networks.

    This is the half of the requirement that binding cannot express: on a
    `lan` install the socket must accept connections from the institute's
    hosts, so the filter — not the bind address — is what keeps everything
    else out. Networks are parsed once at construction; a policy change is
    a restart, which also means a request cannot be let through by a
    half-edited env var.
    """

    def __init__(self, app, networks: Optional[Sequence] = None) -> None:
        super().__init__(app)
        self.networks = list(networks) if networks is not None else get_allowed_networks()

    async def dispatch(self, request, call_next):
        client = request.client
        # A peer that is not an IP address did not arrive over TCP — an
        # in-process ASGI transport (TestClient reports "testclient") or a
        # unix socket. There is no network hop to scope, and the value comes
        # from the transport rather than a client-supplied header, so it
        # cannot be spoofed from off-box.
        if client is None or not _is_ip_peer(client.host):
            return await call_next(request)

        if not is_client_allowed(client.host, self.networks):
            logger.warning(
                "Refused %s %s from out-of-scope client %s",
                request.method,
                request.url.path,
                client.host,
            )
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Client address is outside the permitted network scope."
                },
            )
        return await call_next(request)


# ── Outbound egress classification (shared by router guard + agent start-up)
# ─────────────────────────────────────────────────────────────────────────────
#
# The companion to the *inbound* scope rules above: these helpers decide what a
# service is allowed to DIAL. Loopback is always allowed; every other
# destination must name an operator-entered allow-list entry (``host[:port]``,
# EGRESS_ALLOW env / allow-list file) — and still resolve inside the permitted
# networks, so a public address is never dialable even if a config file is
# edited at runtime. The classifier is pure (no framework state) so both the
# router (:8060) and the opal agent import the same policy, and the
# deterministic refusal happens BEFORE any socket opens.
#
# Resolved addresses are cached briefly (per-hostname) so the hot forward path
# — which is loopback in practice and short-circuits before any DNS — never
# pays a lookup, while allow-list LAN peers only resolve on a cache miss.

_DNS_TTL_SECONDS = 60.0
_dns_cache: Dict[str, Tuple[float, List[str]]] = {}
_dns_lock = threading.Lock()

# Hosts whose every address is loopback. Dialing these is always allowed.
_LOOPBACK_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)
# Hostnames treated as loopback without a DNS lookup (they are /etc/hosts-
# mapped to 127.0.0.1/::1 on any machine worth talking to).
_LOOPBACK_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "local"}
)


def _parse_ip(host: str) -> Optional[ipaddress._BaseAddress]:
    """Parse a host string as an IP address, unwrapping IPv4-mapped IPv6."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if getattr(address, "ipv4_mapped", None):
        return address.ipv4_mapped
    return address


def _is_loopback_address(address: ipaddress._BaseAddress) -> bool:
    return any(
        address.version == net.version and address in net for net in _LOOPBACK_NETS
    )


def is_loopback_host(host: Optional[str]) -> bool:
    """Whether a dial destination is loopback without needing a DNS lookup.

    True for ``localhost``-style names and for any literal loopback IP
    (127.0.0.0/8 or ::1). A hostname that merely *resolves* to loopback is
    handled by the classifier after resolution.
    """
    if not host:
        return False
    value = host.strip().strip("[]").casefold()
    if value in _LOOPBACK_NAMES:
        return True
    address = _parse_ip(value)
    return address is not None and _is_loopback_address(address)


def resolve_tcp_ips(host: str, port: Optional[int] = None) -> List[str]:
    """All IPv4/IPv6 addresses a host currently resolves to (cached, best-effort).

    Literal IPs short-circuit (no DNS). Hostnames resolve via ``getaddrinfo``
    and are cached for ``_DNS_TTL_SECONDS`` so repeated checks are cheap and
    stable within a short window. Returns ``[]`` on failure — callers refuse
    rather than allow on an unresolvable destination (DNS-rebinding defence).
    """
    value = (host or "").strip().strip("[]")
    if not value:
        return []
    literal = _parse_ip(value)
    if literal is not None:
        return [str(literal)]
    now = time.monotonic()
    with _dns_lock:
        cached = _dns_cache.get(value)
        if cached and now - cached[0] < _DNS_TTL_SECONDS:
            return list(cached[1])
    try:
        infos = socket.getaddrinfo(value, port or 0, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return []
    seen: List[str] = []
    for _family, _type, _proto, _canonname, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in seen:
            seen.append(ip)
    with _dns_lock:
        _dns_cache[value] = (now, list(seen))
    return seen


def reset_egress_cache() -> None:
    """Drop the DNS cache (used by tests between scenarios)."""
    with _dns_lock:
        _dns_cache.clear()


def _parse_port(text: str, raw: str) -> int:
    """Parse a port tail, raising ValueError unless it is 1..65535."""
    if not text.isdigit():
        raise ValueError(f"invalid port in {raw!r}")
    port = int(text)
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range in {raw!r}")
    return port


def split_host_port(raw: str) -> Tuple[str, Optional[int]]:
    """Split ``host[:port]`` into (host, port-or-None).

    Handles bracketed IPv6 (``[::1]:11434``) and bare IPv6 (``::1``). When a
    port is present it must be an integer in 1..65535; anything malformed —
    an empty host, a non-numeric or out-of-range port — raises ``ValueError``
    with a human reason.
    """
    value = (raw or "").strip()
    if not value:
        raise ValueError("empty host[:port]")
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ValueError(f"unterminated IPv6 bracket in {raw!r}")
        host = value[1:end]
        rest = value[end + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            raise ValueError(f"unexpected text after IPv6 host in {raw!r}")
        return host, _parse_port(rest[1:], raw)
    # No brackets. A single colon separates host:port; two or more colons
    # means an unbracketed IPv6 literal, which is the host with no port.
    if ":" in value:
        head, _, tail = value.rpartition(":")
        if ":" in head:  # unbracketed IPv6 (more than one colon)
            return value, None
        if not head:
            raise ValueError(f"missing host in {raw!r}")
        return head, _parse_port(tail, raw)
    return value, None


def parse_allow_entry(raw: str) -> Optional[Dict[str, Any]]:
    """Parse one operator allow-list entry into ``{host, port, raw}``.

    Returns ``None`` (never raises) for a malformed entry — a bad entry must
    not crash the router; it is skipped and surfaced in ``status()`` instead.
    """
    try:
        host, port = split_host_port(raw)
    except ValueError:
        return None
    if not host:
        return None
    return {"host": host, "port": port, "raw": raw.strip()}


def parse_allow_entries(text: str) -> List[Dict[str, Any]]:
    """Parse a comma/whitespace-separated allow-list string into entries."""
    entries: List[Dict[str, Any]] = []
    for part in _split_env_allow(text):
        entry = parse_allow_entry(part)
        if entry is not None:
            entries.append(entry)
    return entries


def _split_env_allow(text: str) -> List[str]:
    raw = (text or "").replace("\n", ",")
    return [part.strip() for part in raw.split(",") if part.strip()]


def egress_allows(
    host: Optional[str],
    port: Optional[int],
    *,
    allow_entries: Sequence[Dict[str, Any]],
    enabled: bool,
    networks: Optional[Sequence[ipaddress._BaseNetwork]] = None,
) -> Tuple[bool, str]:
    """Whether the router may dial ``host:port``.

    Returns ``(allowed, reason)``. Decision order (all refuse-closed):

    1. guard disabled → allowed (explicit operator opt-out);
    2. literal loopback host → allowed (no DNS);
    3. a hostname whose *resolved* addresses are all loopback → allowed;
    4. any resolved address outside the permitted networks (i.e. public) →
       refused — the allow-list can only ever name local/LAN peers;
    5. a resolved-address intersection + port match with an allow-list entry →
       allowed;
    6. otherwise → refused as not allow-listed.
    """
    if not enabled:
        return True, "egress guard disabled (ROUTER_EGRESS_ENABLED=0)"
    if is_loopback_host(host):
        return True, "loopback destination (implicitly allowed)"
    if not host:
        return False, "destination has no host"
    nets = list(networks) if networks is not None else get_allowed_networks()
    ips = resolve_tcp_ips(host, port)
    if not ips:
        return False, f"could not resolve {host!r} (refused closed)"
    if all(_is_loopback_address(_parse_ip(ip)) for ip in ips):
        return True, "hostname resolves to loopback only"
    for ip in ips:
        if not is_client_allowed(ip, nets):
            return False, (
                f"{host} resolves to {ip}, a public address — refused: "
                "the egress allow-list can only name local/LAN peers"
            )
    for entry in allow_entries:
        if entry.get("port") is not None and entry["port"] != port:
            continue
        entry_ips = resolve_tcp_ips(
            entry["host"], entry.get("port") if entry.get("port") is not None else port
        )
        if set(ips) & set(entry_ips):
            return True, f"egress allow-list match: {entry.get('raw') or entry['host']}"
    return False, "not in the operator egress allow-list (EGRESS_ALLOW)"


def egress_allows_url(
    base_url: str,
    *,
    allow_entries: Sequence[Dict[str, Any]],
    enabled: bool,
    networks: Optional[Sequence[ipaddress._BaseNetwork]] = None,
) -> Tuple[bool, str]:
    """``egress_allows`` over a full ``http(s)://host[:port]`` URL.

    Parses the URL origin and refuses anything that is not an absolute http(s)
    URL with no path — same shape the router accepts as a base URL.
    """
    try:
        parsed = urlsplit((base_url or "").strip())
    except ValueError:
        return False, "unparseable destination URL"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "destination must be an http(s)://host[:port] URL"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False, "destination URL has an invalid port"
    return egress_allows(
        parsed.hostname,
        port,
        allow_entries=allow_entries,
        enabled=enabled,
        networks=networks,
    )

