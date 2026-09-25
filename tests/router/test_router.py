"""
Tests for the model auto-selection router.
"""

import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from router import audit, config
from router import main as main_mod
from router.classifier import classify, NO_SIGNAL_REASON
from router.registry import (
    load_routes,
    load_tool_capable,
    save_routes,
    set_model,
    set_tool_capability,
    is_registered_model,
    categories_for_model,
)
from router.main import app, _pick_model, record_decision


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    """Point the registry at a temp file for isolation."""
    path = tmp_path / "models.json"
    monkeypatch.setattr(config, "ROUTER_REGISTRY", str(path))
    return path


@pytest.fixture(autouse=True)
def connections_file(tmp_path, monkeypatch):
    """Isolate the connection store from any real connections.json on disk.

    `local` is still seeded (from OLLAMA_BASE_URL), but no previously
    discovered model lists leak into assertions about exact model sets.
    """
    path = tmp_path / "connections.json"
    monkeypatch.setattr(config, "ROUTER_CONNECTIONS_FILE", str(path))
    return path


@pytest.fixture
def decisions_file(tmp_path, monkeypatch):
    """Point the decision log at a temp file for isolation."""
    path = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(config, "ROUTER_DECISIONS_FILE", str(path))
    return path


@pytest.fixture
def client():
    return TestClient(app)


def chat_body(prompt: str) -> dict:
    return {"messages": [{"role": "user", "content": prompt}]}


def inlined_prompt(user_text: str, files_title: str, docs: list) -> str:
    """Assemble a prompt the way the UI does for an attached document.

    Byte-faithful to src/opal/documents/attachment-ingest.ts:58-74 and the
    join in chat-interface.tsx: user's words, a files line, then the preamble
    and one delimited block per document.
    """
    blocks = [
        f"--- BEGIN DOCUMENT: {name} ---\n{text}\n--- END DOCUMENT: {name} ---"
        for name, text in docs
    ]
    inline_block = "\n".join(
        [
            "The user attached the following document(s) to this message.",
            "Answer from them directly, and say so if they do not contain the answer.",
            "",
            *blocks,
        ]
    )
    names = "\n\n".join(name for name, _ in docs)
    return "\n\n".join(
        part for part in [user_text, f"{files_title}: {names}", inline_block] if part
    )


