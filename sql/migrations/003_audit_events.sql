-- 003_audit_events.sql — additive, idempotent migration (roadmap item 10).
-- @probe: SELECT to_regclass('public.audit_events') IS NOT NULL
--
-- Append-only DB-level audit trail. Every row is immutable: a trigger refuses
-- UPDATE/DELETE even for the table owner, and no role is granted UPDATE,
-- DELETE or TRUNCATE. This is the DB-side complement to the router HMAC
-- ledger (router/audit.py): the router chain attests event integrity across
-- processes, this table attests what the database itself saw, with its own
-- monotonic seq.
--
-- The application writes rows only when OPAL_DB_AUDIT_ENABLED is on
-- (agent/audit_db.py), off by default. Columns: seq (monotonic), actor,
-- action, resource, ts, payload.
--
-- Prototyped on a disposable database; NEVER applied to the live DB without
-- sign-off (same standing rule as 001/002) and never part of the destructive
-- sql/schema.sql path. Standalone-safe: the grant to agent_rls is guarded so
-- the file applies cleanly even on a database without 001.

CREATE TABLE IF NOT EXISTS audit_events (
    seq      BIGSERIAL PRIMARY KEY,
    actor    TEXT        NOT NULL DEFAULT 'anonymous',
    action   TEXT        NOT NULL,
    resource TEXT        NOT NULL DEFAULT '',
    ts       TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload  JSONB       NOT NULL DEFAULT '{}'::jsonb
);

-- Enforce immutability at the trigger level so even the table owner (the
-- operator who ran this migration) cannot edit history by accident.
CREATE OR REPLACE FUNCTION audit_events_reject_write()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only: % % is not allowed',
        TG_OP, TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS trg_audit_events_append_only ON audit_events;
CREATE TRIGGER trg_audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW
    EXECUTE FUNCTION audit_events_reject_write();

-- No role may mutate history. The guarded DO block keeps this file
-- standalone-safe on a database where 001 (agent_rls) was never applied.
REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_rls') THEN
        GRANT SELECT, INSERT ON audit_events TO agent_rls;
        REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM agent_rls;
    END IF;
END
$$;

-- Audit-shaped lookups.
CREATE INDEX IF NOT EXISTS idx_audit_events_ts ON audit_events (ts);
CREATE INDEX IF NOT EXISTS idx_audit_events_actor ON audit_events (actor);
CREATE INDEX IF NOT EXISTS idx_audit_events_action_resource
    ON audit_events (action, resource);
