-- 005_ingest_idempotent.sql — additive, idempotent migration.
-- @probe: SELECT to_regclass('public.idx_documents_source_title_active') IS NOT NULL
--
-- D9: ingestion was not idempotent. documents.id defaults to
-- uuid_generate_v4() and nothing constrained (source, title), so every ingest
-- run inserted a brand-new row and re-ingesting a folder doubled the corpus.
-- Neo4j MERGEs on a deterministic uuid5, so the two stores diverged on every
-- re-ingest — the graph stayed right while PostgreSQL accumulated copies.
--
-- D4 is the live symptom this repairs: the corpus already carries
-- doc1_openai_funding.md TWICE — identical title, identical source, 3 chunks
-- each, at 01:49 and 03:57. Worth recording that the earlier handoff guessed
-- the second copy came from an API upload under a differently-shaped source. It
-- did not: the two rows agree on BOTH key columns, which is exactly why a
-- constraint on them catches it.
--
-- Two parts, in this order.
--
--   1. Deduplicate what is already there using the sanctioned TOMBSTONE
--      (documents.deleted_at, migration 002) rather than a hard delete. The
--      router audit ledger is append-only, so a hard delete would leave audit
--      rows pointing at nothing. The row and its chunks stay on disk for chain
--      integrity, and migration 002 already redefined the retrieval functions
--      to filter `deleted_at IS NULL`, so a tombstoned document drops out of
--      search, /documents, and the graph projection at once.
--
--   2. Add a PARTIAL unique index over live rows only. Partial on purpose: a
--      full unique index would make a tombstoned document permanently
--      un-re-ingestable, because the tombstone row holds the key forever.
--      Excluding tombstoned rows lets a deleted document be ingested again as a
--      fresh live row — which is the behaviour the tombstone design implies.
--
-- This must run BEFORE the partial index, or a corpus that already carries a
-- duplicate (this one does) fails the index build.
--
-- sql/schema.sql is kept in sync so a fresh install gets the index directly.
-- Applying this to the live agentic_rag DB is operator sign-off gated:
--   python scripts/migrate.py --apply-signed-off 005_ingest_idempotent.sql

-- 1. Keep the best row per (source, title); tombstone the rest.
--    "Best" = most chunks, then oldest, then lowest id, so the choice is
--    deterministic and a re-run selects the same survivor (the UPDATE below is
--    a no-op once only one live row remains per key).
WITH ranked AS (
    SELECT d.id,
           row_number() OVER (
               PARTITION BY d.source, d.title
               ORDER BY (SELECT count(*) FROM chunks c WHERE c.document_id = d.id) DESC,
                        d.created_at ASC,
                        d.id ASC
           ) AS rn
    FROM documents d
    WHERE d.deleted_at IS NULL
)
UPDATE documents
SET deleted_at = now()
WHERE id IN (SELECT id FROM ranked WHERE rn > 1);

-- 2. Make the next duplicate impossible.
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_source_title_active
    ON documents (source, title)
    WHERE deleted_at IS NULL;
