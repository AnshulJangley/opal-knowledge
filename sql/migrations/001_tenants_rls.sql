-- 001_tenants_rls.sql — additive, idempotent migration (roadmap item 9).
-- @probe: SELECT to_regclass('public.tenants') IS NOT NULL AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'documents' AND column_name = 'tenant_id')
--
-- Multi-tenant data model + mandatory row-level security. Prototyped on a
-- disposable database; NEVER applied to the live DB without sign-off (D3) and
-- never part of the destructive sql/schema.sql path.
--
-- Design:
--   * Tenant identity lives on documents.tenant_id; chunks inherit it through
--     their parent document (one source of truth, nothing to keep in sync).
--   * `app.current_tenant` is a per-session GUC the application sets after
--     authenticating (tenant_id from the OIDC `tenant` / `department` claim,
--     per agent/auth.py Principal). Policies compare against it.
--   * Fail-closed: an unset tenant resolves to NULL, every comparison is NULL,
--     and the caller sees zero rows.
--   * FORCE ROW LEVEL SECURITY + a dedicated non-owner role (agent_rls) makes
--     the filter mandatory for the application's own statements. Superusers
--     still bypass RLS, so the postgres admin/backfill path keeps working.
--   * The search functions (match_chunks / hybrid_search) are SECURITY
--     INVOKER, so RLS automatically constrains vector/hybrid retrieval too.
--
-- Application-side change required for this to bind (a D3 decision): connect
-- as (or SET ROLE to) agent_rls and run
--     SELECT set_config('app.current_tenant', :tenant_id, false);
-- per session before queries.

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS vector;

-- Dedicated non-owner application role (no login; the app reaches it via
-- SET ROLE, so no password to store in this file).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_rls') THEN
        CREATE ROLE agent_rls NOLOGIN;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS tenants (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- Identity arrives as the Keycloak subject (Principal.subject); the app maps
-- subject -> tenant(s) here at login. Kept minimal for the prototype.
CREATE TABLE IF NOT EXISTS memberships (
    user_subject TEXT NOT NULL,
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member',
    PRIMARY KEY (user_subject, tenant_id)
);

-- --- documents.tenant_id ------------------------------------------------------
ALTER TABLE documents ADD COLUMN IF NOT EXISTS tenant_id UUID REFERENCES tenants(id);
CREATE INDEX IF NOT EXISTS idx_documents_tenant_id ON documents (tenant_id);

-- Backfill pre-existing rows into a `default` tenant (no-op on a fresh DB).
INSERT INTO tenants (name)
SELECT 'default'
WHERE NOT EXISTS (SELECT 1 FROM tenants WHERE name = 'default');

UPDATE documents
SET tenant_id = (SELECT id FROM tenants WHERE name = 'default')
WHERE tenant_id IS NULL;

ALTER TABLE documents ALTER COLUMN tenant_id SET NOT NULL;

-- --- Row-level security --------------------------------------------------------
ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE ROW LEVEL SECURITY;
ALTER TABLE chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks FORCE ROW LEVEL SECURITY;

-- Resolves the session tenant; NULL when unset -> all RLS comparisons NULL ->
-- zero rows (fail-closed).
CREATE OR REPLACE FUNCTION _current_tenant_id() RETURNS uuid
LANGUAGE sql STABLE
AS $$ SELECT NULLIF(current_setting('app.current_tenant', true), '')::uuid $$;

-- tenants catalog is readable by any authenticated caller; membership mapping
-- in `memberships` is what gates which tenants an app may use.
DROP POLICY IF EXISTS tenants_all ON tenants;
CREATE POLICY tenants_all ON tenants
    FOR ALL
    USING (true)
    WITH CHECK (true);

DROP POLICY IF EXISTS documents_all ON documents;
CREATE POLICY documents_all ON documents
    FOR ALL
    USING (tenant_id = _current_tenant_id())
    WITH CHECK (tenant_id = _current_tenant_id());

DROP POLICY IF EXISTS chunks_all ON chunks;
CREATE POLICY chunks_all ON chunks
    FOR ALL
    USING (
        EXISTS (
            SELECT 1 FROM documents d
            WHERE d.id = chunks.document_id
              AND d.tenant_id = _current_tenant_id()
        )
    )
    WITH CHECK (
        EXISTS (
            SELECT 1 FROM documents d
            WHERE d.id = chunks.document_id
              AND d.tenant_id = _current_tenant_id()
        )
    );

-- --- privileges for the application role ---------------------------------------
GRANT USAGE ON SCHEMA public TO agent_rls;
GRANT SELECT, INSERT, UPDATE, DELETE ON documents TO agent_rls;
GRANT SELECT, INSERT, UPDATE, DELETE ON chunks TO agent_rls;
GRANT SELECT ON tenants TO agent_rls;
GRANT SELECT ON memberships TO agent_rls;
GRANT EXECUTE ON FUNCTION match_chunks(vector, integer) TO agent_rls;
GRANT EXECUTE ON FUNCTION hybrid_search(vector, text, integer, double precision) TO agent_rls;
