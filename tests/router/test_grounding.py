"""
Tests for router-side automatic document grounding (router/grounding.py).

All tests are offline: retrieval is stubbed, or exercised against an in-memory
``httpx.MockTransport`` — no network, no live opal.

The shared conftest marks the whole tree ``@pytest.mark.asyncio``; this module
neutralises that (``pytestmark = []``) and stays plain-sync, driving coroutines
with ``asyncio.run``, so it behaves identically whether or not pytest-asyncio
is installed.
"""

import asyncio
import json
import logging

import httpx
import pytest

from router import config
from router import grounding
from router.classifier import CATEGORY_CODE, CATEGORY_GENERAL

pytestmark = []


def _run(coro):
    return asyncio.run(coro)


def _conv(history=None, text="What does the corpus say about hybrid search?"):
    """A typical conversation: system prompt, optional history, fresh user turn."""
    msgs = [{"role": "system", "content": "You are a helpful assistant."}]
    if history:
        msgs.extend(history)
    msgs.append({"role": "user", "content": text})
    return msgs


def _retrieve_with(client, query):
    """Run ``retrieve`` and close the httpx client in the same event loop."""

    async def scenario():
        try:
            return await grounding.retrieve(query)
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def _tool_turn_history():
    """History ending right after a tool call, before its result comes back."""
    return [
        {"role": "user", "content": "List the top result."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        },
    ]


SAMPLE_RESULTS = [
    {
        "chunk_id": "c-1",
        "document_id": "d-1",
        "document_title": "Hybrid Search Notes",
        "content": "Hybrid search combines a dense vector index with a keyword "
        "index and fuses the two rankings.",
        "score": 0.91,
    },
    {
        "chunk_id": "c-2",
        "document_id": "d-1",
        "document_title": "Hybrid Search Notes",
        "content": "Rerankers can improve the fused list before it reaches the LLM.",
        "score": 0.82,
    },
]


class TestShouldGround:
    def test_fresh_conversational_question_grounds(self):
        ok, reason = grounding.should_ground(_conv(), CATEGORY_GENERAL)
        assert ok
        assert reason == ""

    def test_after_a_plain_answer_is_still_fresh(self):
        history = [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello! Ask me anything."},
        ]
        ok, _ = grounding.should_ground(_conv(history=history), CATEGORY_GENERAL)
        assert ok

    @pytest.mark.parametrize(
        "category", ["code", "vision", "embedding", "override"]
    )
    def test_non_conversational_categories_never_ground(self, category):
        ok, reason = grounding.should_ground(_conv(), category)
        assert not ok
        assert "not conversational" in reason

    def test_last_message_is_not_user(self):
        msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
        ok, _ = grounding.should_ground(msgs, CATEGORY_GENERAL)
        assert not ok

    def test_mid_tool_loop_tool_result_skipped(self):
        # Last turn is a fresh user question, but the model's previous turn
        # called a tool whose result has not yet returned — not grounded.
        history = _tool_turn_history()
        msgs = list(history) + [{"role": "user", "content": "now answer it"}]
        ok, reason = grounding.should_ground(msgs, CATEGORY_GENERAL)
        assert not ok
        assert "tool" in reason

    def test_tool_result_as_previous_message_skipped(self):
        msgs = [
            {"role": "user", "content": "do a search"},
            {"role": "assistant", "content": ""},
            {"role": "tool", "content": '{"hits": []}'},
            {"role": "user", "content": "continue"},
        ]
        ok, reason = grounding.should_ground(msgs, CATEGORY_GENERAL)
        assert not ok
        assert "tool result" in reason

    def test_empty_user_text_skipped(self):
        ok, _ = grounding.should_ground(_conv(text="   "), CATEGORY_GENERAL)
        assert not ok

    def test_image_content_skipped(self):
        msgs = [
            {"role": "user", "content": "what is in this picture"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "caption it"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
            },
        ]
        ok, reason = grounding.should_ground(msgs, CATEGORY_GENERAL)
        assert not ok
        assert "image" in reason

    def test_sentinel_already_present_skipped(self):
        msgs = _conv()
        msgs.insert(0, {"role": "system", "content": grounding.GROUNDING_SENTINEL})
        ok, reason = grounding.should_ground(msgs, CATEGORY_GENERAL)
        assert not ok
        assert "already present" in reason

    def test_empty_messages_skipped(self):
        ok, _ = grounding.should_ground([], CATEGORY_GENERAL)
        assert not ok


