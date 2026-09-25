"""
Immutable audit ledger for the model router.

Every LLM interaction the router forwards — chat-completion requests and their
streamed / non-streamed responses, embedding calls, and the automatic document
grounding that ran on a turn — is appended to a write-once (WORM) JSONL file
whose records form an **HMAC-SHA256 hash chain**: each entry carries a MAC
computed with a server-held secret over its own canonical JSON, plus the hash
of the entry before it (``prev_hash``). Editing a field, deleting a record,
splicing one in, or reordering any entry breaks the chain at a known sequence
number, and ``verify()`` replays the file and reports exactly where.

Design constraints:

* **Standard library only** (``hashlib``/``hmac``/``secrets``/``json``) — this
  box is air-gapped and cannot install packages.
* **The audit path must never fail or delay an LLM call.** ``append_audit()``
  swallows every error and logs a warning, exactly like the decisions-JSONL
  writer it sits beside. Audit is additive to the router's job, never a gate.
* **Content is never stored.** Entries carry metadata plus a SHA-256 of the
  payload they refer to (request messages, streamed response bytes), so an
  auditor can prove a record was not altered without the ledger itself holding
  secrets or large bodies.
* Canonical serialization is ``json.dumps(obj, sort_keys=True, separators=(
  ",", ":"), ensure_ascii=True)`` — byte-identical to the browser-side recorder
  (sorted keys + JS ``JSON.stringify``), so an exported ledger verifies with
  the same rules on either side.

Single-writer enforcement:

* Only one process may append to a ledger. ``_ensure_state()`` takes an
  exclusive advisory lock on ``<ledger>.lock`` for the process lifetime — a
  byte-range lock via ``msvcrt`` on Windows, ``fcntl.flock`` elsewhere. A
  second live writer is refused (loudly logged, ``append_audit`` becomes a
  no-op) instead of silently forking the chain. The OS releases the lock when
  its owner exits, so a lock left by a dead process needs no special handling:
  the next writer simply acquires it. The lock file also carries the last
  writer's PID and key fingerprint for operator diagnostics (the lock itself,
  not that file's contents, is the mutual exclusion).
* Before appending, the writer verifies the ledger tail's HMAC with its own
  configured key. If the tail does not verify (the ledger was written at least
  in part with a different key — a fork), the writer refuses rather than
  extend a divergent chain.

The default key and ledger live under ``~/.openhands/audit/`` (out of the repo
tree); tests and deployments override via ``config.ROUTER_AUDIT_FILE`` /
``ROUTER_AUDIT_KEY_FILE``.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger("router.audit")

# Fixed pre-image for the genesis entry (seq 0), so the first link is anchored
# to a constant rather than to an arbitrary "0".
GENESIS_PREIMAGE = b"AGNI-AUDIT-GENESIS-v1"

# Ledger format version stamp, carried on every entry.
LEDGER_VERSION = 1

_state: Dict[str, Any] = {}
_state_lock = threading.Lock()

# Exclusive advisory-lock fds held for this process's lifetime, keyed by lock
# path. Kept OUTSIDE _state so reset() (tests) never releases them; the OS
# closes the handle on process exit, which is what frees the lock.
_held_lock_fds: Dict[str, int] = {}


def canonical(obj: Any) -> str:
    """Deterministic JSON string (sorted keys, compact, ASCII-escaped).

    Byte-identical across Python and the browser recorder, so a ledger written
    on either side verifies with the same function.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_bytes(obj: Any) -> bytes:
    return canonical(obj).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def genesis_prev_hash() -> str:
    return sha256_hex(GENESIS_PREIMAGE)


def constant_time_eq(a: str, b: str) -> bool:
    """Compare two secrets in constant time (for ingest-key checks)."""
    try:
        return hmac.compare_digest(str(a or ""), str(b or ""))
    except TypeError:  # pragma: no cover - defensive
        return False


def new_digest():
    """Fresh SHA-256 hasher for teeing streamed bytes without buffering them."""
    return hashlib.sha256()


