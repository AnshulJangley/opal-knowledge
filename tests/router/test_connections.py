"""
Tests for the multi-upstream connection layer: the connection store, discovery
(peer-scoped), qualified model ids, the control API, and per-connection
forwarding. All network-touching paths are stubbed — these run offline.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from router import audit, config
from router import connections as conn_mod
from router import main as main_mod
from router.connections import (
    LOCAL_SLUG,
    create_connection,
    identity,
    load_connections,
    parse_qualified,
    record_discovery,
    remove_connection,
    resolve_explicit,
    resolve_route_value,
)
from router.main import app, _pick_model
from router.registry import load_routes, load_tool_capable, set_model

LOCAL_BASE = "http://127.0.0.1:11434"
REMOTE_BASE = "http://192.168.1.50:11434"
PUBLIC_BASE = "http://8.8.8.8:11434"

LOCAL_MODELS = ["moondream", "nomic-embed-text", "qwen2.5-coder:0.5b"]

CONTROL_KEY = "test-control-key"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Isolate registry, decision log, and connection store per test."""
    monkeypatch.setattr(config, "ROUTER_REGISTRY", str(tmp_path / "models.json"))
    monkeypatch.setattr(
        config, "ROUTER_DECISIONS_FILE", str(tmp_path / "decisions.jsonl")
    )
    monkeypatch.setattr(
        config, "ROUTER_CONNECTIONS_FILE", str(tmp_path / "connections.json")
    )
    # The control plane is key-guarded (A3). Every request from `client`
    # carries the key, so these tests exercise routing, not authentication.
    monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", CONTROL_KEY)
    # The audit ledger must be isolated too. Without this, POST
    # /router/audit/seal in TestControlPlaneRequiresKey appended to the REAL
    # ~/.openhands/audit/ledger.jsonl — it passed only while no live router held
    # the single-writer lock. A test must never write production audit state.
    monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(config, "ROUTER_AUDIT_KEY_FILE", tmp_path / "ledger.key")
    audit.reset()
    return tmp_path


@pytest.fixture
def client():
    return TestClient(app, headers={"x-session-api-key": CONTROL_KEY})


def seed_local(models=None):
    """Mark the local connection as freshly probed (no network)."""
    record_discovery(
        LOCAL_SLUG,
        {
            "ok": True,
            "kind": "ollama",
            "models": models if models is not None else LOCAL_MODELS,
            "error": None,
        },
    )


def seed_remote(slug="gpu1", base=REMOTE_BASE, models=None):
    """Create a non-local connection as if it had been probed successfully."""
    return create_connection(
        slug,
        base,
        {
            "ok": True,
            "kind": "ollama",
            "models": models
            if models is not None
            else ["llama3.3-70b:q4", "nomic-embed-text"],
            "error": None,
        },
    )


# ── Connection store ────────────────────────────────────────────────────────


class TestConnectionStore:
    def test_local_is_seeded_and_undeletable(self):
        conns = load_connections()
        assert LOCAL_SLUG in conns
        assert conns[LOCAL_SLUG]["base_url"] == config.OLLAMA_BASE_URL
        assert conns[LOCAL_SLUG]["enabled"] is True
        with pytest.raises(ValueError):
            remove_connection(LOCAL_SLUG)

    def test_local_follows_env_base_url(self, monkeypatch):
        seed_local()
        monkeypatch.setattr(config, "OLLAMA_BASE_URL", "http://other-host:11434")
        conns = load_connections()
        assert conns[LOCAL_SLUG]["base_url"] == "http://other-host:11434"
        # The stale model cache is dropped so the next probe repopulates it.
        assert conns[LOCAL_SLUG]["discovered_models"] == []

    def test_create_remove_roundtrip(self):
        created = seed_remote()
        assert created["slug"] == "gpu1"
        assert created["reachable"] is True
        assert created["models"] == ["llama3.3-70b:q4", "nomic-embed-text"]
        assert load_connections()["gpu1"]["base_url"] == REMOTE_BASE
        assert remove_connection("gpu1") is True
        assert "gpu1" not in load_connections()

    def test_remove_unknown_returns_false(self):
        assert remove_connection("nope") is False

    def test_duplicate_base_urls_are_distinct_connections(self):
        """The same physical server may be registered twice (live demo path)."""
        a = create_connection("Server A", REMOTE_BASE, {"ok": True, "kind": "ollama", "models": ["m"], "error": None})
        b = create_connection("Server B", REMOTE_BASE, {"ok": True, "kind": "ollama", "models": ["m"], "error": None})
        assert a["slug"] == "server-a"
        assert b["slug"] == "server-b"


# ── Qualified ids + resolution ──────────────────────────────────────────────


