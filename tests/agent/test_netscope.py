"""Tests for the network scoping policy.

The requirement these guard: the stack serves an isolated machine or the
institute's own network, and nothing else. Each test names the failure it
prevents, since a silent regression here means the API is reachable from
somewhere it should not be.
"""

import ipaddress

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from agent.netscope import (
    ALL_INTERFACES,
    LOOPBACK_HOST,
    ClientNetworkMiddleware,
    describe_scope,
    get_allowed_networks,
    get_allowed_origins,
    get_bind_scope,
    is_client_allowed,
    resolve_bind_host,
)


@pytest.fixture(autouse=True)
def clear_scope_env(monkeypatch):
    """Every test starts from an unconfigured environment."""
    for name in ("BIND_SCOPE", "ALLOWED_NETWORKS", "ALLOWED_ORIGINS"):
        monkeypatch.delenv(name, raising=False)


class TestBindHost:
    def test_defaults_to_loopback(self):
        # An unset APP_HOST must never mean 0.0.0.0.
        assert resolve_bind_host(None) == LOOPBACK_HOST

    def test_blank_explicit_host_is_ignored(self):
        assert resolve_bind_host("   ") == LOOPBACK_HOST

    def test_lan_scope_binds_all_interfaces(self, monkeypatch):
        monkeypatch.setenv("BIND_SCOPE", "lan")
        assert resolve_bind_host(None) == ALL_INTERFACES

    def test_explicit_host_wins_over_scope(self, monkeypatch):
        monkeypatch.setenv("BIND_SCOPE", "lan")
        assert resolve_bind_host("10.1.2.3") == "10.1.2.3"

    def test_unknown_scope_falls_back_closed(self, monkeypatch):
        monkeypatch.setenv("BIND_SCOPE", "public")
        assert get_bind_scope() == "loopback"
        assert resolve_bind_host(None) == LOOPBACK_HOST


class TestAllowedNetworks:
    def test_default_allows_private_and_loopback(self):
        assert is_client_allowed("127.0.0.1")
        assert is_client_allowed("10.20.30.40")
        assert is_client_allowed("192.168.1.5")
        assert is_client_allowed("172.16.0.9")

    def test_default_refuses_public_addresses(self):
        assert not is_client_allowed("8.8.8.8")
        assert not is_client_allowed("203.0.113.7")

    def test_explicit_allowlist_replaces_default(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_NETWORKS", "10.42.0.0/16")
        assert is_client_allowed("10.42.7.1")
        # A private range outside the institute's own subnet is still out.
        assert not is_client_allowed("192.168.1.5")

    def test_invalid_entries_are_skipped(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_NETWORKS", "not-a-cidr, 10.42.0.0/16")
        networks = get_allowed_networks()
        assert networks == [ipaddress.ip_network("10.42.0.0/16")]

    def test_all_invalid_entries_fall_back_to_loopback(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_NETWORKS", "nonsense")
        assert is_client_allowed("127.0.0.1")
        assert not is_client_allowed("10.20.30.40")

    def test_missing_or_unparseable_client_is_refused(self):
        assert not is_client_allowed(None)
        assert not is_client_allowed("")
        assert not is_client_allowed("testclient")

    def test_ipv4_mapped_ipv6_matches_ipv4_rule(self, monkeypatch):
        # A dual-stack socket reports IPv4 peers as ::ffff:a.b.c.d; a plain
        # IPv4 CIDR must still match, or a LAN client is wrongly refused.
        monkeypatch.setenv("ALLOWED_NETWORKS", "10.42.0.0/16")
        assert is_client_allowed("::ffff:10.42.7.1")
        assert not is_client_allowed("::ffff:8.8.8.8")

    def test_ipv6_loopback_allowed_by_default(self):
        assert is_client_allowed("::1")


class TestAllowedOrigins:
    def test_default_is_localhost_on_given_ports(self):
        origins = get_allowed_origins(default_ports=(8058,))
        assert origins == ["http://localhost:8058", "http://127.0.0.1:8058"]

    def test_never_wildcards(self):
        assert "*" not in get_allowed_origins(default_ports=(8058, 3000))

    def test_configured_origins_replace_default(self, monkeypatch):
        monkeypatch.setenv(
            "ALLOWED_ORIGINS", "http://workbench.institute.edu:8058/, http://10.42.0.5:3000"
        )
        assert get_allowed_origins(default_ports=(8058,)) == [
            "http://workbench.institute.edu:8058",
            "http://10.42.0.5:3000",
        ]


class TestClientNetworkMiddleware:
    @staticmethod
    def _app(networks=None):
        app = FastAPI()

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        app.add_middleware(ClientNetworkMiddleware, networks=networks)
        return app

    def test_in_process_client_is_not_scoped(self):
        # TestClient's peer is "testclient", not an IP: no network hop to
        # filter, so the suite (and lifespan probes) must pass through.
        with TestClient(self._app()) as client:
            assert client.get("/ping").status_code == 200

    def test_allowed_address_passes(self):
        app = self._app(networks=[ipaddress.ip_network("10.42.0.0/16")])
        with TestClient(app, client=("10.42.7.1", 5000)) as client:
            assert client.get("/ping").status_code == 200

    def test_out_of_scope_address_is_refused(self):
        app = self._app(networks=[ipaddress.ip_network("10.42.0.0/16")])
        with TestClient(app, client=("203.0.113.7", 5000)) as client:
            response = client.get("/ping")
        assert response.status_code == 403
        assert "network scope" in response.json()["detail"]

    def test_policy_is_snapshotted_not_reread_per_request(self, monkeypatch):
        monkeypatch.setenv("ALLOWED_NETWORKS", "10.42.0.0/16")
        app = self._app()
        # First request builds the middleware stack, freezing the policy.
        with TestClient(app, client=("10.42.7.1", 5000)) as client:
            assert client.get("/ping").status_code == 200

        # Widening the env afterwards must not widen a running server: a
        # half-edited env var cannot let a request through mid-flight.
        monkeypatch.setenv("ALLOWED_NETWORKS", "0.0.0.0/0")
        with TestClient(app, client=("203.0.113.7", 5000)) as client:
            assert client.get("/ping").status_code == 403


def test_describe_scope_reports_configuration(monkeypatch):
    monkeypatch.setenv("BIND_SCOPE", "lan")
    monkeypatch.setenv("ALLOWED_NETWORKS", "10.42.0.0/16")
    summary = describe_scope()
    assert "bind_scope=lan" in summary
    assert "10.42.0.0/16" in summary
