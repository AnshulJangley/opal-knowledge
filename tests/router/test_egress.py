"""
Tests for the router outbound egress guard (router/egress.py) and the shared
classifier it builds on (agent/netscope.egress_*).

All tests are offline and self-contained: the allow-list file, egress events
feed and audit ledger/key are pointed at a pytest ``tmp_path`` via
monkeypatched ``config`` attributes, so the real ``~/.openhands/egress/`` and
``~/.openhands/audit/`` stores are never touched. Targets are literal IPs /
``localhost`` so nothing ever resolves over DNS. Plain-sync (``pytestmark =
[]``), mirroring test_grounding.py / test_audit.py.
"""

import json

import pytest

from agent import netscope
from router import audit, audit_reports, config, connections, egress

pytestmark = []


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Point egress + audit config at a throwaway tmp dir and reset caches."""
    monkeypatch.setattr(config, "ROUTER_EGRESS_ENABLED", True)
    monkeypatch.setattr(config, "EGRESS_ALLOW", "")
    monkeypatch.setattr(config, "ROUTER_EGRESS_FILE", tmp_path / "allow.json")
    monkeypatch.setattr(config, "ROUTER_EGRESS_EVENTS_FILE", tmp_path / "egress.jsonl")
    monkeypatch.setattr(config, "OPAL_GROUNDING_URL", "http://127.0.0.1:8058/search/hybrid")
    monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
    monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
    monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", None)
    audit.reset()
    egress.reset()
    netscope.reset_egress_cache()
    return tmp_path


def _set_allow(env, raw: str) -> None:
    config.EGRESS_ALLOW = raw
    egress.reset()  # drop the allow-file cache (env is parsed per call)


def _write_allow_file(env, entries) -> None:
    (env / "allow.json").write_text(
        json.dumps({"entries": entries}), encoding="utf-8"
    )
    egress.reset()


def _events(env):
    path = env / "egress.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestLoopbackImplicit:
    def test_literal_loopback_allowed(self, env):
        for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"):
            decision = egress.classify_url(url)
            assert decision["allowed"] is True, url
            assert decision["reason"].startswith("loopback"), decision

    def test_no_dial_happens_and_no_event_for_allowed(self, env):
        assert egress.classify_url("http://127.0.0.1:8058/search/hybrid")["allowed"]
        assert _events(env) == []

    def test_fieldline_default_grounding_url_allowed(self, env):
        assert egress.classify_url(config.OPAL_GROUNDING_URL)["allowed"] is True


class TestPublicAlwaysRefused:
    def test_public_refused_even_when_allow_listed(self, env):
        _set_allow(env, "8.8.8.8,203.0.113.5")
        for url in ("http://8.8.8.8:443", "http://203.0.113.5:80"):
            decision = egress.classify_url(url)
            assert decision["allowed"] is False, url
            assert "public" in decision["reason"], decision

    def test_disabled_guard_allows(self, env):
        # Explicit operator opt-out: the guard off means everything is allowed.
        old = config.ROUTER_EGRESS_ENABLED
        try:
            config.ROUTER_EGRESS_ENABLED = False
            assert egress.classify_url("http://8.8.8.8:443")["allowed"] is True
        finally:
            config.ROUTER_EGRESS_ENABLED = old


class TestAllowList:
    def test_unlisted_lan_refused(self, env):
        decision = egress.classify_url("http://10.0.0.5:11434")
        assert decision["allowed"] is False
        assert "allow-list" in decision["reason"], decision

    def test_listed_lan_allowed(self, env):
        _set_allow(env, "10.0.0.5:11434")
        decision = egress.classify_url("http://10.0.0.5:11434")
        assert decision["allowed"] is True
        assert "allow-list match" in decision["reason"], decision

    def test_entry_without_port_matches_any_port(self, env):
        _set_allow(env, "10.0.0.5")
        assert egress.classify_url("http://10.0.0.5:9999")["allowed"] is True
        assert egress.classify_url("http://10.0.0.5:11434")["allowed"] is True

    def test_port_mismatch_refused(self, env):
        _set_allow(env, "10.0.0.5:11434")
        assert egress.classify_url("http://10.0.0.5:9999")["allowed"] is False

    def test_file_allow_list_merged_with_env(self, env):
        _set_allow(env, "10.0.0.5:11434")
        _write_allow_file(env, ["10.1.1.2:11434"])
        entries = egress.status()["allow_entries"]
        raws = {e["raw"] for e in entries}
        assert raws == {"10.0.0.5:11434", "10.1.1.2:11434"}
        assert egress.classify_url("http://10.1.1.2:11434")["allowed"] is True


class TestGuardRaisesAndRecords:
    def test_require_allowed_raises_and_chains(self, env):
        with pytest.raises(egress.EgressRefusedError) as ei:
            egress.require_allowed("http://10.0.0.5:11434", component="forward")
        assert "not in the operator egress allow-list" in ei.value.reason

        events = _events(env)
        assert len(events) == 1
        assert events[0]["action"] == "refused"
        assert events[0]["component"] == "forward"
        assert events[0]["host"] == "10.0.0.5"

        info = audit.verify()
        assert info["ok"] is True
        kinds = [r.get("kind") for r in audit.read_entries(0, 20)]
        assert kinds == ["egress"]
        assert audit.read_entries(0, 20)[0]["action"] == "refused"

    def test_allowed_forward_does_not_raise(self, env):
        egress.require_allowed("http://127.0.0.1:11434", component="forward")  # no raise

    def test_make_forward_client_refuses_unlisted(self, env):
        with pytest.raises(egress.EgressRefusedError):
            connections.make_forward_client("http://10.0.0.5:11434")
        assert len(_events(env)) == 1

    def test_make_forward_client_allows_loopback(self, env):
        # No dial happens; the client is only constructed. Loopback short-circuits.
        client = connections.make_forward_client("http://127.0.0.1:11434")
        assert client is not None
        assert _events(env) == []


class TestRecordAndRead:
    def test_observed_event_written_to_feed_and_chain(self, env):
        egress.record_observed(
            target="10.0.0.9:443", reason="unclassified external", component="watch"
        )
        egress.record_event(
            {
                "source": "watcher",
                "action": "allowed",
                "component": "watch",
                "target": "127.0.0.1:8058",
                "pid": 1234,
                "process": "python.exe",
                "reason": "loopback",
            }
        )
        events = _events(env)
        assert len(events) == 2
        assert events[0]["ts"]  # stamped
        # read_events returns newest first.
        recent = egress.read_events(10)
        assert recent[0]["target"] == "127.0.0.1:8058"
        assert recent[0]["pid"] == 1234
        assert recent[1]["action"] == "observed"

        info = audit.verify()
        assert info["ok"] is True
        assert info["entries"] == 2
        assert info["tail_seq"] == 1

    def test_status_shape(self, env):
        _set_allow(env, "10.0.0.5:11434")
        egress.record_refused(
            target="http://203.0.113.5:80", reason="public address", component="forward"
        )
        status = egress.status()
        assert status["enabled"] is True
        assert status["implicit_loopback"] is True
        assert status["public_always_refused"] is True
        assert [e["raw"] for e in status["allow_entries"]] == ["10.0.0.5:11434"]
        assert status["events_total"] == 1
        assert status["refused_audit_entries"] == 1
        assert status["fieldline_grounding_url_allowed"] is True
        assert status["audit_verify"]["ok"] is True


class TestComplianceReportFoldsEgress:
    def test_counts_and_controls(self, env):
        audit.append_audit("llm_request", {"operation": "chat", "model": "m", "category": "general"})
        audit.append_audit(
            "egress", {"source": "router", "action": "refused", "component": "forward",
                       "target": "http://203.0.113.5:80", "reason": "public address"}
        )
        audit.append_audit(
            "egress", {"source": "router", "action": "refused", "component": "grounding",
                       "target": "http://192.0.2.10:8058", "reason": "not allow-listed"}
        )
        audit.append_audit("seal", {"note": "x"})

        report = audit_reports.router_report("cmmc")
        counts = report["counts"]
        assert counts["by_kind"]["egress"] == 2
        assert counts["egress"]["refused"] == 2
        assert counts["egress"]["observed"] == 0
        assert counts["egress"]["by_component"] == {"forward": 1, "grounding": 1}
        assert counts["egress"]["by_action"] == {"refused": 2}

        ids = [c["id"] for c in report["control_refs"]]
        assert "SC.3.183" in ids
        assert report["integrity"]["ok"] is True

    def test_iso_control_present(self, env):
        report = audit_reports.router_report("iso27001")
        ids = [c["id"] for c in report["control_refs"]]
        assert "A.13.1.1" in ids


class TestNetscopeParsing:
    def test_split_host_port(self):
        assert netscope.split_host_port("[::1]:11434") == ("::1", 11434)
        assert netscope.split_host_port("10.0.0.5:11434") == ("10.0.0.5", 11434)
        assert netscope.split_host_port("gpu1") == ("gpu1", None)
        assert netscope.split_host_port("::1") == ("::1", None)

    def test_split_host_port_rejects(self):
        # Port 0 is out of range; the tail "0" is a port, but invalid.
        with pytest.raises(ValueError):
            netscope.split_host_port("gpu1:0")
        with pytest.raises(ValueError):
            netscope.split_host_port("10.0.0.5:notaport")

    def test_parse_allow_entry(self):
        assert netscope.parse_allow_entry("gpu1") == {"host": "gpu1", "port": None, "raw": "gpu1"}
        assert netscope.parse_allow_entry("10.0.0.5:11434")["port"] == 11434
        assert netscope.parse_allow_entry(":11434") is None
        assert netscope.parse_allow_entry("10.0.0.5:abc") is None

    def test_is_loopback_host(self):
        for host in ("127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2", "LOCALHOST"):
            assert netscope.is_loopback_host(host), host
        assert netscope.is_loopback_host("10.0.0.5") is False
        assert netscope.is_loopback_host(None) is False
