"""
Tests for the rule-mode knowledge graph build (roadmap item 16).

Covers the deterministic planner (agent/graph_plan.py) and the extractors
that feed it (ingestion/graph_builder.py). Everything here is offline and
deterministic: no Neo4j, no graphiti_core, no LLM. The planner is pure
Python (stdlib only); the extractor tests only touch the keyword lexicons.

The uuid literals in TestUuidScheme lock the scheme that is already in the
live graph — entity nodes were written as uuid5("agni:entity:<label>:<name>")
with the display name, so changing that derivation here would silently fork
new ingests against the existing 88-node corpus. These tests are the guard.
"""

import pytest

from agent.graph_plan import (
    clean_entity_name,
    document_uuid,
    entity_uuid,
    mentions_uuid,
    relates_to_uuid,
    plan_deterministic_document,
)
from ingestion.graph_builder import GraphBuilder
from ingestion.chunker import ChunkingConfig, create_chunker

pytestmark = []  # plain sync tests (mirrors tests/agent/test_agent_egress.py)


def _chunks():
    """Three chunks exercising dedup, cross-chunk co-occurrence and weights."""
    return [
        {
            "index": 0,
            "entities": {
                "companies": ["Google", "Microsoft"],
                "technologies": ["AI", "LLM"],
                "people": ["Sam Altman"],
                "locations": [],
            },
        },
        {
            "index": 1,
            "entities": {
                "companies": ["Google"],
                "technologies": [],
                "people": [],
                "locations": ["Silicon Valley"],
            },
        },
        {
            "index": 2,
            "entities": {
                "companies": ["Microsoft", "Apple"],
                "technologies": ["AI"],
                "people": [],
                "locations": [],
            },
        },
    ]


class TestCleanEntityName:
    """Display-name cleaning rules for entity nodes."""

    def test_collapses_whitespace(self):
        assert clean_entity_name("  Google   Cloud ") == "Google Cloud"

    def test_rejects_empty_and_whitespace_only(self):
        assert clean_entity_name("") == ""
        assert clean_entity_name("   ") == ""

    def test_rejects_non_string(self):
        assert clean_entity_name(None) == ""
        assert clean_entity_name(42) == ""

    def test_rejects_overlong(self):
        assert clean_entity_name("x" * 201) == ""
        assert clean_entity_name("x" * 200) == "x" * 200


class TestUuidScheme:
    """The uuid derivation must stay identical to the live-graph scheme."""

    def test_entity_uuid_matches_live_scheme(self):
        # Written to Neo4j as uuid5("agni:entity:Company:Google"); changing
        # this string would fork every new ingest against existing nodes.
        assert entity_uuid("Company", "Google") == (
            "a2f7abbd-1f91-57ab-837b-6da18f47bf9f"
        )

    def test_document_uuid_matches_live_scheme(self):
        # Same scheme used by agent/api.py:1022 (tombstone delete) and the
        # live :Document nodes.
        assert document_uuid("example.md") == (
            "efda1806-b007-5b02-a17e-70f387a80cb5"
        )

    def test_uuid_helpers_are_deterministic(self):
        assert entity_uuid("Company", "Google") == entity_uuid("Company", "Google")
        assert mentions_uuid("d", "e") == mentions_uuid("d", "e")
        assert relates_to_uuid("d", "a", "b") == relates_to_uuid("d", "a", "b")

    def test_entity_uuid_embeds_label_and_name(self):
        # Same name under a different label must not collide.
        assert entity_uuid("Company", "Google") != entity_uuid("Technology", "Google")
        assert entity_uuid("Person", "Sam Altman") != entity_uuid("Company", "Sam Altman")


