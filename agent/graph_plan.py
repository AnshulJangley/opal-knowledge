"""
Deterministic, LLM-free planning for the rule-mode knowledge graph.

The rule-mode graph build (``GRAPH_BUILD_MODE=rule``) never calls a model:
``plan_deterministic_document`` decides — offline, in pure Python — which
entity nodes, MENTIONS edges and RELATES_TO edges a document contributes to
Neo4j, and which deterministic uuids they get. ``GraphitiClient
.add_deterministic_document`` in ``agent/graph_utils.py`` is a thin executor
that MERGEs the plan into the graph. Keeping the planner import-free (stdlib
only) lets unit tests exercise determinism, idempotency and edge creation
without a database or graphiti_core.

Idempotency is structural: every uuid is ``uuid5`` over stable strings
(``agni:entity:{label}:{name}``, ``agni:document:{source}``,
``agni:mentions:{doc_uuid}:{entity_uuid}``,
``agni:relates_to:{doc_uuid}:{a}:{b}``), so re-ingesting the same document
MERGEs onto the same nodes and edges instead of duplicating.

Sparsity notes (roadmap item 16):
    * Entity names are canonicalised in the *extractors* (see
      ``GraphBuilder._extract_people`` / ``_extract_locations``), which always
      emit the curated display form regardless of text case. This layer does
      NOT case-fold: a case-folded uuid key would fork every name that already
      has nodes in the live graph ("Google" -> "google"), fragmenting it
      against new content instead of merging into it.
    * RELATES_TO is per-document (created for every pair that co-occurs in at
      least one chunk) and carries a ``weight`` property equal to the number
      of chunks where the pair co-occurs, so the workbench can threshold noisy
      pairs without this layer dropping edges.
"""

from itertools import combinations
from typing import Any, Dict, List, Set, Tuple
from uuid import NAMESPACE_URL, uuid5

# extraction bucket -> Neo4j entity label. Order matches the original writer
# so entity rows and UNWIND batches stay in the same order as before.
BUCKET_TO_LABEL = {
    "companies": "Company",
    "people": "Person",
    "technologies": "Technology",
    "locations": "Location",
}

ENTITY_LABELS: Tuple[str, ...] = ("Company", "Person", "Technology", "Location")


def clean_entity_name(raw: Any) -> str:
    """Normalise an extracted entity name for use as a node ``name`` property.

    Whitespace is collapsed and empty / over-long names are rejected, but the
    display form is otherwise preserved: the uuid key embeds this exact string,
    so any change here changes every new node's uuid (a deliberate, breaking
    scheme change — never done casually).
    """
    if not isinstance(raw, str):
        return ""
    name = " ".join(raw.split()).strip()
    if not name or len(name) > 200:
        return ""
    return name


def document_uuid(document_key: str) -> str:
    """Deterministic uuid for a :Document node keyed on its source/title."""
    return str(uuid5(NAMESPACE_URL, f"agni:document:{document_key}"))


def entity_uuid(label: str, name: str) -> str:
    """Deterministic uuid for an :Entity node keyed on (label, display name)."""
    return str(uuid5(NAMESPACE_URL, f"agni:entity:{label}:{name}"))


def mentions_uuid(doc_uuid: str, entity_uuid: str) -> str:
    """Deterministic uuid for a (document)->(entity) MENTIONS edge."""
    return str(uuid5(NAMESPACE_URL, f"agni:mentions:{doc_uuid}:{entity_uuid}"))


def relates_to_uuid(doc_uuid: str, a: str, b: str) -> str:
    """Deterministic uuid for a RELATES_TO edge between two entity uuids."""
    return str(uuid5(NAMESPACE_URL, f"agni:relates_to:{doc_uuid}:{a}:{b}"))


def plan_deterministic_document(
    document_source: str,
    document_title: str,
    chunks_entities: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Plan the rule-mode graph writes for one document. Pure, no I/O.

    ``chunks_entities`` is a list of ``{"index": int, "entities": {...}}``,
    one per chunk, where ``entities`` groups names by the extractor buckets
    (companies/people/technologies/locations).

    Returns the full write plan consumed by the executor:

        {
          "document":  {"uuid", "name", "source"},
          "entities":  [{"label", "uuid", "name"}],        # deduped per (label, name)
          "mentions":  [{"rel_uuid", "uuid", "chunk_index"}],  # first chunk per entity
          "relates_to":[{"rel_uuid", "a_uuid", "b_uuid", "weight"}],
          "stats":     {"entities", "mentions", "relates_to", "chunks_processed"},
        }

    The same input always produces the same plan, and re-ingesting the same
    document produces the same uuids (MERGE semantics in the executor).
    """
    # label -> display name -> deterministic uuid (dedup across chunks & docs)
    by_label: Dict[str, Dict[str, str]] = {label: {} for label in ENTITY_LABELS}
    # entity uuid -> first chunk index that mentions it
    mentions: Dict[str, int] = {}
    # unordered entity-uuid pair -> number of chunks where they co-occur
    pair_chunk_counts: Dict[Tuple[str, str], int] = {}

    for entry in chunks_entities:
        chunk_index = int(entry.get("index", 0)) if isinstance(entry, dict) else 0
        entities = entry.get("entities", {}) if isinstance(entry, dict) else {}
        in_chunk: Set[str] = set()
        for bucket, label in BUCKET_TO_LABEL.items():
            registry = by_label[label]
            for raw in entities.get(bucket) or []:
                name = clean_entity_name(raw)
                if not name:
                    continue
                if name not in registry:
                    registry[name] = entity_uuid(label, name)
                entity_id = registry[name]
                mentions.setdefault(entity_id, chunk_index)
                in_chunk.add(entity_id)
        if len(in_chunk) > 1:
            for a, b in combinations(sorted(in_chunk), 2):
                pair_chunk_counts[(a, b)] = pair_chunk_counts.get((a, b), 0) + 1

    doc_key = document_source or document_title or "untitled"
    doc_uuid = document_uuid(doc_key)
    doc_name = (document_title or doc_key)[:200] or "Untitled"

    entities = [
        {"label": label, "uuid": entity_id, "name": name}
        for label, registry in by_label.items()
        for name, entity_id in registry.items()
    ]
    mention_rows = [
        {
            "rel_uuid": mentions_uuid(doc_uuid, entity_id),
            "uuid": entity_id,
            "chunk_index": first_chunk,
        }
        for entity_id, first_chunk in mentions.items()
    ]
    rel_rows = [
        {
            "rel_uuid": relates_to_uuid(doc_uuid, a, b),
            "a_uuid": a,
            "b_uuid": b,
            "weight": count,
        }
        for (a, b), count in sorted(pair_chunk_counts.items())
    ]

    return {
        "document": {"uuid": doc_uuid, "name": doc_name, "source": document_source},
        "entities": entities,
        "mentions": mention_rows,
        "relates_to": rel_rows,
        "stats": {
            "entities": len(entities),
            "mentions": len(mention_rows),
            "relates_to": len(rel_rows),
            "chunks_processed": len(chunks_entities),
        },
    }
