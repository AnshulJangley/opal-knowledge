"""
Tests for the audit ledger's single-writer enforcement (router/audit.py).

The audit ledger is append-only and one process may write it: the router.
These tests cover the enforcement added with it —

* a second live writer is refused (the OS advisory lock on ``<ledger>.lock``
  cannot be taken by a concurrent holder — no parallel append),
* a lock left behind by a dead process is taken over without any special
  handling (the OS releases the lock when its owner exits),
* a ledger whose tail no longer verifies with the configured key (a fork,
  exactly the 2026-09-10 incident) refuses to append,
* the normal single-writer append path is byte-for-byte unchanged and still
  verifies, and a same-process state reset re-confirms its own lock.

All tests are offline and self-contained (monkeypatched config + pytest
``tmp_path``), mirroring test_audit.py: the real ``~/.openhands/audit/``
ledger and key are never touched. Plain-sync (``pytestmark = []``).
"""

import json
import os
import secrets
import subprocess
import sys

import pytest

from router import audit, config

pytestmark = []

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Point the audit config at a throwaway tmp dir and reset the cache."""
    monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
    monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
    monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", None)
    audit.reset()
    return tmp_path


# Script run in a real child process: acquires the lock (and creates the key /
# ledger) as its own writer, appends one entry, then exits — leaving an
# OS-released lock behind.
_HOLDER = r"""
import os, sys
sys.path.insert(0, {repo!r})
os.environ["ROUTER_AUDIT_FILE"] = {ledger!r}
os.environ["ROUTER_AUDIT_KEY_FILE"] = {key!r}
from router import audit
assert audit.append_audit("hold", {{"n": 0}}) == 0
assert audit.writer_status()["status"] == "ok"
"""


def _read_all(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class TestSingleWriterRefusal:
    def test_a_refused_writer_releases_the_lock(self, ledger, monkeypatch):
        # A4: the key-pinning refusal fires *after* the lock is taken, so a
        # refused writer used to keep the ledger locked for the rest of its
        # process life — a correctly-keyed writer was then refused in turn,
        # which is the trap the operator hit during key rotation.
        assert audit.append_audit("test", {"n": 1}) == 0
        ledger_file = str(config.ROUTER_AUDIT_FILE)
        lock_path = ledger_file + ".lock"
        assert lock_path in audit._held_lock_fds, "precondition: we hold the lock"

        # A second instance boots with its own key — the fork shape. Reset
        # only the cached position, so the lock fd is still remembered.
        other_key = ledger / "other.key"
        other_key.write_bytes(secrets.token_bytes(32))
        monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", str(other_key))
        audit.reset()

        assert audit.append_audit("test", {"n": 2}) is None
        assert audit._state.get("refused_reason")

        # Refusing must not leave this process holding the ledger.
        assert lock_path not in audit._held_lock_fds
        held, reason = audit._acquire_writer_lock(ledger_file, "other-fp")
        assert held is True, reason
        audit._release_writer_lock(ledger_file)  # tidy up this test's fd

    def test_second_live_writer_is_refused(self, ledger, caplog):
        # Writer A appends normally: it holds the OS lock on <ledger>.lock.
        assert audit.append_audit("test", {"n": 1}) == 0
        # Simulate a second writer that does not know the lock is held:
        # forget both the cached state and the remembered lock fd, then
        # attempt a fresh acquisition — the OS lock still refuses it.
        audit.reset()
        audit._held_lock_fds.clear()

        with caplog.at_level("ERROR", logger="router.audit"):
            assert audit.append_audit("test", {"n": 2}) is None

        # Refused loudly and surfaced via state.
        assert "AUDIT SINGLE-WRITER VIOLATION" in caplog.text
        st = audit._state
        assert st.get("refused_reason")
        assert "another audit writer holds" in st["refused_reason"]
        # The ledger was not extended, and the refusal is remembered.
        assert [r["seq"] for r in audit.read_entries()] == [0]
        assert audit.hashing_enabled() is False
        assert audit.writer_status()["status"] == "refused"

    def test_key_mismatch_on_existing_ledger_refuses_fork(self, ledger, monkeypatch):
        # Writer A writes a valid chain with its key.
        assert audit.append_audit("test", {"n": 1}) == 0
        assert audit.append_audit("test", {"n": 2}) == 1
        audit.reset()
        # A second instance boots with its own fresh key — the 2026-09-10
        # fork shape. Its tail can never verify with the configured key.
        other_key = ledger / "other.key"
        other_key.write_bytes(secrets.token_bytes(32))
        monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", str(other_key))

        assert audit.append_audit("test", {"n": 3}) is None
        st = audit._state
        assert st.get("refused_reason")
        assert "does not verify with the configured key" in st["refused_reason"]
        # The divergent writer did not touch the chain.
        assert len(audit.read_entries()) == 2
        assert audit.writer_status()["status"] == "refused"


class TestStaleLockTakeover:
    def test_stale_lock_taken_over_after_holder_exits(self, ledger):
        ledger_path = str(ledger / "ledger.jsonl")
        key_path = str(ledger / "ledger.key")
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                _HOLDER.format(repo=REPO, ledger=ledger_path, key=key_path),
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, f"holder crashed: {proc.stderr[-500:]}"
        assert [r["seq"] for r in audit.read_entries()] == [0], "holder's entry missing"

        # The holder has exited, so the OS has released its lock. The new
        # writer simply acquires it and continues the chain — no staleness
        # bookkeeping required.
        assert audit.append_audit("test", {"n": 1}) == 1
        report = audit.verify()
        assert report["ok"] is True
        assert report["entries"] == 2
        assert audit.writer_status()["status"] == "ok"


class TestSingleWriterNormalPath:
    def test_single_writer_append_still_verifies(self, ledger):
        assert audit.append_audit("test", {"n": 1}) == 0
        assert audit.append_audit("test", {"n": 2}) == 1
        report = audit.verify()
        assert report["ok"] is True
        assert report["entries"] == 2
        assert [r["seq"] for r in audit.read_entries()] == [0, 1]
        # Ledger file is exactly the two chained records, unchanged in shape.
        lines = (ledger / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert all(r.get("hmac") and r.get("prev_hash") for r in _read_all(ledger / "ledger.jsonl"))
        # The writer lock is held by this process and reported as ok.
        status = audit.writer_status()
        assert status["status"] == "ok"
        assert status["pid"] == os.getpid()
        assert status["last_seq"] == 1

    def test_same_process_reacquires_its_own_lock_after_reset(self, ledger):
        # reset() clears the cache (tests only); the OS lock this process
        # holds is remembered separately and must be re-confirmed, not
        # treated as a foreign writer.
        assert audit.append_audit("test", {"n": 1}) == 0
        audit.reset()
        assert audit.append_audit("test", {"n": 2}) == 1
        assert audit.verify()["ok"] is True
        assert audit.writer_status()["status"] == "ok"

    def test_refusal_never_raises(self, ledger):
        # Even when the lock is held by another writer, append_audit returns
        # None instead of raising.
        assert audit.append_audit("test", {"n": 1}) == 0
        audit.reset()
        audit._held_lock_fds.clear()
        for _ in range(3):  # repeated refused appends are safe no-ops
            assert audit.append_audit("test", {"n": 2}) is None
