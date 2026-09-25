-- 002_document_delete.sql — additive, idempotent migration (roadmap item 18).
-- @probe: SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'documents' AND column_name = 'deleted_at') AND to_regclass('public.idx_documents_active') IS NOT NULL AND (SELECT pg_get_viewdef('document_summaries'::regclass)) LIKE '%deleted_at IS NULL%'
--
-- Tombstone-based per-document delete. documents gain a `deleted_at` column;
-- DELETE /documents/{id} sets it instead of removing rows, so the append-only
-- audit ledger never points at a vanished document. Every retrieval path
-- (match_chunks, hybrid_search, get_document_chunks, document_summaries) is
-- redefined to filter on `deleted_at IS NULL`; the application layer hides
-- deleted documents from list/read too.
--
-- Prototyped on a disposable database; NEVER applied to the live DB without
-- sign-off (same rule as 001) and never part of the destructive schema.sql.
-- Fresh installs apply 001 + 002 after schema.sql.
--
-- Note: CREATE OR REPLACE FUNCTION preserves existing EXECUTE grants (same
-- function OID), so the RLS grants made by 001_tenants_rls.sql survive.

ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

-- Fast lookups of live rows (id / tenant scans ignore tombstones).
CREATE INDEX IF NOT EXISTS idx_documents_active
    ON documents (id) WHERE deleted_at IS NULL;

-- --- match_chunks: skip chunks whose document is tombstoned -------------------
CREATE OR REPLACE FUNCTION match_chunks(
    query_embedding vector(768),
    match_count INT DEFAULT 10
)
RETURNS TABLE (
    chunk_id UUID,
    document_id UUID,
    content TEXT,
    similarity FLOAT,
    metadata JSONB,
    document_title TEXT,
    document_source TEXT
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    SELECT
        c.id AS chunk_id,
        c.document_id,
        c.content,
        1 - (c.embedding <=> query_embedding) AS similarity,
        c.metadata,
        d.title AS document_title,
        d.source AS document_source
    FROM chunks c
    JOIN documents d ON c.document_id = d.id
    WHERE c.embedding IS NOT NULL
      AND d.deleted_at IS NULL
    ORDER BY c.embedding <=> query_embedding
    LIMIT match_count;
END;
$$;

-- --- hybrid_search: same filter on both retrieval branches ---------------------
CREATE OR REPLACE FUNCTION hybrid_search(
    query_embedding vector(768),
    query_text TEXT,
    match_count INT DEFAULT 10,
    text_weight FLOAT DEFAULT 0.3
)
RETURNS TABLE (
    chunk_id UUID,
    document_id UUID,
    content TEXT,
    combined_score FLOAT,
    vector_similarity FLOAT,
    text_similarity FLOAT,
    metadata JSONB,
    document_title TEXT,
    document_source TEXT
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    WITH vector_results AS (
        SELECT
            c.id AS chunk_id,
            c.document_id,
            c.content,
            1 - (c.embedding <=> query_embedding) AS vector_sim,
            c.metadata,
            d.title AS doc_title,
            d.source AS doc_source
        FROM chunks c
        JOIN documents d ON c.document_id = d.id
        WHERE c.embedding IS NOT NULL
          AND d.deleted_at IS NULL
    ),
    text_results AS (
        SELECT
            c.id AS chunk_id,
            c.document_id,
            c.content,
            ts_rank_cd(to_tsvector('english', c.content), plainto_tsquery('english', query_text)) AS text_sim,
            c.metadata,
            d.title AS doc_title,
            d.source AS doc_source
        FROM chunks c
        JOIN documents d ON c.document_id = d.id
        WHERE to_tsvector('english', c.content) @@ plainto_tsquery('english', query_text)
          AND d.deleted_at IS NULL
    )
    SELECT
        COALESCE(v.chunk_id, t.chunk_id) AS chunk_id,
        COALESCE(v.document_id, t.document_id) AS document_id,
        COALESCE(v.content, t.content) AS content,
        (COALESCE(v.vector_sim, 0) * (1 - text_weight) + COALESCE(t.text_sim, 0) * text_weight)::double precision AS combined_score,
        COALESCE(v.vector_sim, 0)::double precision AS vector_similarity,
        COALESCE(t.text_sim, 0)::double precision AS text_similarity,
        COALESCE(v.metadata, t.metadata) AS metadata,
        COALESCE(v.doc_title, t.doc_title) AS document_title,
        COALESCE(v.doc_source, t.doc_source) AS document_source
    FROM vector_results v
    FULL OUTER JOIN text_results t ON v.chunk_id = t.chunk_id
    ORDER BY combined_score DESC
    LIMIT match_count;
END;
$$;

-- --- get_document_chunks: refuse chunks of a tombstoned document ---------------
CREATE OR REPLACE FUNCTION get_document_chunks(doc_id UUID)
RETURNS TABLE (
    chunk_id UUID,
    content TEXT,
    chunk_index INTEGER,
    metadata JSONB
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    SELECT
        id AS chunk_id,
        chunks.content,
        chunks.chunk_index,
        chunks.metadata
    FROM chunks
    WHERE document_id = doc_id
      AND EXISTS (
          SELECT 1 FROM documents d
          WHERE d.id = doc_id AND d.deleted_at IS NULL
      )
    ORDER BY chunk_index;
END;
$$;

-- --- document_summaries: drop tombstoned rows from the summary view -----------
CREATE OR REPLACE VIEW document_summaries AS
SELECT
    d.id,
    d.title,
    d.source,
    d.created_at,
    d.updated_at,
    d.metadata,
    COUNT(c.id) AS chunk_count,
    AVG(c.token_count) AS avg_tokens_per_chunk,
    SUM(c.token_count) AS total_tokens
FROM documents d
LEFT JOIN chunks c ON d.id = c.document_id
WHERE d.deleted_at IS NULL
GROUP BY d.id, d.title, d.source, d.created_at, d.updated_at, d.metadata;