class TestEgressGuardRunsBeforeTheAuditChain:
    """A2: a refused dial must not be evidenced as a request that was sent.

    ``llm_request`` used to be chained before the egress guard ran, so a
    request the guard refused still appeared on the ledger as sent - leaving
    "refused" indistinguishable from "sent".
    """

    def test_refused_forward_is_not_chained_as_llm_request(
        self, client, registry_file, decisions_file, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(config, "ROUTER_AUDIT_ENABLED", True)
        monkeypatch.setattr(config, "ROUTER_AUDIT_FILE", str(tmp_path / "ledger.jsonl"))
        monkeypatch.setattr(
            config, "ROUTER_AUDIT_KEY_FILE", str(tmp_path / "ledger.key")
        )
        # Grounding dials opal; irrelevant to the ordering under test.
        monkeypatch.setattr(config, "ROUTER_GROUNDING_ENABLED", False)
        audit.reset()
        # Pre-seed so the ledger exists: the assertion below is that the
        # refused request adds nothing to it.
        assert audit.append_audit("seal", {"note": "pre"}) == 0

        pick = {
            "category": "general",
            "conn": "local",
            "model": "qwen2.5-coder:0.5b",
            "reason": "test",
        }
        with patch.object(main_mod, "_pick_model", return_value=pick), patch.object(
            main_mod,
            "_guarded_forward_client",
            side_effect=HTTPException(status_code=403, detail="egress refused"),
        ):
            response = client.post(
                "/v1/chat/completions", json=chat_body("Summarize the report")
            )

        assert response.status_code == 403
        kinds = [entry["kind"] for entry in audit.read_entries(0, 50)]
        assert kinds == ["seal"], kinds


# ── Classifier ──────────────────────────────────────────────────────────────


class TestClassifier:
    def test_code_prompt_routes_to_code(self):
        category, _ = classify(chat_body("Write a Python function to parse this CSV"))
        assert category == "code"

    def test_debug_prompt_routes_to_code(self):
        category, _ = classify(
            chat_body("Fix this bug: IndexError in the loop at line 42 of utils.py")
        )
        assert category == "code"

    def test_summary_prompt_routes_to_general(self):
        category, _ = classify(chat_body("Please summarize the findings in this report"))
        assert category == "general"

    def test_reasoning_prompt_routes_to_reasoning(self):
        category, reason = classify(
            chat_body("Compare the trade-offs of the two retrieval approaches")
        )
        assert category == "reasoning"
        assert "reasoning" in reason

    def test_code_signal_wins_over_reasoning(self):
        # The guarantee that makes this category additive: a prompt carrying
        # both signals stays with the coder model, so no existing route moves.
        category, _ = classify(
            chat_body("Explain why this Python function raises and fix the bug")
        )
        assert category == "code"

    def test_reasoning_falls_back_to_general_when_unregistered(self):
        # An install that has not assigned a reasoning model must not break:
        # the category is simply not offered, and general serves it.
        category, _ = classify(
            chat_body("Analyse the implications of the new regulation"),
            available_categories={"code", "general", "vision"},
        )
        assert category == "general"

    def test_draft_prompt_routes_to_general(self):
        category, _ = classify(chat_body("Draft an approval note for the maintenance team"))
        assert category == "general"

    def test_vision_interpretation_routes_to_vision(self):
        category, _ = classify(chat_body("Describe the image and extract the tag numbers"))
        assert category == "vision"

    def test_scanned_mention_stays_general(self):
        """Mentioning a scan is a text task once OCR has produced text."""
        category, _ = classify(chat_body("Summarize this scanned report that was already OCRed"))
        assert category == "general"

    def test_image_attachment_routes_to_vision(self):
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}},
                    ],
                }
            ]
        }
        category, _ = classify(body)
        assert category == "vision"

    def test_empty_prompt_routes_to_general(self):
        category, _ = classify({"messages": []})
        assert category == "general"

    def test_code_system_prompt_does_not_force_code(self):
        """Agent frameworks inject code-heavy system prompts; the user's
        actual request must decide the route, not the boilerplate."""
        body = {
            "messages": [
                {"role": "system", "content": "You are a coding assistant. You can execute code and run bash commands."},
                {"role": "user", "content": "help me draft a friendly reply to this vendor email"},
            ]
        }
        category, _ = classify(body)
        assert category == "general"

    def test_title_generation_is_meta_not_code(self):
        """opal' title prompt embeds an emoji list containing 'package'
        and 'refactor'; it is a framework meta-request, not user work."""
        title_prompt = (
            "Generate a title (maximum 50 characters) for a conversation that "
            "starts with this message:\n\nWrite one sentence thanking a vendor."
            "Also make sure to include ONE most relevant emoji at the start of "
            "the title. Choose the emoji from this list:\n- ✅ test: Tests\n"
            "- \U0001f4e6️ dependencies: Packages and dependencies\n"
            "- ♻️ refactor: Code refactoring "
        )
        body = {
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful assistant that generates concise, "
                        "descriptive titles for conversations with opal."
                    ),
                },
                {"role": "user", "content": title_prompt},
            ]
        }
        category, reason = classify(body)
        assert category == "general"
        assert "meta-request" in reason

    def test_system_message_used_only_when_alone(self):
        body = {
            "messages": [
                {"role": "system", "content": "write a python script that does nothing else"},
            ]
        }
        category, _ = classify(body)
        assert category == "code"

    def test_unavailable_category_falls_back(self):
        # With no code route registered, `general` serves the request. The
        # reason must be the plain no-signal wording: reporting a code match
        # that was then silently dropped would misdescribe the decision.
        category, reason = classify(
            chat_body("write a python script"), available_categories={"general"}
        )
        assert category == "general"
        assert reason == NO_SIGNAL_REASON