class TestResolution:
    def test_qualified_identity(self):
        assert identity(LOCAL_SLUG, "qwen") == "qwen"
        assert identity("gpu1", "qwen") == "gpu1/qwen"

    def test_parse_qualified_only_known_connections(self):
        seed_remote()
        assert parse_qualified("gpu1/llama3.3-70b:q4") == ("gpu1", "llama3.3-70b:q4")
        # openai/auto is an SDK convention, not a connection — stays bare.
        assert parse_qualified("openai/auto") == (None, "openai/auto")
        assert parse_qualified("local/qwen") == (LOCAL_SLUG, "qwen")

    def test_resolve_route_value_bare_goes_local(self):
        assert resolve_route_value("qwen2.5-coder:0.5b") == (LOCAL_SLUG, "qwen2.5-coder:0.5b")

    def test_resolve_route_value_qualified(self):
        seed_remote()
        assert resolve_route_value("gpu1/llama3.3-70b:q4") == ("gpu1", "llama3.3-70b:q4")

    def test_resolve_route_value_unknown_connection_is_none(self):
        assert resolve_route_value("ghost/llama") is None

    def test_resolve_route_value_disabled_conn_is_none_when_enabled_only(self):
        seed_remote()
        conn_mod.update_connection("gpu1", enabled=False)
        assert resolve_route_value("gpu1/llama3.3-70b:q4", enabled_only=True) is None
        assert resolve_route_value("gpu1/llama3.3-70b:q4", enabled_only=False) == (
            "gpu1",
            "llama3.3-70b:q4",
        )

    def test_resolve_explicit_qualified_pins_connection(self):
        seed_remote()
        assert resolve_explicit("gpu1/llama3.3-70b:q4") == ("gpu1", "llama3.3-70b:q4")

    def test_resolve_explicit_auto_is_none(self):
        assert resolve_explicit("auto") is None
        assert resolve_explicit(None) is None
        assert resolve_explicit("openai/auto") is None  # not a known slug


# ── Peer-scope guard ────────────────────────────────────────────────────────


class TestPeerScope:
    def test_private_literal_allowed(self):
        ok, _ = conn_mod.is_allowed_upstream(REMOTE_BASE)
        assert ok is True

    def test_public_literal_refused(self):
        ok, reason = conn_mod.is_allowed_upstream(PUBLIC_BASE)
        assert ok is False
        assert "outside the permitted networks" in reason

    def test_non_http_refused(self):
        ok, reason = conn_mod.is_allowed_upstream("ftp://192.168.1.50")
        assert ok is False
        assert "http" in reason

    def test_path_and_credentials_refused(self):
        ok, _ = conn_mod.is_allowed_upstream("http://192.168.1.50:11434/v1")
        assert ok is False
        ok, _ = conn_mod.is_allowed_upstream("http://user:pass@192.168.1.50:11434")
        assert ok is False


# ── Control API (discovery stubbed, no network) ────────────────────────────


class TestControlPlaneRequiresKey:
    """A3: a routing rewrite is not anonymous.

    The control plane had no authentication at all, so any client past
    ClientNetworkMiddleware could point every role at a server it controlled -
    under BIND_SCOPE=lan, any host on the LAN.
    """

    WRITES = [
        ("post", "/router/connections", {"base_url": REMOTE_BASE, "name": "x"}),
        ("patch", "/router/connections/remote", {"name": "y"}),
        ("post", "/router/connections/remote/refresh", None),
        ("delete", "/router/connections/remote", None),
        ("post", "/router/models", {"category": "code", "model": "local/m"}),
        ("post", "/router/audit/seal", None),
    ]

    @pytest.mark.parametrize("method,path,body", WRITES)
    def test_write_without_the_key_is_refused(self, method, path, body):
        bare = TestClient(app)  # deliberately no default headers
        call = getattr(bare, method)
        response = call(path, json=body) if body is not None else call(path)
        assert response.status_code == 401

    @pytest.mark.parametrize("method,path,body", WRITES)
    def test_write_with_a_wrong_key_is_refused(self, method, path, body):
        bare = TestClient(app, headers={"x-session-api-key": "not-the-key"})
        call = getattr(bare, method)
        response = call(path, json=body) if body is not None else call(path)
        assert response.status_code == 401

    def test_bearer_token_is_accepted_too(self):
        # Same convention as the ingest endpoints: either header form works.
        bare = TestClient(app, headers={"authorization": f"Bearer {CONTROL_KEY}"})
        assert bare.post("/router/audit/seal").status_code == 200

    def test_reads_stay_open(self):
        # Reads are informational, and the Model servers page must still be
        # able to render connected servers and their models.
        bare = TestClient(app)
        assert bare.get("/router/connections").status_code == 200
        assert bare.get("/router/models").status_code == 200

    def test_unconfigured_key_fails_closed(self, monkeypatch):
        # A router with no key configured must refuse control writes rather
        # than run the control plane open.
        monkeypatch.setattr(config, "ROUTER_INGEST_API_KEY", None)
        bare = TestClient(app)
        assert bare.post("/router/audit/seal").status_code == 503


