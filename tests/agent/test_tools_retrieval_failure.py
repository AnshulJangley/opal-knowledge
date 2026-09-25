"""An outage must never masquerade as an empty result.

Every retrieval tool used to catch all exceptions, log them, and return `[]`
(or `None`, or a success-shaped dict), so a dead database reached the caller as
"nothing relevant found" and the route answered HTTP 200 with zero results. An
outage and a genuine miss were indistinguishable.

The tools now raise `RetrievalUnavailableError` instead. An empty result keeps
meaning "the search ran and matched nothing", which is why the negative control
tests below matter as much as the outage tests.
"""

from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import agent.api as api
import agent.tools as tools
from agent.tools import (
    DocumentInput,
    DocumentListInput,
    EntityRelationshipInput,
    EntityTimelineInput,
    GraphSearchInput,
    HybridSearchInput,
    RetrievalUnavailableError,
    VectorSearchInput,
    get_document_tool,
    get_entity_relationships_tool,
    get_entity_timeline_tool,
    graph_search_tool,
    hybrid_search_tool,
    list_documents_tool,
    vector_search_tool,
)

OUTAGE = RuntimeError("connection pool exhausted")
EMBEDDING = [0.0] * 768


def _broken(name: str):
    """Patch a store function imported into `agent.tools` so it raises."""
    return patch.object(tools, name, AsyncMock(side_effect=OUTAGE))


def _embedding_ok():
    return patch.object(tools, "generate_embedding", AsyncMock(return_value=EMBEDDING))


@pytest.mark.asyncio
async def test_vector_search_raises_on_outage():
    with _embedding_ok(), _broken("vector_search"):
        with pytest.raises(RetrievalUnavailableError):
            await vector_search_tool(VectorSearchInput(query="pump spec"))


@pytest.mark.asyncio
async def test_hybrid_search_raises_on_outage():
    with _embedding_ok(), _broken("hybrid_search"):
        with pytest.raises(RetrievalUnavailableError):
            await hybrid_search_tool(HybridSearchInput(query="pump spec"))


@pytest.mark.asyncio
async def test_graph_search_raises_on_outage():
    with _broken("search_knowledge_graph"):
        with pytest.raises(RetrievalUnavailableError):
            await graph_search_tool(GraphSearchInput(query="pump spec"))


@pytest.mark.asyncio
async def test_get_document_raises_on_outage():
    # `None` already means "no such document", so an outage must not return it.
    with _broken("get_document"):
        with pytest.raises(RetrievalUnavailableError):
            await get_document_tool(DocumentInput(document_id="doc-1"))


@pytest.mark.asyncio
async def test_list_documents_raises_on_outage():
    with _broken("list_documents"):
        with pytest.raises(RetrievalUnavailableError):
            await list_documents_tool(DocumentListInput())


@pytest.mark.asyncio
async def test_entity_relationships_raises_on_outage():
    with _broken("get_entity_relationships"):
        with pytest.raises(RetrievalUnavailableError):
            await get_entity_relationships_tool(
                EntityRelationshipInput(entity_name="ACME")
            )


@pytest.mark.asyncio
async def test_entity_timeline_raises_on_outage():
    with patch.object(
        tools.graph_client, "get_entity_timeline", AsyncMock(side_effect=OUTAGE)
    ):
        with pytest.raises(RetrievalUnavailableError):
            await get_entity_timeline_tool(EntityTimelineInput(entity_name="ACME"))


@pytest.mark.asyncio
async def test_bad_date_is_not_reported_as_an_outage():
    # A malformed date is bad input. Calling it "retrieval unavailable" would
    # send the caller chasing the database instead of the request.
    with patch.object(
        tools.graph_client, "get_entity_timeline", AsyncMock(return_value=[])
    ):
        with pytest.raises(ValueError):
            await get_entity_timeline_tool(
                EntityTimelineInput(entity_name="ACME", start_date="not-a-date")
            )


# --- Negative controls: an empty result is not a failure -------------------


@pytest.mark.asyncio
async def test_vector_search_empty_result_is_not_an_error():
    with _embedding_ok(), patch.object(tools, "vector_search", AsyncMock(return_value=[])):
        assert await vector_search_tool(VectorSearchInput(query="nothing")) == []


@pytest.mark.asyncio
async def test_list_documents_empty_result_is_not_an_error():
    with patch.object(tools, "list_documents", AsyncMock(return_value=[])):
        assert await list_documents_tool(DocumentListInput()) == []


@pytest.mark.asyncio
async def test_get_document_missing_is_still_none():
    with patch.object(tools, "get_document", AsyncMock(return_value=None)):
        assert await get_document_tool(DocumentInput(document_id="nope")) is None


# --- End to end: the outage reaches HTTP as a sanitized 500 ----------------


class TestOutageOverHttp:
    """D5 and D7 together: a real 500, carrying no internals.

    Before, an outage answered HTTP 200 with an empty result set *and* the
    driver's message was echoed back to the client.
    """

    WRAPPED = [
        ("/search/vector", "vector_search"),
        ("/search/graph", "search_knowledge_graph"),
        ("/search/hybrid", "hybrid_search"),
    ]

    @pytest.mark.parametrize("path,store", WRAPPED)
    def test_outage_is_a_500_without_internals(self, path, store):
        leak = 'asyncpg: relation "chunks" does not exist at 0x7fPo0l'
        client = TestClient(api.app, raise_server_exceptions=False)
        with patch.object(
            tools, "generate_embedding", AsyncMock(return_value=EMBEDDING)
        ), patch.object(tools, store, AsyncMock(side_effect=RuntimeError(leak))):
            response = client.post(path, json={"query": "pump spec"})

        assert response.status_code == 500, "an outage must not read as no results"
        body = response.text
        assert "asyncpg" not in body
        assert "chunks" not in body
        assert "0x7fPo0l" not in body
        assert "Incident" in body