class TestClassifierReadsTheRequestNotTheConversation:
    """U49: the route must be a function of the request, not of the history.

    The cases here are the ones the live decision log (router/decisions.jsonl)
    recorded getting it wrong — including the same prompt arriving as
    `general` on one turn and `code` on the next, because the agent's own
    reply had added code vocabulary in between.
    """

    def test_the_real_misroute_from_the_log(self):
        """`what is this pdf` with Technical_Sem (1).pdf attached.

        The real extracted text of that PDF is 11,960 characters carrying
        "function" x1, "class" x2, "method" x1, "loop" x3, "array" x1 and
        "algorithm" x2 — which is all the old bare-noun match needed to send a
        document summary to the coder model. The body below is a
        representative stand-in, not the file itself.
        """
        document = (
            "A computer network involves many different functions, and each "
            "layer performs a class of related methods.\n"
        ) * 40
        prompt = inlined_prompt(
            "what is this pdf",
            "NEW FILES ADDED",
            [("Technical_Sem (1).pdf", document)],
        )

        category, reason = classify(chat_body(prompt))

        assert category == "general"
        assert reason == NO_SIGNAL_REASON

    def test_the_real_false_negative_from_the_log(self):
        """`write program for addition of two number` — logged as `general`.

        It matched nothing: "program" was not in the old keyword list and
        neither was anything else in the sentence. A genuine code request
        went to the general model.
        """
        category, reason = classify(
            chat_body("write program for addition of two number")
        )

        assert category == "code"
        assert "write" in reason and "program" in reason

    def test_same_message_always_same_route(self):
        """The intermittency itself — the headline property of this fix.

        An identical user message must not route differently because an
        earlier assistant reply happened to be about code. This is the
        assertion the previous implementation fails.
        """
        message = "summarize this report"
        alone = classify(chat_body(message))
        after_code = classify(
            {
                "messages": [
                    {"role": "user", "content": message},
                    {
                        "role": "assistant",
                        "content": (
                            "Here is the Python function:\n\n```python\n"
                            "def parse(path):\n    return open(path).read()\n"
                            "```\n"
                            "The import and the class live in module utils.py."
                        ),
                    },
                    {"role": "user", "content": message},
                ]
            }
        )

        assert alone[0] == after_code[0] == "general"

    def test_an_attached_filename_does_not_select_the_route(self):
        """A file's NAME is not a request.

        `notes.ts` matches the code-extension pattern, so an attached
        TypeScript file used to route a plain question to the coder model.
        """
        category, _ = classify(
            chat_body(
                inlined_prompt(
                    "what does this say", "NEW FILES ADDED", [("notes.ts", "notes")]
                )
            )
        )
        assert category == "general"

        # The same name inside the user's own sentence IS a request.
        category, _ = classify(chat_body("fix notes.ts so it parses"))
        assert category == "code"

    def test_a_translated_files_title_still_strips(self):
        """The files-line title is translated, so it cannot be matched by name.

        The attachment names are recovered from the blocks instead, which is
        what makes the strip work in all 15 languages.
        """
        prompt = inlined_prompt(
            "zusammenfassen", "NEUE DATEIEN HINZUGEFÜGT", [("seite.png", "Inhalt")]
        )
        category, _ = classify(chat_body(prompt))
        assert category == "general"


class TestClassifierRequiresIntentNotVocabulary:
    """A bare domain noun is not a request to write code (U35's principle)."""

    @pytest.mark.parametrize(
        "prompt",
        [
            "explain the functions of a network switch",
            "summarize this training program",
            "what is the class of this address",
            "describe the loop in the cooling circuit",
        ],
    )
    def test_bare_domain_nouns_stay_general(self, prompt):
        category, _ = classify(chat_body(prompt))
        assert category == "general"

    @pytest.mark.parametrize(
        "prompt",
        [
            "write program for addition of two number",
            "give code for addition of two numbers",
            "implement a function that reverses a string",
            "fix this bug in the loop",
        ],
    )
    def test_intent_plus_artifact_is_code(self, prompt):
        category, _ = classify(chat_body(prompt))
        assert category == "code"

    def test_intent_alone_is_not_code(self):
        """A request to write something is not a request to write code."""
        category, _ = classify(chat_body("write a letter to the vendor"))
        assert category == "general"

    def test_the_node_collision(self):
        """A bare "node" is ordinary networking vocabulary in this corpus."""
        category, _ = classify(chat_body("which node handles the traffic"))
        assert category == "general"

    def test_code_collocations_are_not_code(self):
        category, _ = classify(chat_body("what is the dress code for the visit"))
        assert category == "general"

    def test_the_reason_names_the_matched_signal(self):
        """The decision log is read to explain a route; "code signals in
        prompt" explains nothing about which word decided it."""
        _, reason = classify(chat_body("Write a Python function to parse this CSV"))
        assert "python" in reason.lower()