def _mac(key: bytes, body: Dict[str, Any]) -> str:
    """HMAC-SHA256 of the canonical entry body (no ``hmac`` key yet)."""
    return hmac.new(key, canonical_bytes(body), hashlib.sha256).hexdigest()


def _record_hash(record: Dict[str, Any]) -> str:
    """SHA-256 of the stored record (``hmac`` included) — the ``prev_hash`` link."""
    return sha256_hex(canonical_bytes(record))


def _read_records(path: str) -> Iterator[Dict[str, Any]]:
    """Yield parsed entries from a ledger file, in order.

    A malformed line raises; callers decide how to treat it (``verify`` reports
    it as a break at that position).
    """
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            yield json.loads(line)


def _load_or_create_key(key_path: str) -> bytes:
    """Return the 32-byte HMAC key, creating it (restrictively) on first run."""
    path = Path(key_path)
    if path.exists():
        try:
            return path.read_bytes()
        except OSError as exc:  # pragma: no cover - filesystem edge
            logger.warning("Could not read audit key %s: %s", key_path, exc)
            return b""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        path.write_bytes(key)
        try:
            os.chmod(path, 0o600)  # noqa: PTH101 - best-effort, Windows ignores
        except OSError:
            pass
        logger.info("Created audit HMAC key at %s", key_path)
        return key
    except OSError as exc:
        logger.warning("Could not create audit key %s: %s", key_path, exc)
        return b""


def _lock_region(fd: int) -> None:
    """Acquire an exclusive advisory lock on the lock file (non-blocking).

    Windows: ``msvcrt.locking`` locks a one-byte range at the current
    position. POSIX: ``fcntl.flock`` locks the whole file. Both are released
    by the OS when the owning process exits, so a stale lock (dead writer)
    needs no detection — it simply disappears. Raises ``OSError`` when the
    region is already locked by a live holder.
    """
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _acquire_writer_lock(file_path: str, key_fp: str) -> Tuple[bool, Optional[str]]:
    """Take the exclusive per-process writer lock for a ledger.

    Returns ``(True, None)`` when this process holds it (already held, or just
    acquired); ``(False, reason)`` when another live writer holds it or the
    file cannot be opened. The lock file is ``<ledger>.lock`` and is stamped
    with this writer's PID, timestamp, and key fingerprint purely as a
    diagnostic for operators — the OS advisory lock is the actual mutual
    exclusion, and it cannot outlive its holder.
    """
    lock_path = file_path + ".lock"
    if lock_path in _held_lock_fds:
        return True, None
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"pid": os.getpid(), "created_ts": datetime_now(), "key_fp": key_fp},
        sort_keys=True,
    ).encode("utf-8")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    except OSError as exc:
        return False, f"could not open lock file {lock_path}: {exc}"
    try:
        _lock_region(fd)
    except OSError as exc:
        os.close(fd)
        return False, (
            f"another audit writer holds {lock_path} (lock denied: {exc}); "
            "refusing to append in parallel - stop the other process, then "
            "restart this one"
        )
    # The lock is ours. Stamp the file (best-effort: the metadata must never
    # turn a lock holder into a refuser).
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        os.fsync(fd)
    except OSError:
        pass
    _held_lock_fds[lock_path] = fd
    return True, None


def _release_writer_lock(file_path: str) -> None:
    """Release this process's writer lock on ``file_path``, if it holds one.

    A *refused* writer can still be the lock holder: the key-pinning refusal
    fires after ``_acquire_writer_lock`` has already succeeded. Leaving the
    descriptor open kept the advisory lock for the rest of the process's life,
    so a second process holding the *correct* key was refused in turn and had
    to wait for the refused one to be stopped — the trap hit during key
    rotation.

    Closing the descriptor is what releases it: ``msvcrt.locking`` and
    ``fcntl.flock`` both drop their locks when the owning fd is closed.
    """
    fd = _held_lock_fds.pop(file_path + ".lock", None)
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _refuse(reason: str, file_path: str = "", key_path: str = "") -> bool:
    """Record a single-writer refusal in state and return False for callers.

    Logged loudly once (state remembers it thereafter), never raised — the
    audit path must not break a request. ``_state["refused_reason"]`` is the
    surface for status endpoints and the startup log.
    """
    refused = "refusing to append to the audit ledger: " + reason
    logger.error("AUDIT SINGLE-WRITER VIOLATION: %s", refused)
    # Never keep the ledger locked while refusing to use it.
    if file_path:
        _release_writer_lock(file_path)
    st = _state
    st.clear()
    st.update(
        file_path=file_path,
        key_path=key_path,
        refused_reason=refused,
    )
    return False


