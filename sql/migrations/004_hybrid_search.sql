-- 004_hybrid_search.sql — additive, idempotent migration.
-- @probe: SELECT (SELECT prosrc FROM pg_proc WHERE proname = 'hybrid_search') LIKE '%websearch_to_tsquery%' AND (SELECT prosrc FROM pg_proc WHERE proname = 'hybrid_search') LIKE '%::double precision%'
--
-- Carries the hybrid-retrieval fixes to installs that already have data, which
-- is the only way most of them can ever receive them: sql/schema.sql is the
-- DESTRUCTIVE setup path (DROP TABLE ... CASCADE) and re-running it wipes the
-- corpus, while the migration runner applies only sql/migrations/*.sql. The
-- score-column casts that schema.sql relies on were previously carried by no
-- migration, so an existing install could only get them by wiping its data.
--
-- Three fixes, all in one CREATE OR REPLACE:
--
--   1. Score-column casts (the delivery gap above). `1 - (embedding <=>)` and
--      ts_rank_cd() both return `real`, but RETURNS TABLE declares the score
--      columns double precision; PL/pgSQL RETURN QUERY type-checks at first
--      call, so without the casts the function raises DatatypeMismatchError
--      ("structure of query does not match function result type"). Same casts
--      as sql/schema.sql.
--
--   2. Text leg. plainto_tsquery() AND-joins every term, so a natural-language
--      question became 'much & openai & rais & fund & round' and matched 0 of
--      254 chunks — text_similarity was 0.000000 on every row of every query
--      and the keyword half of "hybrid" was inert. The query is OR-joined
--      instead (each lexeme an alternative), parsed with websearch_to_tsquery()
--      because it never raises on arbitrary user text. Note that
--      websearch_to_tsquery() ALSO and-joins on its own: switching plainto for
--      it without OR-joining the terms changes nothing (verified on the live
--      corpus: both produce 'much' & 'openai' & 'rais' & 'fund' & 'round' and
--      both match 0 chunks).
--
--   3. Candidate pools. Each leg is bounded by match_count, so the FULL OUTER
--      JOIN no longer materialises the whole corpus. A chunk absent from a leg
--      contributes 0 to that leg, which is what the fusion's COALESCE(..., 0)
--      already assumes. match_count therefore bounds both the candidate pools
--      and the fused result.
--
-- The 4-argument signature is deliberately UNCHANGED. A relevance floor needs a
-- minimum-score input, but CREATE OR REPLACE cannot change a signature: adding
-- a 5th parameter would create a second overload while the old 4-argument one
-- survived and kept answering every 4-argument call, ignoring the floor. The
-- floor is a deployment setting instead (OPAL_HYBRID_MIN_SCORE, applied by
-- agent/tools.py on the fused score — see .env.example). Keeping the signature
-- also preserves the EXECUTE grants 001_tenants_rls.sql made on this function,
-- since CREATE OR REPLACE keeps the same function OID.
--
-- The tombstone filter (d.deleted_at IS NULL) is kept on BOTH legs, and the
-- fusion formula is unchanged: vector*(1-text_weight) + text*text_weight.
--
-- Prototyped against a disposable database; NEVER applied to the live DB
-- without sign-off (same standing rule as 001/002/003) and never part of the
-- destructive sql/schema.sql path. Verified read-only against the live corpus
-- (the function body was executed inside a rolled-back transaction, so the live
-- definition was not altered).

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
DECLARE
    v_tsquery tsquery;
BEGIN
    -- One OR-joined tsquery per call. Each whitespace-separated run becomes an
    -- alternative; double/single quotes are removed so they cannot turn into
    -- phrase or syntax operators.
    v_tsquery := websearch_to_tsquery(
        'english',
        regexp_replace(
            regexp_replace(btrim(COALESCE(query_text, '')), '["'']+', ' ', 'g'),
            '\s+', ' or ', 'g'
        )
    );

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
        ORDER BY c.embedding <=> query_embedding
        LIMIT match_count
    ),
    text_results AS (
        SELECT
            c.id AS chunk_id,
            c.document_id,
            c.content,
            ts_rank_cd(to_tsvector('english', c.content), v_tsquery) AS text_sim,
            c.metadata,
            d.title AS doc_title,
            d.source AS doc_source
        FROM chunks c
        JOIN documents d ON c.document_id = d.id
        WHERE to_tsvector('english', c.content) @@ v_tsquery
          AND d.deleted_at IS NULL
        ORDER BY text_sim DESC
        LIMIT match_count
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
