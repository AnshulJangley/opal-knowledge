"""
Outbound egress guard for the model router — "no external calls, ever".

The air-gap is *shown*, not just hoped for: this module refuses, in code and
before any socket opens, every destination that is not loopback or an
operator-entered allow-list entry, and it records every refusal on the
immutable audit ledger (kind ``egress``) plus a plain JSONL feed — the two
stores behind the visible /network monitor. The Windows watcher
(``scripts/egress-watch.ps1`` in the workbench) posts its observations to the
same sink, so refusals at the OS layer and at the code layer live in one
place and read as one story.

Design constraints, mirroring ``router/audit.py``:

* **Standard library only** — this box is air-gapped.
* **The guard must never fail or delay an allowed call.** The classification
  for a loopback target (the actual traffic: local Ollama, opal on
  127.0.0.1) is a string/IP test with no DNS and no lock; only allow-listed
  LAN peers pay a cached ``getaddrinfo``. Recording is best-effort and
  non-raising on the refusal path (there is no allowed LLM call to delay).
* **Deterministic and refuse-closed.** A destination is allowed only by the
  rules in ``agent.netscope.egress_allows``; an unresolvable or unlisted
  destination is refused. A public address is refused even when listed — the
  allow-list can only ever name local/LAN peers (see ``netscope``).
* **Two stores.** Refusals are appended to the WORM HMAC chain so a tampered
  or deleted record is provable, and to ``egress.jsonl`` (a readable feed the
  /network page polls, mirroring ``decisions.jsonl``).

The low-level classifier lives in ``agent/netscope.py`` so the opal
agent's startup guard reuses the same policy without importing the router.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from agent.netscope import (
    egress_allows_url,
    parse_allow_entries,
)

from . import audit
from . import config

logger = logging.getLogger("router.egress")

# Max events read back for GET /router/egress/events and status summaries.
_EVENTS_READ_LIMIT = 500

_state_lock = threading.Lock()
_state: Dict[str, Any] = {}

# ── config access (read at call time so tests can monkeypatch) ──────────────


def _cfg(name: str, default: Any = None) -> Any:
    return getattr(config, name, default)


def enabled() -> bool:
    """Is the egress guard on right now?"""
    return bool(_cfg("ROUTER_EGRESS_ENABLED", True))


def events_file() -> Path:
    return Path(_cfg("ROUTER_EGRESS_EVENTS_FILE", ""))


# ── allow-list loading (env EGRESS_ALLOW merged with the JSON file) ─────────


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


def _read_allow_file(path: Path) -> List[Dict[str, Any]]:
    """Entries from the durable JSON allow-list file, if present and valid."""
    try:
        if not path.exists():
            return []
        # utf-8-sig tolerates a UTF-8 BOM — Windows editors (PowerShell 5.1
        # Set-Content -Encoding utf8) write one, and an operator-edited
        # allow-list must not silently become unreadable because of it.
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
            parsed = _parse_one(raw)
            if parsed is not None:
                entries.append(parsed)
        else:
            logger.warning("Ignoring non-string allow-list entry in %s", path)
    return entries


def _parse_one(raw: str) -> Optional[Dict[str, Any]]:
    from agent.netscope import parse_allow_entry

    entry = parse_allow_entry(raw)
    if entry is None:
        logger.warning("Ignoring malformed egress allow entry %r", raw)
    return entry


def _allow_entries() -> List[Dict[str, Any]]:
    """Operator allow-list: env EGRESS_ALLOW + durable JSON file (merged).

    The file is re-read when its mtime changes, so an operator edit takes
    effect without a restart; env is parsed per call (cheap).
    """
    env_text = str(_cfg("EGRESS_ALLOW", "") or "")
    env_entries = parse_allow_entries(env_text)
    env_raw = {e.get("raw") for e in env_entries}

    file_path = Path(_cfg("ROUTER_EGRESS_FILE", "") or "")
    mtime = _file_mtime(file_path)
    with _state_lock:
        st = _state
        cached = st.get("allow_file")
        if cached and cached[0] == file_path and cached[1] == mtime:
            file_entries = cached[2]
        else:
            file_entries = _read_allow_file(file_path)
            st["allow_file"] = (file_path, mtime, file_entries)
    # Env wins on a duplicate raw entry; dedupe preserving order.
    merged = list(env_entries)
    seen = set(env_raw)
    for entry in file_entries:
        if entry.get("raw") not in seen:
            merged.append(entry)
            seen.add(entry.get("raw"))
    return merged


def reset() -> None:
    """Drop cached state (used by tests between scenarios)."""
    with _state_lock:
        _state.clear()


# ── classification of a destination URL ─────────────────────────────────────


def classify_url(base_url: str) -> Dict[str, Any]:
    """Is the router allowed to dial ``base_url``?

    Returns ``{allowed, reason, host, port}``. This is the single check every
    outbound site calls; loopback is allowed with no I/O.
    """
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


class EgressRefusedError(Exception):
    """Raised when a forward/probe target is not egress-allowable.

    Carries the destination and reason so the request path can turn it into a
    clean, user-visible 403 without guessing.
    """

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"egress refused: {url} — {reason}")
        self.url = url
        self.reason = reason


def require_allowed(base_url: str, component: str = "unknown") -> None:
    """Refuse (raise ``EgressRefusedError``) unless the target is dialable.

    Records the refusal on the audit chain + egress feed first, then raises —
    recording is best-effort and never raises into the request path.
    """
    decision = classify_url(base_url)
    if decision["allowed"]:
        return
    record_refused(
        target=base_url,
        reason=decision["reason"],
        component=component,
        host=decision["host"],
        port=decision["port"],
    )
    raise EgressRefusedError(base_url, decision["reason"])


# ── recording ───────────────────────────────────────────────────────────────


def _now() -> str:
    return audit.datetime_now()


def record_event(event: Dict[str, Any]) -> None:
    """Append one egress observation: plain feed line + chained audit entry.

    Never raises: a full events file or a disabled ledger must not break the
    guard or the request path. ``event`` may carry ``action`` (``allowed`` /
    ``refused`` / ``observed``), ``target``, ``host``, ``port``, ``reason``,
    ``source`` (router/fieldline/watcher/…) and ``component`` (forward /
    grounding / probe / agent-bash / …).
    """
    ts = _now()
    # Default the source, then let the caller's event win, then stamp ts last
    # so an event can never override its own timestamp.
    row = {"source": event.get("source", "router"), **event}
    row["ts"] = ts

    # Plain JSONL feed (readable live feed for the /network page).
    try:
        path = events_file()
        if str(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
    except OSError as exc:
        logger.warning("Could not append egress event feed: %s", exc)

    # Tamper-evident copy on the immutable audit chain (kind `egress`).
    audit.append_audit(
        "egress",
        {
            "source": row.get("source", "router"),
            "action": row.get("action", "observed"),
            "component": row.get("component"),
            "target": row.get("target"),
            "host": row.get("host"),
            "port": row.get("port"),
            "reason": row.get("reason"),
        },
    )


def record_refused(
    target: str,
    reason: str,
    component: str = "unknown",
    host: Optional[str] = None,
    port: Optional[int] = None,
    source: str = "router",
) -> None:
    """Convenience: record a deterministic refusal (code-level block)."""
    record_event(
        {
            "source": source,
            "action": "refused",
            "component": component,
            "target": target,
            "host": host,
            "port": port,
            "reason": reason,
        }
    )


def record_observed(
    target: str,
    reason: str,
    component: str,
    host: Optional[str] = None,
    port: Optional[int] = None,
    source: str = "watcher",
) -> None:
    """Convenience: record an OS/watcher observation (no code-level block)."""
    record_event(
        {
            "source": source,
            "action": "observed",
            "component": component,
            "target": target,
            "host": host,
            "port": port,
            "reason": reason,
        }
    )


# ── reads (status + events feed) ────────────────────────────────────────────


def read_events(limit: int = 100) -> List[Dict[str, Any]]:
    """The last ``limit`` observations from the egress feed (newest first)."""
    path = events_file()
    if not str(path) or not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = [line for line in fh if line.strip()]
    except OSError as exc:
        logger.warning("Could not read egress feed %s: %s", path, exc)
        return []
    events: List[Dict[str, Any]] = []
    for line in lines[-max(1, limit) :]:
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(events))


def _count_refused_in_ledger() -> int:
    """Total ``egress`` refused entries across the whole WORM ledger."""
    count = 0
    from_seq = 0
    try:
        while True:
            page = audit.read_entries(from_seq, _EVENTS_READ_LIMIT)
            if not page:
                break
            for entry in page:
                if entry.get("kind") == "egress" and entry.get("action") == "refused":
                    count += 1
            if len(page) < _EVENTS_READ_LIMIT:
                break
            from_seq += _EVENTS_READ_LIMIT
    except Exception:  # noqa: BLE001 — status must not raise
        return -1
    return count


def status() -> Dict[str, Any]:
    """Live guard + monitor status for GET /router/egress/status."""
    entries = _allow_entries()
    file_path = Path(_cfg("ROUTER_EGRESS_FILE", "") or "")
    decision = classify_url(str(_cfg("OPAL_GROUNDING_URL", "")))
    recent = read_events(50)
    verify = {"ok": None, "entries": 0}
    try:
        verify = audit.verify()
    except Exception:  # noqa: BLE001 — status must not raise
        verify = {"ok": None, "entries": 0}
    return {
        "enabled": enabled(),
        "implicit_loopback": True,
        "allow_entries": entries,
        "allow_file": str(file_path),
        "public_always_refused": True,
        "events_total": _events_total(),
        "recent_events": recent,
        "refused_audit_entries": _count_refused_in_ledger(),
        "audit_verify": {
            "ok": verify.get("ok"),
            "entries": verify.get("entries"),
            "first_broken_seq": verify.get("first_broken_seq"),
        },
        "fieldline_grounding_url_allowed": decision["allowed"],
        "policy_note": (
            "Loopback and the allow-list entries above are the only dialable "
            "destinations; public addresses are always refused (air-gap)."
        ),
    }


def _events_total() -> int:
    path = events_file()
    if not str(path) or not path.exists():
        return 0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return -1
