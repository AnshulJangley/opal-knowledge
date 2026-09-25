"""
Tools for the Pydantic AI agent.
"""

import os
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime
import asyncio

from pydantic import BaseModel, Field, model_validator
from dotenv import load_dotenv

from .db_utils import (
    vector_search,
    hybrid_search,
    get_document,
    list_documents,
    get_document_chunks
)
from .graph_utils import (
    search_knowledge_graph,
    get_entity_relationships,
    graph_client
)
from .models import ChunkResult, GraphSearchResult, DocumentMetadata
from .providers import get_embedding_client, get_embedding_model

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)

# Initialize embedding client with flexible provider
embedding_client = get_embedding_client()
EMBEDDING_MODEL = get_embedding_model()


# Relevance floor for hybrid search (OPAL_HYBRID_MIN_SCORE).
#
# hybrid_search() returns its best match_count rows whenever the corpus is
# non-empty, so before this floor existed a question the corpus cannot answer
# ("What is the capital of France and its population?", or the nonsense string
# "zzzqqq xylophonic nonsense token") came back as 5 confident-looking hits at
# ~0.30-0.34 and the pipeline had no way to say "I don't know".
#
# Measured on the live corpus (254 chunks, nomic-embed-text, text_weight 0.3):
#   in-corpus questions   -> best fused hit 0.85-1.27; clearly relevant hits
#                            band together at 0.69 and above
#   out-of-corpus queries -> best fused hit 0.27-0.40, nothing above 0.41
# 0.45 sits in that gap with headroom on the junk side. It is also the point
# where the fused score means "semantically related even with no keyword
# overlap at all": with text_similarity 0 the fused score is 0.7*vector, so
# 0.45 corresponds to a cosine similarity of ~0.64 — the boundary
# nomic-embed-text draws between related and unrelated text. It is deliberately
# conservative: a false "nothing relevant" is worse than one weak extra hit,
# and a strong keyword match still lifts a chunk over the floor through the
# text term.
#
# Set OPAL_HYBRID_MIN_SCORE=0 to restore the old "always return match_count
# rows" behaviour. Read per call, so it can be changed without a code change.
DEFAULT_HYBRID_MIN_SCORE = 0.45


def hybrid_min_score() -> float:
    """The configured hybrid relevance floor (OPAL_HYBRID_MIN_SCORE).

    Falls back to the default — with a warning — when the value is missing,
    unparseable, or outside 0.0-1.0, so a typo in .env can never silently
    disable or over-tighten retrieval.
    """
    raw = os.getenv("OPAL_HYBRID_MIN_SCORE", "")
    if not raw or not raw.strip():
        return DEFAULT_HYBRID_MIN_SCORE
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "OPAL_HYBRID_MIN_SCORE=%r is not a number; using default %s",
            raw, DEFAULT_HYBRID_MIN_SCORE,
        )
        return DEFAULT_HYBRID_MIN_SCORE
    if not 0.0 <= value <= 1.0:
        logger.warning(
            "OPAL_HYBRID_MIN_SCORE=%r is outside 0.0-1.0; using default %s",
            raw, DEFAULT_HYBRID_MIN_SCORE,
        )
        return DEFAULT_HYBRID_MIN_SCORE
    return value


class RetrievalUnavailableError(RuntimeError):
    """Retrieval could not be performed at all.

    Raised when the retrieval path itself failed — the database is unreachable,
    the embedding service is down, the connection dropped, the statement
    errored — as opposed to a query that ran fine and legitimately matched
    nothing.

    The two used to be indistinguishable: the search tools caught every
    exception, logged it, and returned ``[]``, so an outage reached the caller
    as a perfectly normal empty result and the route answered HTTP 200 with
    ``{"results": [], "total_results": 0}``. Downstream, the router recorded
    ``retrieved: 0, reason: "fieldline_unavailable_or_empty"`` and the agent,
    obeying its own directive to say so rather than guess, told the user the
    knowledge base had nothing relevant — an infrastructure outage reported to
    the user as a fact about their corpus.

    Raising instead lets the existing route handlers do what they already do
    for every other failure (``HTTPException(status_code=500)``), so an outage
    surfaces as an error and an empty result set keeps returning ``[]``.
    """


async def generate_embedding(text: str) -> List[float]:
    """
    Generate embedding for text using OpenAI.
    
    Args:
        text: Text to embed
    
    Returns:
        Embedding vector
    """
    try:
        response = await embedding_client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=text
        )
        return response.data[0].embedding
    except Exception as e:
        logger.error(f"Failed to generate embedding: {e}")
        raise


