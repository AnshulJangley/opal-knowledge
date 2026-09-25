"""
Graph utilities for Neo4j/Graphiti integration.
"""

import os
import json
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone

from graphiti_core import Graphiti
from graphiti_core.utils.maintenance.graph_data_operations import clear_data
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.llm_client.openai_client import OpenAIClient
from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
from dotenv import load_dotenv

from . import agent_egress
from .graph_plan import plan_deterministic_document

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)


# Help from this PR for setting up the custom clients: https://github.com/getzep/graphiti/pull/601/files
class GraphitiClient:
    """Manages Graphiti knowledge graph operations."""
    
    def __init__(
        self,
        neo4j_uri: Optional[str] = None,
        neo4j_user: Optional[str] = None,
        neo4j_password: Optional[str] = None
    ):
        """
        Initialize Graphiti client.
        
        Args:
            neo4j_uri: Neo4j connection URI
            neo4j_user: Neo4j username
            neo4j_password: Neo4j password
        """
        # Neo4j configuration
        self.neo4j_uri = neo4j_uri or os.getenv("NEO4J_URI", "bolt://localhost:7687")
        self.neo4j_user = neo4j_user or os.getenv("NEO4J_USER", "neo4j")
        self.neo4j_password = neo4j_password or os.getenv("NEO4J_PASSWORD")
        
        # LLM configuration
        self.llm_base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
        self.llm_api_key = os.getenv("LLM_API_KEY")
        self.llm_choice = os.getenv("LLM_CHOICE", "gpt-4.1-mini")
        
        # Embedding configuration
        self.embedding_base_url = os.getenv("EMBEDDING_BASE_URL", "https://api.openai.com/v1")
        self.embedding_api_key = os.getenv("EMBEDDING_API_KEY")
        self.embedding_model = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")
        # Default must match the shipped schema's `chunks.embedding vector(768)`
        # in sql/schema.sql. Upstream defaulted to OpenAI's 1536, so a run
        # without .env disagreed with the schema and failed at insert.
        self.embedding_dimensions = int(os.getenv("VECTOR_DIMENSION", "768"))
        
        self.graphiti: Optional[Graphiti] = None
        self._initialized = False
    
    async def initialize(self):
        """Initialize Graphiti client."""
        if self._initialized:
            return

        missing = [
            name for name, value in {
                "NEO4J_PASSWORD": self.neo4j_password,
                "LLM_API_KEY": self.llm_api_key,
                "EMBEDDING_API_KEY": self.embedding_api_key,
            }.items() if not value
        ]
        if missing:
            raise ValueError(f"Missing graph configuration: {', '.join(missing)}")

        # Egress guard: refuse to construct Graphiti's OpenAI clients if their
        # base URLs point outside loopback / the egress allow-list. These are
        # the only dials the graph path owns; refusing construction is
        # deterministic and happens before any socket could open.
        agent_egress.guard_http_base_url(
            self.llm_base_url, var="LLM_BASE_URL", component="graph-llm"
        )
        agent_egress.guard_http_base_url(
            self.embedding_base_url, var="EMBEDDING_BASE_URL", component="graph-embedding"
        )

        try:
            # Create LLMConfig
            # max_tokens is capped for local Ollama models. Graphiti defaults
            # to 8192, and a small model that fails to terminate inside a
            # structured-output call loops until the cap instead of producing
            # parseable JSON — every episode then errors out. A tight cap
            # forces an early, parseable stop. This only matters when the
            # ingestion graph build runs in GRAPH_BUILD_MODE=graphiti; the
            # default "rule" mode never calls the LLM (see
            # add_deterministic_document), and the bundled 0.5B model cannot
            # drive Graphiti regardless of the cap.
            graph_max_tokens = int(os.getenv("LLM_MAX_TOKENS", "2048"))
            llm_config = LLMConfig(
                api_key=self.llm_api_key,
                model=self.llm_choice,
                small_model=self.llm_choice,  # Can be the same as main model
                base_url=self.llm_base_url,
                max_tokens=graph_max_tokens,
            )
            
            # Create OpenAI LLM client
            # NOTE: OpenAIClient's constructor max_tokens parameter overrides
            # LLMConfig.max_tokens (it never reads the config value), so the
            # cap must be passed here too.
            llm_client = OpenAIClient(config=llm_config, max_tokens=graph_max_tokens)

            # Create OpenAI embedder
            embedder = OpenAIEmbedder(
                config=OpenAIEmbedderConfig(
                    api_key=self.embedding_api_key,
                    embedding_model=self.embedding_model,
                    embedding_dim=self.embedding_dimensions,
                    base_url=self.embedding_base_url
                )
            )

            # Initialize Graphiti with custom clients
            self.graphiti = Graphiti(
                self.neo4j_uri,
                self.neo4j_user,
                self.neo4j_password,
                llm_client=llm_client,
                embedder=embedder,
                cross_encoder=OpenAIRerankerClient(client=llm_client, config=llm_config)
            )
            
            # Build indices and constraints
            await self.graphiti.build_indices_and_constraints()
            
            self._initialized = True
            logger.info(f"Graphiti client initialized successfully with LLM: {self.llm_choice} and embedder: {self.embedding_model}")
            
        except Exception as e:
            logger.error(f"Failed to initialize Graphiti: {e}")
            raise
    
    async def close(self):
        """Close Graphiti connection."""
        if self.graphiti:
            await self.graphiti.close()
            self.graphiti = None
            self._initialized = False
            logger.info("Graphiti client closed")
    
    async def add_episode(
        self,
        episode_id: str,
        content: str,
        source: str,
        timestamp: Optional[datetime] = None,
        metadata: Optional[Dict[str, Any]] = None
    ):
        """
        Add an episode to the knowledge graph.
        
        Args:
            episode_id: Unique episode identifier
            content: Episode content
            source: Source of the content
            timestamp: Episode timestamp
            metadata: Additional metadata
        """
        if not self._initialized:
            await self.initialize()
        
        episode_timestamp = timestamp or datetime.now(timezone.utc)
        
        # Import EpisodeType for proper source handling
        from graphiti_core.nodes import EpisodeType
        
        await self.graphiti.add_episode(
            name=episode_id,
            episode_body=content,
            source=EpisodeType.text,  # Always use text type for our content
            source_description=source,
            reference_time=episode_timestamp
        )
        
        logger.info(f"Added episode {episode_id} to knowledge graph")

    async def add_deterministic_document(
        self,
        document_title: str,
        document_source: str,
        chunks_entities: List[Dict[str, Any]],
        document_metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Deterministic, LLM-free graph build for small local models.

        Graphiti's ``add_episode`` needs an LLM that can emit its structured
        JSON. A 0.5B local model cannot — the extraction times out or returns
        unparseable JSON, so every episode errors and the graph stays empty.
        This path skips the model entirely: the keyword-extracted entities a
        caller already attached to each chunk (see
        ``GraphBuilder.extract_entities_from_chunks``) are written straight to
        Neo4j in a fixed schema, so the graph workbench populates on models
        that cannot drive Graphiti.

        Schema — kept node-compatible with Graphiti so ``get_graph_snapshot``
        renders rule-built and Graphiti-built content together:

            (:Document {uuid, name})                   -- one per source file
            (:Entity {uuid, name}) + one type label    -- Company | Person | Technology | Location
            (:Document)-[:MENTIONS {uuid}]->(:Entity)
            (:Entity)-[:RELATES_TO {uuid}]->(:Entity)  -- co-occurred in the same chunk

        ``chunks_entities`` is a list of ``{"index": int, "entities": {...}}``,
        one per chunk, where ``entities`` groups names by the same buckets the
        keyword extractor produces (companies/technologies/people/locations).

        uuids are ``uuid5`` over (type, name) and (document, pair), so
        re-ingesting the same document MERGEs instead of duplicating.
        """
        if not self._initialized:
            await self.initialize()

        created_at = datetime.now(timezone.utc).isoformat()

        # All planning is pure and deterministic (see graph_plan.py): uuids are
        # uuid5 over the display names, so re-ingesting the same document
        # MERGEs onto the same nodes/edges, and the scheme matches the graph
        # already in the database.
        plan = plan_deterministic_document(
            document_source=document_source,
            document_title=document_title,
            chunks_entities=chunks_entities,
        )
        document = plan["document"]
        driver = self.graphiti.driver

        # 1. Document node
        await driver.execute_query(
            "MERGE (d:Document {uuid: $doc_uuid}) "
            "ON CREATE SET d.name = $doc_name, d.source = $doc_source, "
            "              d.created_at = $created_at "
            "ON MATCH SET d.name = $doc_name",
            params={
                "doc_uuid": document["uuid"],
                "doc_name": document["name"],
                "doc_source": document["source"],
                "created_at": created_at,
            },
        )

        # 2. Entity nodes: MERGE on the deterministic uuid, then tag the type
        #    label. uuids embed the type, so a uuid never maps to two types and
        #    each node ends up with exactly one non-Entity label.
        entities_by_label: Dict[str, List[Dict[str, str]]] = {}
        for entity in plan["entities"]:
            entities_by_label.setdefault(entity["label"], []).append(
                {"uuid": entity["uuid"], "name": entity["name"]}
            )
        for label, items in entities_by_label.items():
            await driver.execute_query(
                "UNWIND $items AS e "
                "MERGE (n:Entity {uuid: e.uuid}) "
                "ON CREATE SET n.name = e.name, n.created_at = $created_at "
                f"SET n:{label}",
                params={"items": items, "created_at": created_at},
            )

        # 3. Document -> Entity MENTIONS edges
        if plan["mentions"]:
            await driver.execute_query(
                "UNWIND $mentions AS m "
                "MATCH (d:Document {uuid: $doc_uuid}) "
                "MATCH (e:Entity {uuid: m.uuid}) "
                "MERGE (d)-[r:MENTIONS {uuid: m.rel_uuid}]->(e) "
                "ON CREATE SET r.chunk_index = m.chunk_index, "
                "              r.document_source = $document_source, "
                "              r.created_at = $created_at",
                params={
                    "mentions": plan["mentions"],
                    "doc_uuid": document["uuid"],
                    "document_source": document_source,
                    "created_at": created_at,
                },
            )

        # 4. RELATES_TO edges between entities that co-occur in a chunk. The
        #    weight property counts how many chunks the pair co-occurs in, so
        #    the workbench can threshold noisy pairs without dropping edges.
        if plan["relates_to"]:
            await driver.execute_query(
                "UNWIND $rels AS r "
                "MATCH (a:Entity {uuid: r.a_uuid}) "
                "MATCH (b:Entity {uuid: r.b_uuid}) "
                "MERGE (a)-[rel:RELATES_TO {uuid: r.rel_uuid}]->(b) "
                "ON CREATE SET rel.document_source = $document_source, "
                "              rel.weight = r.weight, "
                "              rel.created_at = $created_at "
                "ON MATCH SET rel.weight = r.weight",
                params={
                    "rels": plan["relates_to"],
                    "document_source": document_source,
                    "created_at": created_at,
                },
            )

        stats = plan["stats"]
        result = {
            "mode": "rule",
            "entities_written": stats["entities"],
            "relationships_created": stats["mentions"] + stats["relates_to"],
            "chunks_processed": stats["chunks_processed"],
            "errors": [],
        }
        logger.info(
            f"Rule graph build complete for '{document['name']}': "
            f"{stats['entities']} entities, "
            f"{stats['mentions'] + stats['relates_to']} edges"
        )
        return result
    
    async def search(
        self,
        query: str,
        center_node_distance: int = 2,
        use_hybrid_search: bool = True
    ) -> List[Dict[str, Any]]:
        """
        Search the knowledge graph.
        
        Args:
            query: Search query
            center_node_distance: Distance from center nodes
            use_hybrid_search: Whether to use hybrid search
        
        Returns:
            Search results
        """
        if not self._initialized:
            await self.initialize()
        
        try:
            # Use Graphiti's search method (simplified parameters)
            results = await self.graphiti.search(query)
            
            # Convert results to dictionaries
            return [
                {
                    "fact": result.fact,
                    "uuid": str(result.uuid),
                    "valid_at": str(result.valid_at) if hasattr(result, 'valid_at') and result.valid_at else None,
                    "invalid_at": str(result.invalid_at) if hasattr(result, 'invalid_at') and result.invalid_at else None,
                    "source_node_uuid": str(result.source_node_uuid) if hasattr(result, 'source_node_uuid') and result.source_node_uuid else None
                }
                for result in results
            ]
            
        except Exception as e:
            logger.error(f"Graph search failed: {e}")
            return []
    
    async def get_related_entities(
        self,
        entity_name: str,
        relationship_types: Optional[List[str]] = None,
        depth: int = 1
    ) -> Dict[str, Any]:
        """
        Get entities related to a given entity using Graphiti search.
        
        Args:
            entity_name: Name of the entity
            relationship_types: Types of relationships to follow (not used with Graphiti)
            depth: Maximum depth to traverse (not used with Graphiti)
        
        Returns:
            Related entities and relationships
        """
        if not self._initialized:
            await self.initialize()
        
        # Use Graphiti search to find related information about the entity
        results = await self.graphiti.search(f"relationships involving {entity_name}")
        
        # Extract entity information from the search results
        related_entities = set()
        facts = []
        
        for result in results:
            facts.append({
                "fact": result.fact,
                "uuid": str(result.uuid),
                "valid_at": str(result.valid_at) if hasattr(result, 'valid_at') and result.valid_at else None
            })
            
            # Simple entity extraction from fact text (could be enhanced)
            if entity_name.lower() in result.fact.lower():
                related_entities.add(entity_name)
        
        return {
            "central_entity": entity_name,
            "related_facts": facts,
            "search_method": "graphiti_semantic_search"
        }

    async def get_graph_snapshot(
        self,
        query: Optional[str] = None,
        limit: int = 250,
    ) -> Dict[str, Any]:
        """Return a bounded node/edge projection for the graph workbench."""
        if not self._initialized:
            await self.initialize()

        # Graphiti stores entity nodes and their relationships in Neo4j. The
        # projection is deliberately read-only and keeps the UI independent of
        # Graphiti's internal Python result types.
        cypher = """
        MATCH (source)-[relationship]->(target)
        WHERE source.name IS NOT NULL AND target.name IS NOT NULL
          AND ($query IS NULL OR toLower(source.name) CONTAINS toLower($query)
               OR toLower(target.name) CONTAINS toLower($query))
        RETURN source, relationship, target
        LIMIT $limit
        """
        records, _, _ = await self.graphiti.driver.execute_query(
            cypher,
            query=query.strip() or None if query else None,
            limit=limit,
        )

        nodes: Dict[str, Dict[str, Any]] = {}
        edges: List[Dict[str, Any]] = []

        for record in records:
            source = record["source"]
            target = record["target"]
            relationship = record["relationship"]

            def node_payload(node: Any) -> Dict[str, Any]:
                node_id = str(node.element_id)
                properties = dict(node)
                labels = list(node.labels)
                return {
                    "id": node_id,
                    "label": str(properties.get("name", node_id)),
                    "entity_type": next(
                        (label for label in labels if label not in {"Entity", "Node"}),
                        "Entity",
                    ),
                    "summary": properties.get("summary") or properties.get("description"),
                    "properties": properties,
                    "connection_count": 0,
                }

            for node in (source, target):
                payload = node_payload(node)
                nodes.setdefault(payload["id"], payload)

            source_id = str(source.element_id)
            target_id = str(target.element_id)
            nodes[source_id]["connection_count"] += 1
            nodes[target_id]["connection_count"] += 1
            edges.append({
                "id": str(relationship.element_id),
                "source": source_id,
                "target": target_id,
                "relationship_type": str(relationship.type),
                "properties": dict(relationship),
            })

        return {
            "nodes": list(nodes.values()),
            "edges": edges,
            "query": query,
            "total_nodes": len(nodes),
            "total_edges": len(edges),
        }
    
    async def get_entity_timeline(
        self,
        entity_name: str,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None
    ) -> List[Dict[str, Any]]:
        """
        Get timeline of facts for an entity using Graphiti.
        
        Args:
            entity_name: Name of the entity
            start_date: Start of time range (not currently used)
            end_date: End of time range (not currently used)
        
        Returns:
            Timeline of facts
        """
        if not self._initialized:
            await self.initialize()
        
        # Search for temporal information about the entity
        results = await self.graphiti.search(f"timeline history of {entity_name}")
        
        timeline = []
        for result in results:
            timeline.append({
                "fact": result.fact,
                "uuid": str(result.uuid),
                "valid_at": str(result.valid_at) if hasattr(result, 'valid_at') and result.valid_at else None,
                "invalid_at": str(result.invalid_at) if hasattr(result, 'invalid_at') and result.invalid_at else None
            })
        
        # Sort by valid_at if available
        timeline.sort(key=lambda x: x.get('valid_at') or '', reverse=True)
        
        return timeline
    
    async def get_graph_statistics(self) -> Dict[str, Any]:
        """
        Get basic statistics about the knowledge graph.
        
        Returns:
            Graph statistics
        """
        if not self._initialized:
            await self.initialize()
        
        # For now, return a simple search to verify the graph is working
        # More detailed statistics would require direct Neo4j access
        try:
            test_results = await self.graphiti.search("test")
            return {
                "graphiti_initialized": True,
                "sample_search_results": len(test_results),
                "note": "Detailed statistics require direct Neo4j access"
            }
        except Exception as e:
            return {
                "graphiti_initialized": False,
                "error": str(e)
            }
    
    async def clear_graph(self):
        """Clear all data from the graph (USE WITH CAUTION)."""
        if not self._initialized:
            await self.initialize()
        
        try:
            # Use Graphiti's proper clear_data function with the driver
            await clear_data(self.graphiti.driver)
            logger.warning("Cleared all data from knowledge graph")
        except Exception as e:
            logger.error(f"Failed to clear graph using clear_data: {e}")
            # Fallback: Close and reinitialize (this will create fresh indices)
            if self.graphiti:
                await self.graphiti.close()
            
            # Create OpenAI-compatible clients for reinitialization
            agent_egress.guard_http_base_url(
                self.llm_base_url, var="LLM_BASE_URL", component="graph-llm"
            )
            agent_egress.guard_http_base_url(
                self.embedding_base_url, var="EMBEDDING_BASE_URL", component="graph-embedding"
            )
            graph_max_tokens = int(os.getenv("LLM_MAX_TOKENS", "2048"))
            llm_config = LLMConfig(
                api_key=self.llm_api_key,
                model=self.llm_choice,
                small_model=self.llm_choice,  # Can be the same as main model
                base_url=self.llm_base_url,
                max_tokens=graph_max_tokens,
            )

            llm_client = OpenAIClient(config=llm_config, max_tokens=graph_max_tokens)

            embedder = OpenAIEmbedder(
                config=OpenAIEmbedderConfig(
                    api_key=self.embedding_api_key,
                    embedding_model=self.embedding_model,
                    embedding_dim=self.embedding_dimensions,
                    base_url=self.embedding_base_url
                )
            )

            self.graphiti = Graphiti(
                self.neo4j_uri,
                self.neo4j_user,
                self.neo4j_password,
                llm_client=llm_client,
                embedder=embedder,
                cross_encoder=OpenAIRerankerClient(client=llm_client, config=llm_config)
            )
            await self.graphiti.build_indices_and_constraints()

            logger.warning("Reinitialized Graphiti client (fresh indices created)")


# Global Graphiti client instance
graph_client = GraphitiClient()


async def initialize_graph():
    """Initialize graph client."""
    await graph_client.initialize()


async def close_graph():
    """Close graph client."""
    await graph_client.close()


# Convenience functions for common operations
async def add_to_knowledge_graph(
    content: str,
    source: str,
    episode_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None
) -> str:
    """
    Add content to the knowledge graph.
    
    Args:
        content: Content to add
        source: Source of the content
        episode_id: Optional episode ID
        metadata: Optional metadata
    
    Returns:
        Episode ID
    """
    if not episode_id:
        episode_id = f"episode_{datetime.now(timezone.utc).isoformat()}"
    
    await graph_client.add_episode(
        episode_id=episode_id,
        content=content,
        source=source,
        metadata=metadata
    )
    
    return episode_id


async def search_knowledge_graph(
    query: str
) -> List[Dict[str, Any]]:
    """
    Search the knowledge graph.
    
    Args:
        query: Search query
    
    Returns:
        Search results
    """
    return await graph_client.search(query)


async def get_entity_relationships(
    entity: str,
    depth: int = 2
) -> Dict[str, Any]:
    """
    Get relationships for an entity.
    
    Args:
        entity: Entity name
        depth: Maximum traversal depth
    
    Returns:
        Entity relationships
    """
    return await graph_client.get_related_entities(entity, depth=depth)


async def test_graph_connection() -> bool:
    """
    Test graph database connection.
    
    Returns:
        True if connection successful
    """
    try:
        await graph_client.initialize()
        stats = await graph_client.get_graph_statistics()
        logger.info(f"Graph connection successful. Stats: {stats}")
        return True
    except Exception as e:
        logger.error(f"Graph connection test failed: {e}")
        return False