def _ensure_state() -> bool:
    """(Re)initialise the cached ledger position from config.

    Returns False when auditing is disabled, its key/file are unusable, or the
    single-writer rules refuse (a live foreign writer holds the lock, or the
    existing ledger's tail does not verify with the configured key), in which
    case ``append_audit`` is a no-op and the reason is recorded in state.
    Config is read on every call so tests can monkeypatch it; the cache is
    keyed on the file paths so a path change rebuilds state.
    """
    from . import config  # late import: avoids a cycle and re-reads config

    if not getattr(config, "ROUTER_AUDIT_ENABLED", True):
        return False
    file_path = str(getattr(config, "ROUTER_AUDIT_FILE", "") or "")
    key_path = str(getattr(config, "ROUTER_AUDIT_KEY_FILE", "") or "")
    if not file_path or not key_path:
        return False

    with _state_lock:
        st = _state
        same_target = (
            st.get("file_path") == file_path and st.get("key_path") == key_path
        )
        if same_target and st.get("refused_reason"):
            return False  # remembered refusal; stays refused until a restart
        if (
            same_target
            and "key" in st
            and st.get("lock_held")
            and st.get("lock_path") == file_path + ".lock"
        ):
            return True
        key = _load_or_create_key(key_path)
        if not key:
            return False
        key_fp = sha256_hex(key)
        lock_path = file_path + ".lock"
        # Take the writer lock before touching the ledger, so a second process
        # that shares the key still cannot append in parallel.
        held, reason = _acquire_writer_lock(file_path, key_fp)
        if not held:
            return _refuse(reason, file_path, key_path)
        # Derive the tail (prev hash + last seq) from whatever is already on
        # disk, so a restart continues the chain instead of forking it.
        prev_hash = genesis_prev_hash()
        last_seq = -1
        tail_record: Optional[Dict[str, Any]] = None
        try:
            if Path(file_path).exists():
                for record in _read_records(file_path):
                    last_seq = int(record.get("seq", -1))
                    prev_hash = _record_hash(record)
                    tail_record = record
        except (OSError, ValueError) as exc:
            logger.warning("Audit ledger %s unreadable: %s", file_path, exc)
            return False

        # Key pinning: a writer may only extend a chain whose tail verifies
        # with the configured key. A tail that fails with our key means the
        # ledger was appended to (at least in part) by a process holding a
        # different key — the 2026-09-10 fork shape. Refuse, loudly.
        if tail_record is not None:
            body = {k: v for k, v in tail_record.items() if k != "hmac"}
            if not constant_time_eq(
                str(tail_record.get("hmac") or ""), _mac(key, body)
            ):
                return _refuse(
                    f"audit ledger {file_path} tail (seq {tail_record.get('seq')}) "
                    "does not verify with the configured key - the chain was "
                    "written at least in part by a different writer (fork). "
                    "Point ROUTER_AUDIT_KEY_FILE at the key that wrote it, or "
                    "rebuild the ledger, then restart.",
                    file_path,
                    key_path,
                )

        st.clear()
        st.update(
            key=key,
            key_fp=key_fp,
            file_path=file_path,
            key_path=key_path,
            prev_hash=prev_hash,
            last_seq=last_seq,
            lock_held=True,
            lock_path=lock_path,
        )
        return True


def reset() -> None:
    """Drop cached state (used by tests between scenarios)."""
    with _state_lock:
        _state.clear()