class TestClassifierFollowUpLookBack:
    """A bare follow-up may use the previous request. A question may not."""

    def test_bare_follow_up_inherits_the_previous_route(self):
        category, reason = classify(
            {
                "messages": [
                    {"role": "user", "content": "write a python script to parse logs"},
                    {"role": "user", "content": "fix it"},
                ]
            }
        )
        assert category == "code"
        assert "follow-up" in reason

    def test_a_question_is_never_classified_from_history(self):
        """The gate that stops the look-back reintroducing the original bug.

        `what is this pdf` names its own subject, so looking back would let
        the earlier code request decide the route all over again.
        """
        category, _ = classify(
            {
                "messages": [
                    {"role": "user", "content": "write a python script to parse logs"},
                    {"role": "user", "content": "what is this pdf"},
                ]
            }
        )
        assert category == "general"

    def test_assistant_text_is_never_the_fallback_source(self):
        """One step back, and only ever to a USER message."""
        category, _ = classify(
            {
                "messages": [
                    {"role": "assistant", "content": "here is the python script"},
                    {"role": "user", "content": "fix it"},
                ]
            }
        )
        assert category == "general"

    def test_no_user_text_at_all_still_uses_the_system_prompt(self):
        """Existing behaviour, restated now that scope changed: a system
        prompt alone is the only text there is."""
        category, _ = classify(
            {
                "messages": [
                    {"role": "system", "content": "write a python script"},
                ]
            }
        )
        assert category == "code"


# ── Registry ────────────────────────────────────────────────────────────────


class TestRegistry:
    def test_load_missing_file_returns_defaults(self, registry_file):
        routes = load_routes()
        assert routes["general"]
        assert routes["embedding"]

    def test_set_and_reload_model(self, registry_file):
        set_model("code", "qwen2.5-coder:3b")
        assert load_routes()["code"] == "qwen2.5-coder:3b"
        # Persisted as JSON on disk
        data = json.loads(registry_file.read_text(encoding="utf-8"))
        assert data["routes"]["code"] == "qwen2.5-coder:3b"

    def test_set_model_rejects_unknown_category(self, registry_file):
        with pytest.raises(ValueError):
            set_model("nonsense", "some-model")

    def test_is_registered_model(self, registry_file):
        set_model("code", "qwen2.5-coder:3b")
        assert is_registered_model("qwen2.5-coder:3b")
        assert not is_registered_model("unknown-model")

    def test_categories_for_model(self, registry_file):
        save_routes({"code": "m1", "general": "m2", "vision": "m1"})
        assert categories_for_model("m1") == ["code", "vision"]
        assert categories_for_model("m2") == ["general"]

    def test_set_tool_capability_persists(self, registry_file):
        save_routes({"general": "m1"})
        set_tool_capability("m1", True)
        assert load_tool_capable() == ["m1"]
        set_tool_capability("m1", False)
        assert load_tool_capable() == []

    def test_save_routes_preserves_tool_capable(self, registry_file):
        set_tool_capability("m1", True)
        save_routes({"general": "m2"})
        assert load_tool_capable() == ["m1"]


# ── Model selection ─────────────────────────────────────────────────────────


