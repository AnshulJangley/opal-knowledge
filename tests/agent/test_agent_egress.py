"""
Tests for the opal agent outbound egress guard (agent/agent_egress.py).

All tests are offline and self-contained: the shared allow-list file is pointed
at a pytest ``tmp_path`` and every target is a literal IP or ``localhost``, so
nothing ever resolves over DNS and no client is ever dialled (clients are only
constructed where the guard already passed). The real ``~/.openhands/egress/``
allow-list is never read. Plain-sync (``pytestmark = []``) to mirror the router
egress tests under the repo's pytest-asyncio conftest.
"""

import json
import os

import pytest

from agent import agent_egress
from agent import providers

pytestmark = []


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Guard on; allow-list, LLM/embedding URLs all under our control."""
    monkeypatch.setenv("OPAL_EGRESS_ENABLED", "1")
    monkeypatch.setenv("EGRESS_ALLOW", "")
    monkeypatch.setenv("ROUTER_EGRESS_FILE", str(tmp_path / "allow.json"))
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("NEO4J_URI", "bolt://localhost:7687")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:5432/db")
    monkeypatch.setenv("ROUTER_INGEST_API_KEY", "")
    monkeypatch.setenv("OPAL_INGEST_KEY", "")
    agent_egress.reset()
    return tmp_path


def _write_allow(env, entries, bom: bool = False):
    text = json.dumps({"entries": entries})
    data = ("﻿" + text if bom else text).encode("utf-8")
    (env / "allow.json").write_bytes(data)
    agent_egress.reset()


class TestEnabled:
    def test_defaults_on(self, monkeypatch):
        monkeypatch.delenv("OPAL_EGRESS_ENABLED", raising=False)
        assert agent_egress.enabled() is True

    def test_opt_out(self, monkeypatch):
        monkeypatch.setenv("OPAL_EGRESS_ENABLED", "0")
        assert agent_egress.enabled() is False

    def test_effective_urls(self, monkeypatch):
        monkeypatch.delenv("LLM_BASE_URL", raising=False)
        monkeypatch.delenv("EMBEDDING_BASE_URL", raising=False)
        assert agent_egress.llm_base_url() == agent_egress.LLM_DEFAULT_BASE
        assert agent_egress.embedding_base_url() == agent_egress.EMBEDDING_DEFAULT_BASE


class TestClassifyLoopback:
    def test_loopback_allowed(self, env):
        for url in ("http://127.0.0.1:11434/v1", "http://localhost:11434/v1", "http://[::1]:11434/v1"):
            decision = agent_egress.classify_url(url)
            assert decision["allowed"] is True, url
            assert decision["reason"].startswith("loopback"), decision

    def test_classify_uri_loopback(self, env):
        for uri in ("bolt://localhost:7687", "postgresql://u:p@127.0.0.1:5432/db"):
            decision = agent_egress.classify_uri(uri)
            assert decision["allowed"] is True, uri


class TestPublicAlwaysRefused:
    def test_public_refused_even_when_listed(self, env):
        _write_allow(env, ["8.8.8.8", "203.0.113.5:80"])
        for url in ("http://8.8.8.8:80/v1", "http://203.0.113.5:80/v1"):
            decision = agent_egress.classify_url(url)
            assert decision["allowed"] is False, url
            assert "public" in decision["reason"], decision

    def test_disabled_guard_allows(self, env, monkeypatch):
        monkeypatch.setenv("OPAL_EGRESS_ENABLED", "0")
        assert agent_egress.classify_url("http://8.8.8.8:80/v1")["allowed"] is True


class TestAllowList:
    def test_unlisted_lan_refused(self, env):
        decision = agent_egress.classify_url("http://10.0.0.5:11434/v1")
        assert decision["allowed"] is False
        assert "allow-list" in decision["reason"], decision

    def test_listed_lan_allowed(self, env):
        _write_allow(env, ["10.0.0.5:11434"])
        assert agent_egress.classify_url("http://10.0.0.5:11434/v1")["allowed"] is True

    def test_bom_allow_file_still_read(self, env):
        # PowerShell Set-Content -Encoding utf8 writes a BOM; the file must
        # still parse (utf-8-sig read) and the entry must apply.
        _write_allow(env, ["10.1.1.2:11434"], bom=True)
        assert agent_egress.classify_url("http://10.1.1.2:11434/v1")["allowed"] is True


class TestGuardRaises:
    def test_guard_http_refuses_public_with_var(self, env):
        with pytest.raises(agent_egress.EgressRefusedError) as ei:
            agent_egress.guard_http_base_url(
                "http://8.8.8.8:80/v1", var="LLM_BASE_URL", component="agent-llm"
            )
        assert ei.value.var == "LLM_BASE_URL"
        assert "public" in ei.value.reason

    def test_guard_http_allows_loopback_silently(self, env):
        decision = agent_egress.guard_http_base_url(
            "http://127.0.0.1:11434/v1", var="LLM_BASE_URL", component="agent-llm"
        )
        assert decision["allowed"] is True

    def test_guard_uri_non_fatal_returns_refused(self, env, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@203.0.113.7:5432/db")
        decision = agent_egress.guard_uri(
            os.environ["DATABASE_URL"], var="DATABASE_URL", component="database", fatal=False
        )
        assert decision["allowed"] is False
        assert decision["reason"]


class TestProvidersGated:
    def test_llm_factory_refuses_cloud_default(self, env, monkeypatch):
        monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
        with pytest.raises(agent_egress.EgressRefusedError):
            providers.get_llm_model()

    def test_llm_factory_allows_loopback(self, env):
        model = providers.get_llm_model(model_choice="test-model")
        assert model is not None

    def test_embedding_factory_refuses_public(self, env, monkeypatch):
        monkeypatch.setenv("EMBEDDING_BASE_URL", "http://8.8.8.8:80/v1")
        with pytest.raises(agent_egress.EgressRefusedError):
            providers.get_embedding_client()

    def test_embedding_factory_allows_loopback(self, env):
        client = providers.get_embedding_client()
        assert client is not None


class TestStartupScope:
    def test_outbound_endpoints_shape(self, env):
        endpoints = agent_egress.outbound_endpoints()
        by_var = {e["var"]: e for e in endpoints}
        assert set(by_var) == {"LLM_BASE_URL", "EMBEDDING_BASE_URL", "NEO4J_URI", "DATABASE_URL"}
        assert by_var["LLM_BASE_URL"]["allowed"] is True
        assert by_var["LLM_BASE_URL"]["fatal"] is True
        assert by_var["EMBEDDING_BASE_URL"]["fatal"] is True
        assert by_var["NEO4J_URI"]["fatal"] is False
        assert by_var["DATABASE_URL"]["fatal"] is False

    def test_refused_fatal_flag(self, env, monkeypatch):
        monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
        endpoints = agent_egress.outbound_endpoints()
        llm = next(e for e in endpoints if e["var"] == "LLM_BASE_URL")
        assert llm["allowed"] is False and llm["fatal"] is True

    def test_validate_and_log_do_not_raise(self, env):
        summary = agent_egress.validate_outbound()
        assert summary["enabled"] is True
        assert str(agent_egress.allow_file_path()) == str(env / "allow.json")
        assert len(summary["endpoints"]) == 4
        # Local-only mode (no ingest key): log_startup_scope must not raise and
        # must not touch the network.
        agent_egress.log_startup_scope()

    def test_allow_file_default_under_home(self, monkeypatch):
        monkeypatch.delenv("ROUTER_EGRESS_FILE", raising=False)
        monkeypatch.delenv("OPAL_EGRESS_DIR", raising=False)
        assert agent_egress.allow_file_path() == (__import__("pathlib").Path.home() / ".openhands" / "egress" / "allow.json")