# Tool Input Models
class _SearchLimitInput(BaseModel):
    """Shared query/limit shape for the search tools.

    ``match_count`` is accepted as a synonym for ``limit`` — that is the name
    the retrieval SQL uses (``hybrid_search(query_embedding, query_text,
    match_count, text_weight)``) and the name a caller reaches for. It was not
    a field here, so a caller that set it (a live test asking for
    ``match_count: 3``) was silently ignored by Pydantic and got the ``limit``
    default of 10 instead. An explicit ``limit`` wins when both are given.
    """

    query: str = Field(..., description="Search query")
    limit: int = Field(default=10, description="Maximum number of results")

    @model_validator(mode="before")
    @classmethod
    def _accept_match_count(cls, data):
        """Map a ``match_count`` argument onto ``limit`` (SQL's name for it)."""
        if isinstance(data, dict) and "limit" not in data and data.get("match_count") is not None:
            data = {**data, "limit": data["match_count"]}
        return data

    def effective_limit(self) -> int:
        """Result count to ask for, clamped to the documented 1-50 range.

        The API's SearchRequest already enforces 1-50, but this model is also
        constructed directly (tests, scripts, the agent tools) where nothing
        bounds it. Clamping here keeps the retrieval call inside the range the
        tool docstrings promise instead of letting a stray 0 or 5000 through.
        """
        return min(50, max(1, int(self.limit)))


class VectorSearchInput(_SearchLimitInput):
    """Input for vector search tool."""


class GraphSearchInput(BaseModel):
    """Input for graph search tool."""
    query: str = Field(..., description="Search query")


class HybridSearchInput(_SearchLimitInput):
    """Input for hybrid search tool."""
    text_weight: float = Field(default=0.3, description="Weight for text similarity (0-1)")


class DocumentInput(BaseModel):
    """Input for document retrieval."""
    document_id: str = Field(..., description="Document ID to retrieve")


class DocumentListInput(BaseModel):
    """Input for listing documents."""
    limit: int = Field(default=20, description="Maximum number of documents")
    offset: int = Field(default=0, description="Number of documents to skip")


class EntityRelationshipInput(BaseModel):
    """Input for entity relationship query."""
    entity_name: str = Field(..., description="Name of the entity")
    depth: int = Field(default=2, description="Maximum traversal depth")


class EntityTimelineInput(BaseModel):
    """Input for entity timeline query."""
    entity_name: str = Field(..., description="Name of the entity")
    start_date: Optional[str] = Field(None, description="Start date (ISO format)")
    end_date: Optional[str] = Field(None, description="End date (ISO format)")


# Tool Implementation Functions
async def vector_search_tool(input_data: VectorSearchInput) -> List[ChunkResult]:
    """
    Perform vector similarity search.

    Args:
        input_data: Search parameters

    Returns:
        List of matching chunks

    Raises:
        RetrievalUnavailableError: the search could not be performed (database
            or embedding service unreachable, statement failed). An empty list
            means the search ran and matched nothing — never that it failed.
    """
    try:
        # Generate embedding for the query
        embedding = await generate_embedding(input_data.query)

        # Perform vector search
        results = await vector_search(
            embedding=embedding,
            limit=input_data.effective_limit()
        )

        # Convert to ChunkResult models
        return [
            ChunkResult(
                chunk_id=str(r["chunk_id"]),
                document_id=str(r["document_id"]),
                content=r["content"],
                score=r["similarity"],
                metadata=r["metadata"],
                document_title=r["document_title"],
                document_source=r["document_source"]
            )
            for r in results
        ]

    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # Never downgrade an outage to "no results": the caller (and the user)
        # cannot tell the two apart once it is an empty list. The route handlers
        # already turn this into a 500.
        logger.error(
            "Vector search FAILED (infrastructure error, NOT an empty result): "
            "%s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Vector search unavailable: {type(e).__name__}: {e}"
        ) from e