class TestPlanDeterminism:
    """Same input -> identical plan; re-ingest -> same uuids (MERGE)."""

    def test_same_input_same_plan(self):
        a = plan_deterministic_document("example.md", "Example", _chunks())
        b = plan_deterministic_document("example.md", "Example", _chunks())
        assert a == b

    def test_chunk_order_does_not_change_graph_topology(self):
        chunks = _chunks()
        forward = plan_deterministic_document("x.md", "X", chunks)
        backward = plan_deterministic_document("x.md", "X", list(reversed(chunks)))

        def topology(plan):
            return {
                "entities": {
                    (e["label"], e["name"]) for e in plan["entities"]
                },
                "relates_to": {
                    (r["a_uuid"], r["b_uuid"], r["weight"]) for r in plan["relates_to"]
                },
                "mentions": {m["rel_uuid"] for m in plan["mentions"]},
            }

        assert topology(forward) == topology(backward)

    def test_entities_deduped_across_chunks_and_documents(self):
        # Google appears in chunks 0 and 1 -> exactly one entity row.
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        googles = [e for e in plan["entities"] if e["name"] == "Google"]
        assert len(googles) == 1
        assert googles[0]["label"] == "Company"
        assert googles[0]["uuid"] == entity_uuid("Company", "Google")


class TestPlanEdges:
    """MENTIONS and RELATES_TO construction."""

    def test_mentions_first_chunk_index(self):
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        mention_by_entity = {m["uuid"]: m for m in plan["mentions"]}
        google = entity_uuid("Company", "Google")
        valley = entity_uuid("Location", "Silicon Valley")
        assert mention_by_entity[google]["chunk_index"] == 0
        assert mention_by_entity[valley]["chunk_index"] == 1
        assert plan["stats"]["mentions"] == 7  # one per unique entity

    def test_mentions_rel_uuid_derivation(self):
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        google = entity_uuid("Company", "Google")
        google_mention = next(m for m in plan["mentions"] if m["uuid"] == google)
        assert google_mention["rel_uuid"] == mentions_uuid(
            plan["document"]["uuid"], google
        )

    def test_relates_to_created_for_co_occurrence(self):
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        google = entity_uuid("Company", "Google")
        microsoft = entity_uuid("Company", "Microsoft")
        pair = next(
            r
            for r in plan["relates_to"]
            if {r["a_uuid"], r["b_uuid"]} == {google, microsoft}
        )
        assert pair["weight"] == 1  # co-occur only in chunk 0

    def test_relates_to_weight_counts_chunks(self):
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        microsoft = entity_uuid("Company", "Microsoft")
        ai = entity_uuid("Technology", "AI")
        pair = next(
            r
            for r in plan["relates_to"]
            if {r["a_uuid"], r["b_uuid"]} == {microsoft, ai}
        )
        assert pair["weight"] == 2  # chunks 0 and 2

    def test_relates_to_pairs_are_ordered(self):
        plan = plan_deterministic_document("example.md", "Example", _chunks())
        for r in plan["relates_to"]:
            assert r["a_uuid"] < r["b_uuid"]

    def test_single_entity_chunk_has_no_self_edges(self):
        chunks = [
            {
                "index": 0,
                "entities": {"companies": ["Apple"], "technologies": [],
                             "people": [], "locations": []},
            }
        ]
        plan = plan_deterministic_document("solo.md", "Solo", chunks)
        assert plan["stats"]["entities"] == 1
        assert plan["stats"]["relates_to"] == 0

    def test_empty_document_plan(self):
        plan = plan_deterministic_document("empty.md", "Empty", [])
        assert plan["stats"]["entities"] == 0
        assert plan["stats"]["mentions"] == 0
        assert plan["stats"]["relates_to"] == 0
        assert plan["stats"]["chunks_processed"] == 0
        assert plan["document"]["uuid"] == document_uuid("empty.md")

    def test_unknown_entity_bucket_is_ignored(self):
        chunks = [
            {
                "index": 0,
                "entities": {"misc": ["NotARealBucket"], "companies": ["Apple"],
                             "technologies": [], "people": [], "locations": []},
            }
        ]
        plan = plan_deterministic_document("b.md", "B", chunks)
        assert plan["stats"]["entities"] == 1
        assert [e["name"] for e in plan["entities"]] == ["Apple"]

    def test_document_name_derived_from_title(self):
        plan = plan_deterministic_document("src.md", "Nice Title", _chunks())
        assert plan["document"]["name"] == "Nice Title"
        # The uuid key uses the source; the display name the title.
        assert plan["document"]["uuid"] == document_uuid("src.md")
        assert plan["document"]["source"] == "src.md"


