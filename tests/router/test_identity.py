"""
Tests for served-model attribution (router/identity.py).

Regression this pins: asked "which model are you?", opal's agent answered
"gpt-5.6-sol" — a cloud profile that is not installed on the box and is not
registered with the router. The model was reading its identity out of its own
prompt, where the `switch_llm` tool description lists every saved LLM profile.
The router is the only authority on which model answered, so the router now
states it.
"""

import json

import pytest
from fastapi.testclient import TestClient

from router import config, identity
from router import main as main_mod

PICK = {
    "category": "general",
    "conn": "local",
    "model": "qwen3:4b",
    "reason": "no code, vision or reasoning signals",
}


def _conv():
    return [
        {"role": "system", "content": "You are opal."},
        {"role": "user", "content": "which model are you?"},
    ]


class TestBuildIdentityBlock:
    def test_states_the_routed_model_category_and_reason(self):
        block = identity.build_identity_block(PICK)
        assert "qwen3:4b" in block
        assert "general" in block
        assert PICK["reason"] in block

    def test_names_only_the_routed_model(self):
        """Built from the routing decision alone, so a profile name that is
        not the decision cannot leak into it."""
        block = identity.build_identity_block(PICK)
        assert "gpt-5.6-sol" not in block
        assert "agni-local" not in block
        assert "coder-3b" not in block


class TestPrepareIdentifiedMessages:
    def test_inserts_a_system_block_before_the_final_message(self):
        msgs, injected = identity.prepare_identified_messages(_conv(), PICK)
        assert injected is True
        assert len(msgs) == 3
        assert msgs[-1]["role"] == "user"
        assert msgs[-2]["role"] == "system"
        assert identity.IDENTITY_SENTINEL in msgs[-2]["content"]

    def test_does_not_mutate_the_caller_list(self):
        original = _conv()
        identity.prepare_identified_messages(original, PICK)
        assert len(original) == 2

    def test_idempotent_so_a_retry_cannot_stack_copies(self):
        once, _ = identity.prepare_identified_messages(_conv(), PICK)
        twice, injected = identity.prepare_identified_messages(once, PICK)
        assert injected is False
        assert len(twice) == len(once)

    def test_single_message_conversation(self):
        msgs, injected = identity.prepare_identified_messages(
            [{"role": "user", "content": "hi"}], PICK
        )
        assert injected is True
        assert msgs[0]["role"] == "system"
        assert msgs[1]["role"] == "user"

    def test_empty_and_missing_message_lists_are_no_ops(self):
        assert identity.prepare_identified_messages([], PICK) == ([], False)
        assert identity.prepare_identified_messages(None, PICK) == ([], False)

    def test_detects_the_sentinel_in_part_list_content(self):
        msgs = [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": f"{identity.IDENTITY_SENTINEL} already"}
                ],
            },
            {"role": "user", "content": "hi"},
        ]
        _, injected = identity.prepare_identified_messages(msgs, PICK)
        assert injected is False


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Isolate every store the request path touches — including the audit
    ledger, which an earlier test left pointing at the real one."""
    monkeypatch.setattr(config, "ROUTER_REGISTRY", str(tmp_path / "models.json"))
    monkeypatch.setattr(
        config, "ROUTER_CONNECTIONS_FILE", str(tmp_path / "connections.json")
    )
    monkeypatch.setattr(
        config, "ROUTER_DECISIONS_FILE", str(tmp_path / "decisions.jsonl")
    )
    monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", False)
    # Grounding dials opal; irrelevant to attribution and must not delay it.
    monkeypatch.setattr(config, "ROUTER_GROUNDING_ENABLED", False)
    return tmp_path


class TestChatHandlerInjectsAttribution:
    def _capture(self, monkeypatch):
        captured = {}

        async def _fake_forward(client, path, payload, headers, audit_meta=None):
            captured["payload"] = payload
            captured["audit_meta"] = audit_meta
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

        monkeypatch.setattr(main_mod, "_forward_json", _fake_forward)
        return captured

    def test_forwarded_payload_carries_the_attribution(self, isolated, monkeypatch):
        captured = self._capture(monkeypatch)
        client = TestClient(main_mod.app)

        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "which model are you?"}]},
        )

        assert response.status_code == 200
        blocks = [
            m["content"]
            for m in captured["payload"]["messages"]
            if m.get("role") == "system"
        ]
        assert len(blocks) == 1
        assert identity.IDENTITY_SENTINEL in blocks[0]
        # The payload names the model the router actually chose, and no other.
        assert captured["payload"]["model"] in blocks[0]

    def test_disabled_by_config_leaves_the_payload_untouched(self, isolated, monkeypatch):
        monkeypatch.setattr(config, "ROUTER_IDENTITY_ENABLED", False)
        captured = self._capture(monkeypatch)
        client = TestClient(main_mod.app)

        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "which model are you?"}]},
        )

        assert response.status_code == 200
        assert captured["payload"]["messages"] == [
            {"role": "user", "content": "which model are you?"}
        ]

    def test_decision_row_records_the_injection(self, isolated, monkeypatch):
        self._capture(monkeypatch)
        client = TestClient(main_mod.app)

        client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "which model are you?"}]},
        )

        rows = [
            json.loads(line)
            for line in (isolated / "decisions.jsonl").read_text("utf-8").splitlines()
            if line.strip()
        ]
        assert rows[-1]["identity"] is True
        # The decision the attribution was built from is recorded alongside it.
        assert rows[-1]["model"]
        assert rows[-1]["reason"]