class TestControlApi:
    def test_probe_lists_models_without_saving(self, client, monkeypatch):
        seed_local()

        async def fake_discover(base_url):
            return {"ok": True, "kind": "ollama", "models": ["m1", "m2"], "error": None}

        monkeypatch.setattr(main_mod, "discover", fake_discover)
        response = client.post(
            "/router/connections/probe", json={"base_url": REMOTE_BASE}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["kind"] == "ollama"
        assert body["models"] == ["m1", "m2"]

        listed = client.get("/router/connections").json()["connections"]
        slugs = [c["slug"] for c in listed]
        assert slugs == [LOCAL_SLUG]  # probe persisted nothing

    def test_probe_refuses_public_host(self, client):
        response = client.post(
            "/router/connections/probe", json={"base_url": PUBLIC_BASE}
        )
        assert response.status_code == 422
        assert "outside the permitted networks" in response.json()["detail"]

    def test_add_connection_persists_after_successful_probe(self, client, monkeypatch):
        seed_local()

        async def fake_discover(base_url):
            return {
                "ok": True,
                "kind": "openai",
                "models": ["gpt-oss-120b"],
                "error": None,
            }

        monkeypatch.setattr(main_mod, "discover", fake_discover)
        response = client.post(
            "/router/connections",
            json={"base_url": REMOTE_BASE, "name": "GPU 1"},
        )
        assert response.status_code == 201
        conn = response.json()
        assert conn["slug"] == "gpu-1"
        assert conn["models"] == ["gpt-oss-120b"]
        assert "gpu-1" in load_connections()

    def test_add_connection_requires_reachable_server(self, client, monkeypatch):
        async def fake_discover(base_url):
            return {"ok": False, "kind": None, "models": [], "error": "connection failed: refused"}

        monkeypatch.setattr(main_mod, "discover", fake_discover)
        response = client.post(
            "/router/connections", json={"base_url": REMOTE_BASE}
        )
        assert response.status_code == 502
        assert "gpu-1" not in load_connections()

    def test_patch_rename_and_disable(self, client):
        seed_remote()
        seed_local()
        r = client.patch("/router/connections/gpu1", json={"name": "Renamed", "enabled": False})
        assert r.status_code == 200
        assert r.json()["name"] == "Renamed"
        assert r.json()["enabled"] is False
        assert client.patch("/router/connections/nope", json={"name": "x"}).status_code == 404
        assert client.patch("/router/connections/local", json={"enabled": False}).status_code == 400

    def test_refresh_updates_models(self, client, monkeypatch):
        seed_remote()
        seed_local()

        async def fake_discover(base_url):
            return {"ok": True, "kind": "ollama", "models": ["fresh-model"], "error": None}

        monkeypatch.setattr(conn_mod, "discover", fake_discover)
        r = client.post("/router/connections/gpu1/refresh")
        assert r.status_code == 200
        assert r.json()["models"] == ["fresh-model"]
        assert r.json()["reachable"] is True
        assert client.post("/router/connections/nope/refresh").status_code == 404

    def test_list_connections_is_healthy(self, client):
        seed_local()
        seed_remote()
        r = client.get("/router/connections")
        assert r.status_code == 200
        by_slug = {c["slug"]: c for c in r.json()["connections"]}
        assert set(by_slug) == {LOCAL_SLUG, "gpu1"}
        assert by_slug[LOCAL_SLUG]["reachable"] is True
        assert by_slug["gpu1"]["reachable"] is True

    def test_local_delete_refused(self, client):
        assert client.delete("/router/connections/local").status_code == 400

    def test_delete_unknown_404(self, client):
        assert client.delete("/router/connections/nope").status_code == 404

    def test_delete_resets_role_to_local_default(self, client):
        seed_local()
        seed_remote()
        # Point the code role at the remote server, then disconnect it.
        set_model("code", "gpu1/llama3.3-70b:q4")
        assert load_routes()["code"] == "gpu1/llama3.3-70b:q4"
        r = client.delete("/router/connections/gpu1")
        assert r.status_code == 200
        assert "gpu1" not in load_connections()
        # The role fell back to the local default for the category.
        assert load_routes()["code"] == "qwen2.5-coder:0.5b"


# ── Role assignment (registry) ──────────────────────────────────────────────


class TestRoleAssignment:
    def test_omitting_tool_capable_leaves_the_setting_alone(self, client):
        # A partial update. The UI's role picker sends `tool_capable` only when
        # it has an opinion, so omitting the key must not clear a capability -
        # doing so silently stopped tool-carrying requests being re-routed to a
        # model that can serve them.
        seed_local()
        assign = {"category": "code", "model": "local/qwen2.5-coder:0.5b"}

        assert (
            client.post(
                "/router/models", json={**assign, "tool_capable": True}
            ).status_code
            == 200
        )
        assert load_tool_capable() == ["qwen2.5-coder:0.5b"]

        # Same assignment, key omitted -> unchanged.
        assert client.post("/router/models", json=assign).status_code == 200
        assert load_tool_capable() == ["qwen2.5-coder:0.5b"]

        # An explicit false still clears it.
        assert (
            client.post(
                "/router/models", json={**assign, "tool_capable": False}
            ).status_code
            == 200
        )
        assert load_tool_capable() == []

    def test_register_qualified_model(self, client):
        seed_local()
        seed_remote()
        r = client.post(
            "/router/models",
            json={"category": "code", "model": "gpu1/llama3.3-70b:q4", "tool_capable": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["connection"] == "gpu1"
        assert body["route"] == "gpu1/llama3.3-70b:q4"
        assert load_routes()["code"] == "gpu1/llama3.3-70b:q4"

    def test_register_bare_model_resolves_to_local(self, client):
        seed_local()
        seed_remote()
        r = client.post(
            "/router/models",
            json={"category": "general", "model": "qwen2.5-coder:0.5b", "tool_capable": False},
        )
        assert r.status_code == 200
        assert r.json()["connection"] == LOCAL_SLUG

    def test_register_model_not_on_any_server_404(self, client):
        seed_local()
        r = client.post(
            "/router/models",
            json={"category": "code", "model": "ghost-model"},
        )
        assert r.status_code == 404

    def test_register_unknown_category_400(self, client):
        seed_local()
        r = client.post(
            "/router/models", json={"category": "nonsense", "model": "m"}
        )
        assert r.status_code == 400


# ── Routing decisions ───────────────────────────────────────────────────────


class TestRouting:
    def test_qualified_role_picked_for_category(self):
        seed_local()
        seed_remote()
        set_model("code", "gpu1/llama3.3-70b:q4")
        set_model("general", "qwen2.5-coder:0.5b")
        pick = _pick_model({"messages": [{"role": "user", "content": "refactor this Python loop"}]})
        assert pick["conn"] == "gpu1"
        assert pick["model"] == "llama3.3-70b:q4"

    def test_disabled_role_conn_falls_back_to_general(self):
        seed_local()
        seed_remote()
        conn_mod.update_connection("gpu1", enabled=False)
        set_model("code", "gpu1/llama3.3-70b:q4")
        set_model("general", "qwen2.5-coder:0.5b")
        pick = _pick_model({"messages": [{"role": "user", "content": "write a Python parser"}]})
        assert pick["conn"] == LOCAL_SLUG
        assert pick["model"] == "qwen2.5-coder:0.5b"

    def test_explicit_qualified_override(self):
        seed_local()
        seed_remote()
        pick = _pick_model(
            {
                "model": "gpu1/llama3.3-70b:q4",
                "messages": [{"role": "user", "content": "summarize the report"}],
            }
        )
        assert pick["category"] == "override"
        assert pick["conn"] == "gpu1"
        assert pick["model"] == "llama3.3-70b:q4"


# ── Forwarding (offline: stubbed client) ────────────────────────────────────


class FakeUpstream:
    """Records the base_url and payload a request would have been sent to."""

    def __init__(self, base_url):
        self.base_url = base_url
        self.sent = None

    async def post(self, path, json=None, headers=None):
        self.sent = (path, json, headers)
        return httpx.Response(200, json={"id": "chatcmpl-x", "object": "chat.completion", "choices": []})

    async def aclose(self):
        pass


class TestForward:
    def test_chat_forward_uses_owning_connection(self, client, monkeypatch):
        seed_local()
        seed_remote()
        set_model("code", "gpu1/llama3.3-70b:q4")

        created = []
        monkeypatch.setattr(
            main_mod, "make_forward_client", lambda base_url: created.append(FakeUpstream(base_url)) or created[-1]
        )

        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "refactor this function in src/util.py"}]},
        )
        assert response.status_code == 200
        fake = created[-1]
        assert fake.base_url == REMOTE_BASE  # the owning connection, not local
        _path, payload, _headers = fake.sent
        assert payload["model"] == "llama3.3-70b:q4"  # the real upstream name

        # The decision log records which connection served the request.
        decisions = client.get("/router/decisions").json()["decisions"]
        assert decisions[-1]["connection"] == "gpu1"

    def test_chat_forward_defaults_to_local(self, client, monkeypatch):
        seed_local()
        created = []
        monkeypatch.setattr(
            main_mod, "make_forward_client", lambda base_url: created.append(FakeUpstream(base_url)) or created[-1]
        )
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "draft a short email"}]},
        )
        assert response.status_code == 200
        assert created[-1].base_url == config.OLLAMA_BASE_URL