class TestNoEntitiesFlagHonoursItsName:
    """U23: ``--no-entities`` must actually keep the entity layer out.

    It used to skip only the explicit extraction pass; the rule-mode writer then
    re-derived the same keyword entities from the chunk text, so the graph came
    out identical and the flag did nothing.
    """

    @staticmethod
    async def _chunks():
        config = ChunkingConfig(
            chunk_size=500, chunk_overlap=0, use_semantic_splitting=False
        )
        return await create_chunker(config).chunk_document(
            content=(
                "Google and Microsoft compete on AI. "
                "Nvidia ships chips from Silicon Valley. "
                "Google and Apple both build models. "
                "Microsoft and Nvidia partner on data-centre silicon. "
                "Sam Altman leads OpenAI, which Microsoft backs heavily."
            ),
            title="Doc",
            source="doc.md",
        )

    @staticmethod
    def _capturing_builder():
        builder = GraphBuilder()
        captured: dict = {}

        async def fake_add(**kwargs):
            captured.update(kwargs)
            return {"nodes_created": 1, "relationships_created": 0, "errors": []}

        builder.graph_client.add_deterministic_document = fake_add
        return builder, captured

    @pytest.mark.asyncio
    async def test_no_entities_sends_an_empty_entity_map(self):
        builder, captured = self._capturing_builder()

        await builder._add_document_rule(
            await self._chunks(), "Doc", "doc.md", include_entities=False
        )

        assert captured["chunks_entities"]
        assert all(not chunk["entities"] for chunk in captured["chunks_entities"])

    @pytest.mark.asyncio
    async def test_default_still_derives_entities(self):
        # Negative control: the default path must keep the layer the graph is
        # built around, or this "fix" would have quietly emptied it.
        builder, captured = self._capturing_builder()

        await builder._add_document_rule(await self._chunks(), "Doc", "doc.md")

        assert any(chunk["entities"] for chunk in captured["chunks_entities"])


class TestCaseInsensitiveExtractors:
    """The recall fix: people/locations match regardless of text casing."""

    def _builder(self):
        return GraphBuilder()

    def test_people_lowercase_text(self):
        # Old behaviour (case-sensitive `person in text`) missed this entirely.
        assert self._builder()._extract_people(
            "jensen huang is the ceo of nvidia"
        ) == ["Jensen Huang"]

    def test_people_mixed_case_dedupe(self):
        assert self._builder()._extract_people(
            "Elon Musk and elon musk both"
        ) == ["Elon Musk"]

    def test_locations_lowercase_text(self):
        assert self._builder()._extract_locations(
            "headquartered in silicon valley"
        ) == ["Silicon Valley"]

    def test_companies_remain_word_boundary_matched(self):
        # "Google" inside "Googlesearch" must NOT extract.
        assert self._builder()._extract_companies(
            "googlesearch is not a match"
        ) == []
        assert self._builder()._extract_companies(
            "google's search"  # apostrophe keeps the word boundary
        ) == ["Google"]

    def test_extractors_return_sorted(self):
        builder = self._builder()
        assert builder._extract_companies("Microsoft, Apple, Google") == [
            "Apple",
            "Google",
            "Microsoft",
        ]
        assert builder._extract_technologies("LLM and AI and GPT") == [
            "AI",
            "GPT",
            "LLM",
        ]
        assert builder._extract_people("Sam Altman, Elon Musk") == [
            "Elon Musk",
            "Sam Altman",
        ]
        assert builder._extract_locations("London and Tokyo") == [
            "London",
            "Tokyo",
        ]