def writer_status() -> Dict[str, Any]:
    """Report whether this process is the ledger's writer right now.

    Runs ``_ensure_state()``, so it is also the moment a startup log can
    surface a single-writer conflict. Returns ``{ok, status, ...}`` where
    ``status`` is one of ``"ok"``, ``"refused"``, ``"disabled"``, or
    ``"unavailable"``; a refused writer carries the reason.
    """
    from . import config  # late import, same as _ensure_state

    enabled = getattr(config, "ROUTER_AUDIT_ENABLED", True)
    file_path = str(getattr(config, "ROUTER_AUDIT_FILE", "") or "")
    key_path = str(getattr(config, "ROUTER_AUDIT_KEY_FILE", "") or "")
    if not enabled:
        return {"ok": False, "status": "disabled"}
    if not file_path or not key_path:
        return {"ok": False, "status": "unavailable", "reason": "audit file/key not configured"}

    if _ensure_state():
        st = _state
        return {
            "ok": True,
            "status": "ok",
            "lock_path": st.get("lock_path"),
            "pid": os.getpid(),
            "last_seq": st.get("last_seq"),
            "key_fp": st.get("key_fp"),
        }
    st = _state
    if st.get("refused_reason"):
        return {"ok": False, "status": "refused", "reason": st["refused_reason"]}
    return {"ok": False, "status": "unavailable", "reason": "audit key unusable"}


def _now() -> str:
    return datetime_now()