async def graph_search_tool(input_data: GraphSearchInput) -> List[GraphSearchResult]:
    """
    Search the knowledge graph.

    Args:
        input_data: Search parameters

    Returns:
        List of graph search results

    Raises:
        RetrievalUnavailableError: the search could not be performed (graph
            database unreachable, query failed). An empty list means the search
            ran and matched nothing — never that it failed.
    """
    try:
        results = await search_knowledge_graph(
            query=input_data.query
        )

        # Convert to GraphSearchResult models
        return [
            GraphSearchResult(
                fact=r["fact"],
                uuid=r["uuid"],
                valid_at=r.get("valid_at"),
                invalid_at=r.get("invalid_at"),
                source_node_uuid=r.get("source_node_uuid")
            )
            for r in results
        ]

    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # An outage must not reach the caller as "the graph has nothing about
        # this". See RetrievalUnavailableError.
        logger.error(
            "Graph search FAILED (infrastructure error, NOT an empty result): "
            "%s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Graph search unavailable: {type(e).__name__}: {e}"
        ) from e


async def hybrid_search_tool(input_data: HybridSearchInput) -> List[ChunkResult]:
    """
    Perform hybrid search (vector + keyword).

    Args:
        input_data: Search parameters

    Returns:
        List of matching chunks, best first, at most ``limit`` of them, each
        scoring at least OPAL_HYBRID_MIN_SCORE.

    Raises:
        RetrievalUnavailableError: the search could not be performed (database
            or embedding service unreachable, statement failed). An empty list
            means the search ran and nothing in the corpus was relevant enough
            — never that it failed.
    """
    limit = input_data.effective_limit()

    try:
        # Generate embedding for the query
        embedding = await generate_embedding(input_data.query)

        # Perform hybrid search
        results = await hybrid_search(
            embedding=embedding,
            query_text=input_data.query,
            limit=limit,
            text_weight=input_data.text_weight
        )

        # Convert to ChunkResult models
        candidates = [
            ChunkResult(
                chunk_id=str(r["chunk_id"]),
                document_id=str(r["document_id"]),
                content=r["content"],
                score=r["combined_score"],
                metadata=r["metadata"],
                document_title=r["document_title"],
                document_source=r["document_source"]
            )
            for r in results
        ]

    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # An outage must not reach the caller as "the knowledge base has
        # nothing relevant". See RetrievalUnavailableError.
        logger.error(
            "Hybrid search FAILED (infrastructure error, NOT an empty result): "
            "%s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Hybrid search unavailable: {type(e).__name__}: {e}"
        ) from e

    # Relevance floor: hybrid_search() returns its best `limit` rows whenever
    # the corpus is non-empty, so without this the corpus answers every
    # question — including ones it cannot answer — with confident-looking hits.
    # Applied here rather than in SQL because the floor is a deployment
    # setting and the SQL function's 4-argument signature has to stay stable
    # (see DEFAULT_HYBRID_MIN_SCORE). Ordering is by combined score, so
    # dropping the tail cannot hide a better row: nothing outside the returned
    # set scores higher than something inside it.
    min_score = hybrid_min_score()
    kept = [r for r in candidates if r.score >= min_score]

    if candidates and not kept:
        logger.info(
            "Hybrid search matched %s chunk(s) but none reached "
            "OPAL_HYBRID_MIN_SCORE=%s (best %.4f) — reporting no relevant "
            "documents for %r",
            len(candidates), min_score, candidates[0].score, input_data.query,
        )
    elif len(kept) < len(candidates):
        logger.debug(
            "Hybrid search dropped %s of %s candidate(s) below "
            "OPAL_HYBRID_MIN_SCORE=%s",
            len(candidates) - len(kept), len(candidates), min_score,
        )

    # match_count is a bound, not a hint: never hand back more rows than asked.
    return kept[:limit]


async def get_document_tool(input_data: DocumentInput) -> Optional[Dict[str, Any]]:
    """
    Retrieve a complete document.
    
    Args:
        input_data: Document retrieval parameters
    
    Returns:
        Document data or None

    Raises:
        RetrievalUnavailableError: the document could not be looked up. `None`
            means the document does not exist — never that the lookup failed.
    """
    try:
        document = await get_document(input_data.document_id)
        
        if document:
            # Also get all chunks for the document
            chunks = await get_document_chunks(input_data.document_id)
            document["chunks"] = chunks
        
        return document
        
    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # `None` means "no such document", so an outage must not return None:
        # the caller cannot tell "not found" from "could not look".
        logger.error(
            "Document retrieval FAILED (infrastructure error, NOT a missing "
            "document): %s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Document retrieval unavailable: {type(e).__name__}: {e}"
        ) from e