class TestPickModel:
    def test_auto_routes_code(self, registry_file):
        set_model("code", "coder-model")
        set_model("general", "general-model")
        pick = _pick_model(chat_body("refactor this Python function"))
        assert pick["model"] == "coder-model"
        assert pick["category"] == "code"

    def test_auto_routes_general(self, registry_file):
        set_model("code", "coder-model")
        set_model("general", "general-model")
        pick = _pick_model(chat_body("summarize this document"))
        assert pick["model"] == "general-model"

    def test_explicit_model_overrides(self, registry_file):
        set_model("general", "general-model")
        body = {"model": "general-model", "messages": [{"role": "user", "content": "hi"}]}
        pick = _pick_model(body)
        assert pick["category"] == "override"
        assert pick["model"] == "general-model"

    @staticmethod
    def _seed_local_models(connections_file, models):
        """Give the isolated `local` connection a discovered-model list."""
        connections_file.write_text(
            json.dumps(
                {
                    "connections": {
                        "local": {
                            "name": "Local Ollama",
                            "base_url": "http://localhost:11434",
                            "kind": "ollama",
                            "enabled": True,
                            "discovered_models": list(models),
                            "checked_at": "2026-09-20T00:00:00+00:00",
                            "error": None,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    def test_explicit_model_pinned_when_reachable_but_unrouted(
        self, registry_file, connections_file
    ):
        """U26: moving a route off a model must not make it unpinnable.

        The old check tested route *values* only, so once `code`/`general`
        moved elsewhere an explicit request for the sidelined model was
        silently answered by a different one — no error, no header.
        """
        set_model("general", "general-model")
        self._seed_local_models(
            connections_file, ["general-model", "sidelined-model"]
        )
        body = {
            "model": "sidelined-model",
            "messages": [{"role": "user", "content": "hi"}],
        }
        pick = _pick_model(body)
        assert pick["category"] == "override"
        assert pick["model"] == "sidelined-model"

    def test_explicit_model_absent_from_every_connection_is_not_pinned(
        self, registry_file, connections_file
    ):
        """Negative control for the air-gap property: reachability, not the
        mere asking, is what makes a model requestable."""
        set_model("general", "general-model")
        self._seed_local_models(connections_file, ["general-model"])
        body = {
            "model": "not-on-this-box",
            "messages": [{"role": "user", "content": "hi"}],
        }
        pick = _pick_model(body)
        assert pick["category"] != "override"
        assert pick["model"] == "general-model"

    def test_unrouted_category_falls_back_to_general(self, registry_file):
        save_routes({"general": "general-model"})
        pick = _pick_model(chat_body("describe the image"))
        # Vision has no model registered; falls back to general.
        assert pick["model"] == "general-model"

    def test_tools_request_rerouted_from_non_tool_model(self, registry_file):
        """A general prompt carrying tools must not go to a model without
        tool support — that fails the whole agent loop."""
        save_routes({"code": "coder", "general": "no-tools-model"})
        set_tool_capability("coder", True)
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "say hello"}],
            "tools": [{"type": "function", "function": {"name": "f"}}],
        }
        pick = _pick_model(body)
        assert pick["model"] == "coder"
        assert "lacks tool support" in pick["reason"]

    def test_tools_request_keeps_tool_capable_choice(self, registry_file):
        save_routes({"code": "coder", "general": "general-tools"})
        set_tool_capability("coder", True)
        set_tool_capability("general-tools", True)
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "say hello"}],
            "tools": [{"type": "function", "function": {"name": "f"}}],
        }
        pick = _pick_model(body)
        assert pick["model"] == "general-tools"

    def test_tools_request_without_any_capable_model_passes_through(self, registry_file):
        save_routes({"general": "no-tools-model"})
        body = {
            "model": "auto",
            "messages": [{"role": "user", "content": "say hello"}],
            "tools": [{"type": "function", "function": {"name": "f"}}],
        }
        pick = _pick_model(body)
        # No tool-capable alternative exists; keep the original choice.
        assert pick["model"] == "no-tools-model"

    def test_no_tools_request_uses_category_model(self, registry_file):
        save_routes({"code": "coder", "general": "no-tools-model"})
        set_tool_capability("coder", True)
        pick = _pick_model(chat_body("say hello"))
        assert pick["model"] == "no-tools-model"


# ── Decision log ────────────────────────────────────────────────────────────


class TestDecisionLog:
    def test_record_decision_appends_jsonl(self, decisions_file):
        record_decision(
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "kind": "chat",
                "category": "code",
                "model": "m1",
                "reason": "test",
                "prompt": "x",
            }
        )
        lines = decisions_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["model"] == "m1"


# ── API endpoints ───────────────────────────────────────────────────────────


class TestEndpoints:
    def test_models_lists_registered_models(self, client, registry_file):
        save_routes({"code": "model-a", "general": "model-b", "embedding": "model-c"})
        response = client.get("/v1/models")
        assert response.status_code == 200
        ids = [m["id"] for m in response.json()["data"]]
        assert set(ids) == {"model-a", "model-b", "model-c"}

    def test_decisions_endpoint_returns_recent(self, client, decisions_file):
        record_decision(
            {"timestamp": "t", "kind": "chat", "category": "code", "model": "m", "reason": "r", "prompt": "p"}
        )
        response = client.get("/router/decisions")
        assert response.status_code == 200
        decisions = response.json()["decisions"]
        assert any(d["model"] == "m" for d in decisions)

    def test_dashboard_served(self, client):
        response = client.get("/")
        assert response.status_code == 200
        assert "Opal Model Router" in response.text
