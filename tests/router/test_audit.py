"""
Tests for the router immutable audit ledger (router/audit.py) and its
compliance reports (router/audit_reports.py).

All tests are offline and self-contained: the ledger file and HMAC key are
pointed at a pytest ``tmp_path`` via monkeypatched ``config`` attributes, so
the real ``~/.openhands/audit/`` ledger is never touched. Plain-sync
(``pytestmark = []``), mirroring test_grounding.py.
"""

import json

import pytest

from router import audit, audit_reports, config

pytestmark = []


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Point the audit config at a throwaway tmp dir and reset the cache."""
    monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
    monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
    monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", None)
    audit.reset()
    return tmp_path


def _rewrite(path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _read_all(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _append_n(n, kind="llm_request"):
    seqs = []
    for i in range(n):
        seq = audit.append_audit(kind, {"operation": "chat", "model": f"m-{i}"})
        assert seq is not None
        seqs.append(seq)
    return seqs


class TestVerifyIsIntegrityNotCompleteness:
    """A5: a verifying chain proves nothing was altered — not that nothing was
    removed from the end. Detecting truncation needs a value held outside the
    ledger, because a truncated chain is still a valid chain.
    """

    def test_a_truncated_chain_still_verifies(self, ledger):
        # The honest limit, written down as a test rather than a claim.
        _append_n(5)
        assert audit.verify()["ok"] is True

        records = _read_all(config.ROUTER_AUDIT_FILE)
        _rewrite(config.ROUTER_AUDIT_FILE, records[:3])

        info = audit.verify()
        assert info["ok"] is True  # every remaining link still matches
        assert info["entries"] == 3
        assert info["complete"] is None  # so completeness cannot be claimed

    def test_expected_tail_seq_proves_truncation(self, ledger):
        _append_n(5)
        # The operator records the tail outside the ledger (the weekly seal).
        recorded_tail = audit.verify()["tail_seq"]
        assert recorded_tail == 4
        assert audit.verify(expected_tail_seq=recorded_tail)["complete"] is True

        records = _read_all(config.ROUTER_AUDIT_FILE)
        _rewrite(config.ROUTER_AUDIT_FILE, records[:3])  # drop seq 3 and 4

        info = audit.verify(expected_tail_seq=recorded_tail)
        # Integrity is intact; only the externally held value exposes the cut.
        assert info["ok"] is True
        assert info["tail_seq"] == 2
        assert info["complete"] is False

    def test_complete_is_never_true_without_an_expected_tail(self, ledger):
        _append_n(3)
        assert audit.verify()["complete"] is None

    def test_seal_seq_names_the_newest_remaining_seal(self, ledger):
        _append_n(2)
        assert audit.verify()["seal_seq"] is None
        assert audit.seal("weekly") == 2
        assert audit.verify()["seal_seq"] == 2

        # Losing the seal is itself the signal that the checkpoint is gone.
        records = _read_all(config.ROUTER_AUDIT_FILE)
        _rewrite(config.ROUTER_AUDIT_FILE, records[:2])
        assert audit.verify()["seal_seq"] is None

    def test_genesis_tampering_is_still_detected(self, ledger):
        # The branch removed from verify() was dead code; the walk must still
        # catch a genesis entry that no longer chains from the pre-image.
        _append_n(3)
        records = _read_all(config.ROUTER_AUDIT_FILE)
        records[0]["prev_hash"] = "0" * 64
        _rewrite(config.ROUTER_AUDIT_FILE, records)

        info = audit.verify()
        assert info["ok"] is False
        assert info["first_broken_seq"] == 0
        assert "prev_hash mismatch" in info["first_broken_reason"]


class TestChain:
    def test_genesis_seqs_from_zero(self, ledger):
        seq = audit.append_audit("seal", {"note": "first"})
        assert seq == 0
        info = audit.verify()
        assert info["ok"] is True
        assert info["entries"] == 1
        assert info["tail_seq"] == 0
        assert info["first_broken_seq"] is None

    def test_chain_verifies_after_many_appends(self, ledger):
        _append_n(5)
        _append_n(2, kind="llm_response")
        info = audit.verify()
        assert info["ok"] is True
        assert info["entries"] == 7
        assert info["tail_seq"] == 6

    def test_each_record_binds_previous(self, ledger):
        _append_n(3)
        records = audit.read_entries(0, 10)
        assert len(records) == 3
        for i in range(1, len(records)):
            assert records[i]["prev_hash"] == audit._record_hash(records[i - 1])
        assert records[0]["prev_hash"] == audit.genesis_prev_hash()

    def test_tampered_middle_record_detected(self, ledger):
        _append_n(4)
        records = _read_all(config.ROUTER_AUDIT_FILE)
        # Alter the *stored content* of record seq 1 (keep it valid JSON).
        records[1] = {**records[1], "operation": "MUTATED"}
        _rewrite(config.ROUTER_AUDIT_FILE, records)
        info = audit.verify()
        assert info["ok"] is False
        assert info["first_broken_seq"] == 1

    def test_deleted_middle_record_detected(self, ledger):
        _append_n(4)
        records = _read_all(config.ROUTER_AUDIT_FILE)
        _rewrite(config.ROUTER_AUDIT_FILE, [records[0], records[2], records[3]])
        info = audit.verify()
        assert info["ok"] is False
        assert info["first_broken_seq"] == 2

    def test_restart_continues_same_chain(self, ledger):
        _append_n(2)
        audit.reset()  # simulate a process restart — cache dropped
        seq = audit.append_audit("seal", {"note": "after restart"})
        assert seq == 2
        info = audit.verify()
        assert info["ok"] is True
        assert info["entries"] == 3

    def test_disabled_audit_is_a_silent_noop(self, ledger, monkeypatch):
        monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", False)
        assert audit.append_audit("llm_request", {"operation": "chat"}) is None
        assert not config.ROUTER_AUDIT_FILE.exists()

    def test_canonical_is_deterministic_and_key_sorted(self):
        a = {"b": 2, "a": [1, {"z": "z", "y": "y"}], "s": "héllo \U0001F600"}
        assert audit.canonical(a) == audit.canonical(dict(a))
        assert (
            audit.canonical({"b": 2, "a": 1})
            == audit.canonical({"a": 1, "b": 2})
        )
        # ASCII-escaped (matches JSON.stringify on the browser side).
        assert "\\u00e9" in audit.canonical(a)

    def test_seal_records_tail(self, ledger):
        _append_n(2)
        seq = audit.seal(note="audit run #1")
        assert seq == 2
        entries = audit.read_entries(0, 10)
        assert entries[-1]["kind"] == "seal"
        assert entries[-1]["note"] == "audit run #1"
        assert audit.verify()["ok"] is True

    def test_constant_time_eq(self):
        assert audit.constant_time_eq("abc", "abc") is True
        assert audit.constant_time_eq("abc", "abd") is False
        assert audit.constant_time_eq(None, "abc") is False


class TestReports:
    def _seed(self, ledger):
        _append_n(3)  # llm_request chat turns
        audit.append_audit(
            "llm_request",
            {
                "operation": "chat",
                "category": "general",
                "model": "local/qwen",
                "grounding": {
                    "triggered": True,
                    "retrieved": 2,
                    "documents": [
                        {"title": "Hybrid Search Notes", "score": 0.91},
                        {"title": "Hybrid Search Notes", "score": 0.82},
                    ],
                },
            },
        )
        audit.append_audit("llm_response", {"operation": "chat", "bytes": 100})

    def test_report_counts_and_integrity(self, ledger):
        self._seed(ledger)
        report = audit_reports.router_report("cmmc")
        assert report["integrity"]["ok"] is True
        assert report["counts"]["entries"] == 5
        assert report["counts"]["grounding"]["grounded_turns"] == 1
        assert report["counts"]["grounding"]["docs_retrieved"] == 2
        assert report["counts"]["grounding"]["distinct_documents"] == 1
        ids = {c["id"] for c in report["control_refs"]}
        assert "AU.2.041" in ids and "AU.2.042" in ids
        assert report["ledger"] == "router"

    def test_all_frames_have_controls(self, ledger):
        for frame in ("cmmc", "itar", "iso27001"):
            report = audit_reports.router_report(frame)
            assert report["standard"] == frame
            assert report["control_refs"]
            assert all(c["status"] in ("covered", "partial") for c in report["control_refs"])

    def test_unknown_frame_raises(self, ledger):
        with pytest.raises(ValueError):
            audit_reports.router_report("not-a-frame")

    def test_build_report_is_pure(self):
        records = [
            {"seq": 0, "ts": "2026-01-01T00:00:00+00:00", "kind": "llm_request",
             "category": "general", "operation": "chat"},
            {"seq": 1, "ts": "2026-01-01T00:00:01+00:00", "kind": "seal",
             "category": None},
        ]
        report = audit_reports.build_report(records, "iso27001")
        assert report["counts"]["by_kind"] == {"llm_request": 1, "seal": 1}
        assert report["window"]["from_ts"] == "2026-01-01T00:00:00+00:00"
        assert report["counts"]["entries"] == 2