class TestRetrieve:
    def test_returns_none_on_http_error(self, monkeypatch):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
            timeout=5,
        )
        monkeypatch.setattr(grounding, "_get_client", lambda: client)
        assert _retrieve_with(client, "hybrid search") is None

    def test_returns_results_on_200(self, monkeypatch):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"results": SAMPLE_RESULTS}
                )
            ),
            timeout=5,
        )
        monkeypatch.setattr(grounding, "_get_client", lambda: client)
        results = _retrieve_with(client, "hybrid search")
        assert len(results) == 2
        assert results[0]["document_title"] == "Hybrid Search Notes"

    def test_returns_empty_when_body_has_no_results(self, monkeypatch):
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"other": 1})
            ),
            timeout=5,
        )
        monkeypatch.setattr(grounding, "_get_client", lambda: client)
        assert _retrieve_with(client, "nothing here") == []

    def test_timeout_returns_none_and_says_why(self, monkeypatch, caplog):
        """The regression this pins.

        A cold embedding model makes the knowledge base slower than the cap, and
        ``asyncio.TimeoutError`` carries NO message — so the old handler logged
        "Knowledge retrieval failed (request will be ungrounded): " with nothing
        after the colon. The failure was real, frequent and invisible. The log
        must name the duration and the knob that controls it.
        """

        async def slow(request):
            await asyncio.sleep(5)
            return httpx.Response(200, json={"results": []})

        client = httpx.AsyncClient(transport=httpx.MockTransport(slow), timeout=30)
        monkeypatch.setattr(grounding, "_get_client", lambda: client)
        monkeypatch.setattr(config, "GROUNDING_RETRIEVE_TIMEOUT", 0.5)

        with caplog.at_level(logging.WARNING):
            # Still ungrounded, never an exception — best-effort is the contract.
            assert _retrieve_with(client, "hybrid search") is None

        assert "timed out" in caplog.text
        assert "0.5s" in caplog.text
        assert "ROUTER_GROUNDING_RETRIEVE_TIMEOUT" in caplog.text

    def test_non_timeout_failure_names_the_exception_type(self, monkeypatch, caplog):
        """The generic handler must not log a bare message either."""
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(500)),
            timeout=5,
        )
        monkeypatch.setattr(grounding, "_get_client", lambda: client)

        with caplog.at_level(logging.WARNING):
            assert _retrieve_with(client, "hybrid search") is None

        # e.g. "HTTPStatusError: Server error '500 Internal Server Error'"
        assert "HTTPStatusError" in caplog.text

    def test_posts_the_expected_payload(self, monkeypatch):
        captured = {}

        def handler(request):
            captured["body"] = request.read()
            return httpx.Response(200, json={"results": []})

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=5
        )
        monkeypatch.setattr(grounding, "_get_client", lambda: client)
        _retrieve_with(client, "a tiny query")
        payload = json.loads(captured["body"])
        assert payload["query"] == "a tiny query"
        assert payload["limit"] == config.GROUNDING_LIMIT


class TestBuildKnowledgeBlock:
    def test_builds_headers_and_wraps_sentinel(self):
        block = grounding.build_knowledge_block(SAMPLE_RESULTS)
        assert block is not None
        assert block.startswith(grounding.GROUNDING_SENTINEL)
        assert block.rstrip().endswith(grounding.GROUNDING_CLOSE)
        assert "## Hybrid Search Notes" in block
        assert "dense vector index" in block

    def test_respects_char_budget(self):
        long_result = [
            {
                "document_title": "Doc",
                "content": "x" * 4000,
            }
        ]
        block = grounding.build_knowledge_block(long_result, budget_chars=2000)
        # Only the trimmed body ("x" * ~1196 from _MAX_CHARS_PER_DOC) plus head
        # + close gets through; the 4000-char original must not.
        assert len(block) < 4000
        assert "x" * 4000 not in block

    def test_returns_none_when_no_usable_text(self):
        results = [{"document_title": "Empty", "content": "  \n  "}]
        assert grounding.build_knowledge_block(results) is None

    def test_returns_none_for_empty_results(self):
        assert grounding.build_knowledge_block([]) is None

    def test_falls_back_to_document_id_title(self):
        block = grounding.build_knowledge_block(
            [{"document_id": "d-9", "content": "hello world"}]
        )
        assert "## d-9" in block