def datetime_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_audit(
    kind: str,
    fields: Optional[Dict[str, Any]] = None,
    *,
    source: str = "router",
    conversation_id: Optional[str] = None,
    ts: Optional[str] = None,
) -> Optional[int]:
    """Append one chained entry. Returns its ``seq`` or ``None`` on failure.

    Never raises: any error (disabled, missing key, disk trouble) is logged and
    the request path proceeds untouched.
    """
    try:
        if not _ensure_state():
            return None
        body: Dict[str, Any] = {
            "v": LEDGER_VERSION,
            "ts": ts or _now(),
            "source": source,
            "kind": kind,
            "conversation_id": conversation_id,
        }
        if fields:
            # Fields is the kind-specific payload; a ``sha256`` content hash is
            # passed by callers when they hashed a referent payload.
            for key, value in fields.items():
                body[key] = value

        with _state_lock:
            if not _state:
                return None
            seq = _state["last_seq"] + 1
            body["seq"] = seq
            body["prev_hash"] = _state["prev_hash"]
            mac = _mac(_state["key"], body)
            body["hmac"] = mac
            record = body
            try:
                with open(_state["file_path"], "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    fh.flush()
            except OSError as exc:
                logger.warning("Could not append audit record: %s", exc)
                return None
            _state["last_seq"] = seq
            _state["prev_hash"] = _record_hash(record)
            return seq
    except Exception as exc:  # noqa: BLE001 - audit must never break the router
        logger.warning("Audit append failed: %s", exc)
        return None


def verify(expected_tail_seq: Optional[int] = None) -> Dict[str, Any]:
    """Replay the ledger from disk and check the whole chain.

    Returns ``{ok, entries, first_broken_seq, first_broken_reason, tail_seq,
    tail_hmac, tail_hash, seal_seq, complete}``. ``first_broken_seq`` is
    ``None`` when the chain verifies.

    **``ok`` is an integrity claim, not a completeness claim.** A chain that
    verifies proves no entry was altered and none was removed from the middle -
    every remaining ``prev_hash`` link still matches. It cannot prove that
    nothing was removed from the *end*: a truncated chain is still a perfectly
    valid chain, because every link it still has matches. Detecting truncation
    needs a value held *outside* the ledger. Pass the seq of the newest seal
    you recorded elsewhere as ``expected_tail_seq`` and ``complete`` reports
    whether the chain still reaches it. ``seal_seq`` names the newest seal
    still present — where the operator's last checkpoint was. Without
    ``expected_tail_seq``, ``complete`` is ``None`` (unknown) and is never
    reported as ``True``.
    """
    from . import config

    enabled = getattr(config, "ROUTER_AUDIT_ENABLED", True)
    file_path = str(getattr(config, "ROUTER_AUDIT_FILE", "") or "")
    key_path = str(getattr(config, "ROUTER_AUDIT_KEY_FILE", "") or "")
    if not enabled or not file_path:
        return {"ok": False, "error": "audit_disabled", "entries": 0}
    if not Path(file_path).exists():
        return {"ok": False, "error": "ledger_missing", "entries": 0}
    key = _load_or_create_key(key_path)
    if not key:
        return {"ok": False, "error": "key_unavailable", "entries": 0}

    entries = 0
    prev_hash = genesis_prev_hash()
    tail: Optional[Dict[str, Any]] = None
    broken_seq: Optional[int] = None
    broken_reason: Optional[str] = None
    seal_seq: Optional[int] = None
    try:
        for record in _read_records(file_path):
            seq = record.get("seq")
            entries += 1
            if record.get("kind") == "seal" and seq is not None:
                seal_seq = int(seq)
            if broken_seq is None:
                if record.get("prev_hash") != prev_hash:
                    broken_seq = seq
                    broken_reason = (
                        f"prev_hash mismatch (stored {record.get('prev_hash')!r}, "
                        f"expected {prev_hash!r})"
                    )
                else:
                    body = {k: v for k, v in record.items() if k != "hmac"}
                    expected_mac = _mac(key, body)
                    if record.get("hmac") != expected_mac:
                        broken_seq = seq
                        broken_reason = "HMAC mismatch"
                    else:
                        # The genesis entry's prev is checked directly on this
                        # first pass, because prev_hash starts as the fixed
                        # pre-image. Nothing further is needed for it.
                        pass
            prev_hash = _record_hash(record)
            tail = record
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "error": "ledger_unreadable",
            "entries": entries,
            "detail": str(exc),
        }

    if tail is None:
        return {
            "ok": True,
            "entries": 0,
            "first_broken_seq": None,
            "first_broken_reason": None,
            "tail_seq": None,
            "tail_hmac": None,
            "tail_hash": genesis_prev_hash(),
            "seal_seq": None,
            "complete": None,
        }

    # The genesis check is deliberately NOT repeated here. The walk above
    # already compares the first record's prev_hash against the fixed
    # pre-image, because prev_hash starts as that pre-image. A branch used to
    # sit here doing it again; it could never fire, since it required
    # broken_seq to be None - i.e. that very check to have passed.
    complete: Optional[bool] = None
    if expected_tail_seq is not None:
        complete = int(tail.get("seq") or 0) >= int(expected_tail_seq)

    return {
        "ok": broken_seq is None,
        "entries": entries,
        "first_broken_seq": broken_seq,
        "first_broken_reason": broken_reason,
        "tail_seq": tail.get("seq"),
        "tail_hmac": tail.get("hmac"),
        "tail_hash": _record_hash(tail),
        "seal_seq": seal_seq,
        "complete": complete,
    }


def read_entries(from_seq: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
    """Read a sequential window of entries from the ledger file (read-only)."""
    from . import config

    file_path = str(getattr(config, "ROUTER_AUDIT_FILE", "") or "")
    if not file_path or not Path(file_path).exists():
        return []
    to_seq = from_seq + max(limit, 0)
    out: List[Dict[str, Any]] = []
    try:
        for record in _read_records(file_path):
            seq = int(record.get("seq", -1))
            if seq < from_seq:
                continue
            if seq >= to_seq:
                break
            out.append(record)
    except (OSError, ValueError):
        return out
    return out


def seal(note: Optional[str] = None) -> Optional[int]:
    """Write an operator checkpoint entry (seal) at the current chain tail."""
    info = verify()
    return append_audit(
        "seal",
        {
            "note": note or "operator seal",
            "tail_seq": info.get("tail_seq"),
            "tail_hash": info.get("tail_hash"),
            "entries": info.get("entries"),
        },
    )


def hashing_enabled() -> bool:
    """Whether an append would succeed right now (for UI status)."""
    return _ensure_state()