async def list_documents_tool(input_data: DocumentListInput) -> List[DocumentMetadata]:
    """
    List available documents.
    
    Args:
        input_data: Listing parameters
    
    Returns:
        List of document metadata

    Raises:
        RetrievalUnavailableError: the listing could not be performed. An empty
            list means the corpus is empty — never that the listing failed.
    """
    try:
        documents = await list_documents(
            limit=input_data.limit,
            offset=input_data.offset
        )
        
        # Convert to DocumentMetadata models
        return [
            DocumentMetadata(
                id=d["id"],
                title=d["title"],
                source=d["source"],
                metadata=d["metadata"],
                created_at=datetime.fromisoformat(d["created_at"]),
                updated_at=datetime.fromisoformat(d["updated_at"]),
                chunk_count=d.get("chunk_count")
            )
            for d in documents
        ]
        
    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # An outage must not reach the caller as "the corpus is empty".
        logger.error(
            "Document listing FAILED (infrastructure error, NOT an empty "
            "corpus): %s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Document listing unavailable: {type(e).__name__}: {e}"
        ) from e


async def get_entity_relationships_tool(input_data: EntityRelationshipInput) -> Dict[str, Any]:
    """
    Get relationships for an entity.
    
    Args:
        input_data: Entity relationship parameters
    
    Returns:
        Entity relationships

    Raises:
        RetrievalUnavailableError: the query could not be performed. An entity
            that genuinely has no relationships is not an error.
    """
    try:
        return await get_entity_relationships(
            entity=input_data.entity_name,
            depth=input_data.depth
        )
        
    except RetrievalUnavailableError:
        raise
    except Exception as e:
        # Previously returned a success-shaped dict carrying an `error` key -
        # and leaked the raw exception text with it. Raise instead, so a caller
        # can tell this from an entity that genuinely has no relationships.
        logger.error(
            "Entity relationship query FAILED (infrastructure error, NOT an "
            "entity without relationships): %s: %s", type(e).__name__, e,
            exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Entity relationships unavailable: {type(e).__name__}: {e}"
        ) from e


async def get_entity_timeline_tool(input_data: EntityTimelineInput) -> List[Dict[str, Any]]:
    """
    Get timeline of facts for an entity.
    
    Args:
        input_data: Timeline query parameters
    
    Returns:
        Timeline of facts

    Raises:
        RetrievalUnavailableError: the query could not be performed. An empty
            timeline means no facts matched — never that the query failed.
    """
    try:
        # Parse dates if provided
        start_date = None
        end_date = None
        
        if input_data.start_date:
            start_date = datetime.fromisoformat(input_data.start_date)
        if input_data.end_date:
            end_date = datetime.fromisoformat(input_data.end_date)
        
        # Get timeline from graph
        timeline = await graph_client.get_entity_timeline(
            entity_name=input_data.entity_name,
            start_date=start_date,
            end_date=end_date
        )
        
        return timeline
        
    except RetrievalUnavailableError:
        raise
    except ValueError:
        # A malformed date is bad input, not an outage: reporting it as
        # "retrieval unavailable" would send the caller chasing the database.
        raise
    except Exception as e:
        # An outage must not reach the caller as an empty timeline.
        logger.error(
            "Entity timeline query FAILED (infrastructure error, NOT an empty "
            "timeline): %s: %s", type(e).__name__, e, exc_info=True,
        )
        raise RetrievalUnavailableError(
            f"Entity timeline unavailable: {type(e).__name__}: {e}"
        ) from e


# Combined search function for agent use
async def perform_comprehensive_search(
    query: str,
    use_vector: bool = True,
    use_graph: bool = True,
    limit: int = 10
) -> Dict[str, Any]:
    """
    Perform a comprehensive search using multiple methods.
    
    Args:
        query: Search query
        use_vector: Whether to use vector search
        use_graph: Whether to use graph search
        limit: Maximum results per search type (only applies to vector search)
    
    Returns:
        Combined search results
    """
    results = {
        "query": query,
        "vector_results": [],
        "graph_results": [],
        "total_results": 0
    }
    
    tasks = []
    
    if use_vector:
        tasks.append(vector_search_tool(VectorSearchInput(query=query, limit=limit)))
    
    if use_graph:
        tasks.append(graph_search_tool(GraphSearchInput(query=query)))
    
    if tasks:
        search_results = await asyncio.gather(*tasks, return_exceptions=True)
        
        if use_vector and not isinstance(search_results[0], Exception):
            results["vector_results"] = search_results[0]
        
        if use_graph:
            graph_idx = 1 if use_vector else 0
            if not isinstance(search_results[graph_idx], Exception):
                results["graph_results"] = search_results[graph_idx]
    
    results["total_results"] = len(results["vector_results"]) + len(results["graph_results"])
    
    return results