class TestPrepareGroundedMessages:
    @pytest.fixture
    def stub_retrieve(self, monkeypatch):
        async def fake(query):
            return list(SAMPLE_RESULTS)

        monkeypatch.setattr(grounding, "retrieve", fake)

    def test_inserts_knowledge_before_last_user(self, stub_retrieve):
        history = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "ok"},
        ]
        msgs = _conv(history=history)
        original_len = len(msgs)
        prepared, info = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_GENERAL)
        )
        assert len(prepared) == original_len + 1
        assert prepared[-1]["role"] == "user"
        assert prepared[-1]["content"] == "What does the corpus say about hybrid search?"
        # The <KNOWLEDGE> block sits immediately before that final user turn.
        assert prepared[-2]["role"] == "system"
        assert grounding.GROUNDING_SENTINEL in prepared[-2]["content"]
        # Input list is untouched (grounding copies, never mutates).
        assert len(msgs) == original_len

    def test_info_reports_documents(self, stub_retrieve):
        _, info = _run(
            grounding.prepare_grounded_messages(_conv(), CATEGORY_GENERAL)
        )
        assert info["triggered"] is True
        assert info["retrieved"] == 2
        assert info["documents"][0]["title"] == "Hybrid Search Notes"
        assert info["query"]

    def test_fieldline_failure_forwards_ungrounded(self, monkeypatch):
        async def fake(query):
            return None  # opal down / slow

        monkeypatch.setattr(grounding, "retrieve", fake)
        msgs = _conv()
        prepared, info = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_GENERAL)
        )
        assert prepared == msgs  # unchanged copy
        assert info["triggered"] is True
        assert info["retrieved"] == 0

    def test_no_results_is_ungrounded(self, monkeypatch):
        async def fake(query):
            return []

        monkeypatch.setattr(grounding, "retrieve", fake)
        prepared, info = _run(
            grounding.prepare_grounded_messages(_conv(), CATEGORY_GENERAL)
        )
        assert info["retrieved"] == 0
        assert prepared[-1]["role"] == "user"
        # Nothing injected: still exactly the original two messages.
        assert len(prepared) == 2

    def test_non_general_category_not_attempted(self, monkeypatch):
        calls = []

        async def fake(query):
            calls.append(query)
            return list(SAMPLE_RESULTS)

        monkeypatch.setattr(grounding, "retrieve", fake)
        msgs = _conv()
        prepared, info = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_CODE)
        )
        assert prepared == msgs
        assert info is None
        assert calls == []  # retrieve never fired

    def test_mid_tool_loop_not_attempted(self, monkeypatch):
        calls = []

        async def fake(query):
            calls.append(query)
            return list(SAMPLE_RESULTS)

        monkeypatch.setattr(grounding, "retrieve", fake)
        msgs = list(_tool_turn_history()) + [{"role": "user", "content": "go on"}]
        prepared, info = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_GENERAL)
        )
        assert info is None
        assert calls == []

    def test_disabled_returns_unchanged(self, monkeypatch):
        monkeypatch.setattr(config, "ROUTER_GROUNDING_ENABLED", False)
        calls = []

        async def fake(query):
            calls.append(query)
            return list(SAMPLE_RESULTS)

        monkeypatch.setattr(grounding, "retrieve", fake)
        msgs = _conv()
        prepared, info = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_GENERAL)
        )
        assert prepared == msgs
        assert info is None
        assert calls == []

    def test_single_message_inserts_at_start(self, stub_retrieve):
        msgs = [{"role": "user", "content": "just one message"}]
        prepared, _ = _run(
            grounding.prepare_grounded_messages(msgs, CATEGORY_GENERAL)
        )
        assert len(prepared) == 2
        assert prepared[0]["role"] == "system"
        assert grounding.GROUNDING_SENTINEL in prepared[0]["content"]
        assert prepared[1]["content"] == "just one message"


class TestKnowledgeBlockDoesNotScriptARefusal:
    """
    The block used to instruct: "If they do not answer the question, say the
    knowledge base has nothing relevant rather than guessing."

    A local 4B model obeyed it literally. Asked to compute the power in a 47
    ohm resistor, it replied with that sentence and nothing else — the entire
    answer, to a question the knowledge base was never going to cover. The
    intent was right (never present a guess as sourced); writing it as words
    to say turned it into a script.

    These assertions are about the WORDING because the wording is the bug.
    """

    def _block(self):
        return grounding.build_knowledge_block(
            [{"document_title": "SOP-1", "content": "Valves are inspected yearly."}],
            budget_chars=6000,
        )

    def test_does_not_tell_the_model_to_recite_a_refusal(self):
        block = self._block()

        assert "say the knowledge base has nothing relevant" not in block.lower()

    def test_explicitly_allows_answering_from_general_knowledge(self):
        # Without this, a question the corpus does not cover gets refused
        # rather than answered - which is how a resistor calculation came back
        # as a statement about the knowledge base.
        block = self._block().lower()

        assert "general knowledge" in block
        assert "never refuse a question" in block

    def test_still_forbids_presenting_general_knowledge_as_sourced(self):
        # The rule the original wording existed to enforce, kept.
        block = self._block().lower()

        assert "not coming from the knowledge base" in block
        assert "cited" in block or "cite these" in block

    def test_gives_no_usable_block_when_every_hit_is_blank(self):
        # Unchanged behaviour: no text means no block, not an empty one.
        assert grounding.build_knowledge_block(
            [{"document_title": "x", "content": "   "}], budget_chars=100
        ) is None
