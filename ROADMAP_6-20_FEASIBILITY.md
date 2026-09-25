# Roadmap 6–20 — feasibility map (2026-09-09)

Map of the pasted roadmap ("complete these tasks do this") against what is actually
possible on this air-gapped box today. Produced after finishing items **17** and **19**;
classifies each item 6–20, cites the code that already exists, and lists the decisions
only the user can make.

**Status legend**

| Mark | Meaning |
|---|---|
| ✅ DONE | implemented (verify state noted) |
| 🟢 NOW | actionable in this repo without external images or live-DB changes |
| 🟡 PARTIAL | part buildable/authorable now; the rest gated |
| 🔴 BLOCKED | requires an offline artifact (Docker image / model file) that is not on this box |
| ⚪ GATED | needs user approval to run against live data / production surfaces |
| ⛔ PARK | not appropriate to do yet (sequenced later) |

---

## Environment facts that drive everything

1. **Only two Docker images exist on this box: `neo4j` and a pgvector/pg16 postgres.**
   No keycloak / oauth2-proxy / traefik / openldap image is present anywhere.
   Air-gap rule = no `docker pull`, so **no new image can be obtained except by
   physically carrying one in** (`docker pull` + `docker save` on an online machine,
   USB transfer, `docker load` here).
2. **Ollama has only `qwen2.5-coder:0.5b`, `moondream`, `nomic-embed-text`, `tinyllama`.**
   No "larger model" for the general role yet. Same carry-in constraint (a GGUF on USB,
   then `ollama create` from a Modelfile).
3. **`agent/auth.py` already implements the complete Keycloak OIDC validator** — dormant
   until `OIDC_ISSUER` is set. Nothing about the validator needs to be written.
4. **`.env.example` already documents every OIDC var** (`OIDC_ISSUER`, `OIDC_AUDIENCE`
   default `agentic-rag`, optional `OIDC_JWKS_URL`, `OIDC_REQUIRED_ROLES`) with a warning
   that enabling it while Keycloak is down 401s every protected route.
5. **`deployment/keycloak/` is an empty placeholder** — the intended home for the realm
   import + provisioning scripts of item 7.
6. **There is no docker-compose file anywhere in the opal repo.** The neo4j + pg
   containers were started ad hoc (`docker run`), so item 6's "add Keycloak to a local
   Docker Compose" really means *author a new compose file that reproduces the current
   stack plus Keycloak* — there is nothing existing to extend.
7. **the opal backend is a git repo** (unlike the UI fork) → realm JSON + scripts are
   version-controllable, satisfying item 7's "commit".
8. **The router audit chain is live and versioned**: `/router/audit/seal` exists
   (`router/main.py:630`, `router/audit.py:364`) and an anchor endpoint
   (`/router/audit/anchor`, opal UI-recorder ledger tail) is already described in
   the router docstring (`router/main.py:13–15`).
9. **`agent/api.py` has no DELETE route** — `GET /documents/{document_id}` at line 906,
   but nothing removes a document. Item 18 is a real gap.

---

## Cluster 2 — Keycloak identity (items 6–12)

### 6. Keycloak in local Docker Compose (offline image) + wire OIDC_ISSUER into opal — 🔴 BLOCKED (image), 🟡 authorable now

- **Blocked on**: a keycloak image on the box (fact 1). Everything downstream waits on it.
- **Already done**: the opal wiring half. `auth.py` reads `OIDC_ISSUER` at
  authenticate time; `authenticate_request()` returns 401/403 correctly when enabled.
  There is **no code to write** to "wire OIDC_ISSUER into opal" beyond setting the env
  once a realm is live.
- **What can be authored now (commits):** a `deployment/compose.yaml` that reproduces the
  current neo4j + pgvector services **and** a keycloak service (image pinned + version
  commented as TBD) with `--import-realm` and a healthcheck, plus a one-page
  `OFFLINE_IMAGES.md` documenting the exact `docker pull/save/load` recipe for the chosen
  image.
- **Authored 2026-09-09** (not run — no image on box): `deployment/compose.yaml`
  (validated `docker compose config --quiet` exit 0), `OFFLINE_IMAGES.md`, and item 7's
  `deployment/keycloak/provision.sh` (see 7). Only `docker compose up -d keycloak` is
  implied once the image lands — the existing postgres/neo4j containers are not
  compose-owned.
- **Decision**: which image + version to pin (`quay.io/keycloak/keycloak` vs
  `bitnami/keycloak`)? Whichever the user can physically obtain sets the realm-export
  schema version for item 7.

### 7. opal realm + agentic-rag client + agent_user/engineering/finance roles; commit import + provisioning — 🟡 PARTIAL

- **Authorable now, no image:** a `deployment/keycloak/provision.sh` (curl against the
  Keycloak admin API, or `kcadm.sh`) that: creates realm `opal`, the confidential client
  `agentic-rag`, and realm roles `agent_user` / `engineering` / `finance`, then grants a
  service account / initial admin. This script is deterministic and reviewable without a
  live server.
- **Not authorable reliably offline:** the realm **export JSON**. A hand-authored realm
  file drifts against the real Keycloak's import schema; the trustworthy artifact comes
  from *running* Keycloak and exporting. So: commit the provisioning script now, generate
  the realm export on first live run and commit it then (item 7's "export/import" both
  become reproducible once the image exists).
- **Authored 2026-09-09**: `deployment/keycloak/provision.sh` (bash; env-configurable;
  idempotent — swallows 409s; realm opal + client agentic-rag with
  `directAccessGrantsEnabled` + redirect URIs `:8058/*`/`:8000/*` + realm roles
  agent_user/engineering/finance + users alice(engineering)/bob(finance) with role
  mappings + smoke-test echo). `bash -n` clean. The `import/README.md` documents the
  live-export recipe.
- Note: `auth.py` checks **both** `realm_access` and `resource_access` roles and
  `OIDC_REQUIRED_ROLES` filters to at least one required role — so which of the three roles
  map to which clients is a policy choice, not a code change.

### 8. Configure LDAP/AD federation — ⛔ PARK (needs an AD target + a live Keycloak)

- **Environment reality:** Windows 11 Home, single machine — there is **no local AD/LDAP
  directory** to federate. Federation would need either (a) an org AD/LDAP reachable over
  the institute LAN (the net-scope code supports LAN binds), or (b) a *test* LDAP
  container (`osixia/openldap`) — another image that isn't here.
- **Recommendation:** do not block 6/7/9–12 on this. Realm-role RBAC covers the stated
  agent_user/engineering/finance split without a directory. Park 8 until the user confirms
  a real LDAP/AD target exists.
- **Decision**: is there an AD/LDAP server on the institute LAN to federate to, or is this
  a local test container? If neither, park.

### 9. Postgres tenants + memberships tables, mandatory tenant filtering / RLS — 🟢 NOW (author + disposable-DB), ⚪ GATED (live DB)

- **Independent of Keycloak.** `auth.py` already puts `tenant_id` on `Principal`
  (from the `tenant` claim, falling back to `department`) — the identity seam for
  mandatory tenant filtering is designed.
- **Authorable now:** the DDL (tenants + memberships + row-level-ownership keys on
  documents/chunks/audit), RLS policies, and a small migration. **Prototype against a
  throwaway database** (a fresh `agentic_rag_rls` schema/db in the existing pg container)
  so nothing about it is risky.
- **Gated:** applying to the **live** `agentic_rag` DB and back-filling existing rows.
  `sql/schema.sql` is destructive and must never run against production — a new additive
  migration file is the right vehicle, but only with the user's go-ahead.
- **Decision**: run tenants/RLS against the live DB (with a committed additive migration),
  or keep it on a disposable instance until item 6 lands?
- **Prototype passed 2026-09-09**: `sql/migrations/001_tenants_rls.sql` applied cleanly to a
  throwaway `agentic_rag_rls_proto_*` DB (schema.sql first). 6/6 checks green on
  `agent_rls` (SET ROLE): superuser sees all; no-tenant → 0 rows (fail-closed); tenant=eng
  → exactly 1 doc; `hybrid_search` filtered to the eng tenant; cross-tenant INSERT and
  UPDATE both rejected (SQLSTATE 42501). Prod DB untouched.

- **App-side tenant scoping shipped 2026-09-10 (gated OFF).** `agent/tenant_scope.py`
  (`OPAL_TENANT_SCOPING_ENABLED`, default off) implements the mandatory-filter seam without
  touching live data: fail-closed ownership filter on `/search/{vector,graph,hybrid}`,
  `GET /documents/{id}` (cross-tenant 404), `GET /documents`; no tenant → 0 results; tenant
  column absent (001 gated) → 0 results + loud log; column probe cached per process
  (restart clears); graph search gated on tenant-presence only (corpus-level facts). Ingest
  routes deliberately NOT scoped (no ownership-assignment path while 001 is gated) — flagged
  boundary. 30 new tests + 44 regression, disposable-DB probe passed then dropped. **D3
  still open** for the live apply (001 + flag flip).

### 10. Identity-tied DB-level append-only audit fed into the existing router+UI hash chain — 🟢 NOW (mechanics), 🟡 PARTIAL (identity)

- The hash-chain plumbing exists (`router/audit.py`). Two capture sources already anchor
  into it (router-origin events and, via `/router/audit/anchor`, the opal UI
  recorder); this item adds DB-level append-only events **carrying principal identity**.
- **Now:** author the append-only audit table (immutable rows, no UPDATE/DELETE grant),
  the write path, and chaining into `router/audit.py` so DB events share the same ledger
  the UI renders. Unit-testable today with a synthetic actor identity.
- **Identity completeness** (actor = the real Keycloak subject) only lands once tokens
  flow (item 6+). Until then, capture what the router already knows about the caller.
- Watch the standing constraint: the audit append path must never fail or delay the
  request it records — same rule applies to the DB-write variant (queue or fire-and-forget).

- **DB-level append-only audit mechanics shipped 2026-09-10 (gated OFF).**
  `agent/audit_db.py` (`OPAL_DB_AUDIT_ENABLED`, default off): `record()` inserts an
  immutable `audit_events` row (awaited, never raises) and fire-and-forget chains
  `kind=db_audit, source=agent-db` into the router ledger via `audit_feed.fire` (no-op while
  `ROUTER_INGEST_API_KEY` unset). Migration `sql/migrations/003_audit_events.sql`: trigger
  refuses UPDATE/DELETE even for the owner, `REVOKE UPDATE/DELETE/TRUNCATE FROM PUBLIC`,
  guarded `agent_rls` grant (applies standalone). Actor from `request.state.principal`
  (anonymous when OIDC off) — the true Keycloak subject still waits on item 6+.
  30 new tests. **Go live later:** `OPAL_DB_AUDIT_ENABLED=1` + apply 003.

### 11. oauth2-proxy or Traefik in front of opal — 🔴 BLOCKED (image) + design open

- **Blocked on**: either image not present (fact 1).
- **Design open, and it is not just a proxy drop-in**: opal is served by a Vite dev
  server at `:8000` talking to a local agent server with its own auth model. oauth2-proxy
  injects identity via `X-Auth-Request-*` headers; the agent server would have to **trust
  those headers**, and browser flows need a callback path. That is real integration work on
  the opal fork, not a config line.
- **Recommendation:** decide *which* proxy first and treat the trust boundary (does the
  local agent server accept header-asserted identity, and from which network?) as a small
  design doc before any image arrives.
- **Decision**: oauth2-proxy vs Traefik (and whether it fronts only the UI at `:8000` or
  also the opal/router ports).

### 12. Integration tests against a disposable Keycloak realm — 🟢 NOW (mocked-JWKS precursor), 🔴 BLOCKED (live realm)

- **The real integration test** (boot a throwaway realm, mint real tokens, exercise
  `validate_token` + the 401/403/200 matrix) needs the image. Do it in a disposable
  `kc.sh start-dev` container once item 6 unblocks — never against a shared realm.
- **Now, without any image:** a unit test that spins a locally-generated RSA signing key,
  forges RS256 tokens with the right issuer/audience/roles (and wrong ones), and runs
  `auth.py`'s `validate_token`/`authenticate_request` against a mocked JWKS. This
  de-risks the live test and locks the validator's behaviour today.
- **Shipped 2026-09-09**: `tests/agent/test_auth.py` — 18/18 green (claim mapping,
  realm+resource role union, tenant fallback to `department`, required-role 403s, full
  401 matrix incl. unknown kid / wrong audience / wrong issuer / expired / missing exp /
  garbage token, and `authenticate_request` gating). Runs with
  `-o addopts=""` (coverage addopts excluded for single-file runs).
- This ships **before** 6–8 so the validator is proven independently of Keycloak
  availability.

---

## Cluster 3 — Known gaps (items 13–20)

### 13. opal direct-access audit — agent's own `/search/hybrid` curls + document reads as a third capture source — 🟢 NOW

- Meaning: when the agent (or a client) talks **directly to opal** rather than
  through the router, those accesses are not on the ledger. Capture sources today: router-
  origin + opal UI recorder (item 10 context). This adds the **agent/direct** source.
- **Now:** instrument the protected `agent/api.py` routes (`/search/hybrid`,
  `/search/vector`, `/search/graph`, `GET /documents/{id}`, `/documents/ingest*`) to post
  a read/ingest event into the router audit chain (or the shared append-only store the
  router hashes), tagged `source=agent-direct`. Must never delay the request (standing
  rule). Unit-test the capture path.
- No external dependency. This is the natural companion to item 10 (same ledger).

### 14. Periodic `/router/audit/seal` + key-custody story — 🟢 NOW (ops + doc), ⚪ GATED (ops schedule)

- The endpoint **already exists** (`POST /router/audit/seal`, `router/main.py:630`;
  `audit.seal()` writes an operator checkpoint at the chain tail). The gap is *cadence*
  (periodic seals so offline verification has bounded windows) and *key custody* (who/what
  holds the verification key and the copy of the ledger tail when the box is unattended).
- **Now:** a small scheduled task (Windows Task Scheduler → `curl -X POST .../router/audit/seal`)
  at a chosen interval, plus a short `KEY_CUSTODY.md` (where the private key and a mirrored
  ledger copy live; who can read them; what happens if the disk dies). Reversible, additive,
  low-risk.
- **Decision**: seal cadence and whether a second physical copy of the ledger key exists.

### 15. Larger model on the general role once pulled — 🔴 BLOCKED (model file)

- Router per-role assignment already works (`router/registry.py` + connections/model
  routing on `:8060`); once a bigger model is on Ollama it is a one-line registry/role
  change, not engineering.
- **Blocked on**: sourcing a bigger GGUF offline (fact 2). `.env.example` and prior notes
  point at `qwen2.5:14b`-class for graphiti.
- **Decision**: which model file to carry in (size vs 0.5B under-citing), and whether the
  general role shares it with graphiti or keeps a distinct code/coder model.

### 16. `/search/graph` sparse in rule mode; revisit with graphiti after a bigger model — ✅ DONE (sparsity tuning 2026-09-10), ⛔ PARK (graphiti upgrade still behind 15)

- Not a defect: `GRAPH_BUILD_MODE=rule` is keyword-extraction-only by design and documented
  as sparse; the README/.env frame graphiti as the fix once a big enough model exists.
- **Sparsity tuning shipped 2026-09-10 (`tests/ingestion` 75 passed).** New
  `agent/graph_plan.py` (pure-stdlib deterministic planner); `add_deterministic_document`
  (`agent/graph_utils.py`) is now a thin executor over it. uuid5 keys unchanged
  (`agni:entity:{label}:{name}`, etc.) so re-ingests MERGE onto the same nodes.
  Case-insensitive extractors in `ingestion/graph_builder.py` (lowercase both sides, emit
  canonical display form, `sorted(...)` output). `RELATES_TO` now carries a `weight`
  property (co-occurring-chunk count) so the workbench can threshold noisy pairs without
  dropping edges. Deliberately NOT done: singular/plural heuristics, word-boundary
  tightening (both would corrupt matches); case-folding NOT in the planner (would fork live
  node uuids → graph fragmentation). Live corpus NOT re-ingested; graph unchanged on disk.
  **Follow-up done 2026-09-10:** `agent/api.py` now imports `document_uuid` from
  `agent/graph_plan.py` (single-sourced; the old inline `uuid5("agni:document:…")` at the
  graph-purge site removed — byte-identical derivation); full suite 395 passed.
- Graphiti upgrade remains parked behind 15 (D7).

### 17. `/health` llm_connection:false cosmetic (localhost → ::1, Ollama IPv4-only) — ✅ DONE (verified)

- **Fix applied** in `agent/api.py`: `_probe_tcp` now resolves via
  `loop.getaddrinfo(host, port, type=SOCK_STREAM)` and probes each sockaddr (IPv6 *and*
  IPv4) until one opens, so `localhost` no longer fails on the ::1-first resolution when
  Ollama is bound to IPv4 only.
- **Verified** 2026-09-09: in-process TestClient `GET /health` → `status:healthy,
  llm_connection:true`; a standalone probe showed `localhost → [::1 (TimeoutError),
  127.0.0.1 OPEN]`. The long-running `:8058` server still runs pre-fix code and reports
  `false` until restarted (cosmetic field only — restart is the user's call).

### 18. No per-document delete API — 🟢 NOW

- Confirmed: no DELETE route in `agent/api.py` (`GET /documents/{document_id}` exists,
  ingest POSTs exist).
- **Now:** design + implement `DELETE /documents/{document_id}` that removes the document
  row, its vector chunks (PG), and its Neo4j nodes/edges — and decide the **hard-delete vs
  tombstone** question first, because the audit ledger is append-only: a hard delete leaves
  a ledger that says the doc existed but no way to re-derive its contents; a tombstone
  keeps audit integrity. Guard with the same net-scope/bearer path other routes use
  (tenant check once item 9 exists).
- **Decision**: hard delete (simple, ledger/record divergence accepted) or tombstone
  (audit-consistent, keeps a placeholder row).

### 19. Three pre-existing red opal chat tests — ✅ DONE (verified)

- Both files now green: `chat-input-actions.test.tsx` **16/16**, `skill-install-restart-
  banner.test.tsx` **6/6** (2026-09-06 runs).
- Root cause: the active-store registry only ever holds `kind: "local"` backends
  (`keepLocalBackends` in `src/api/backend-registry/active-store.ts`), so the old tests'
  `setRegisteredBackends([cloudBackend])` silently seeded an empty list. Fixed by mocking
  the seam the components actually read — the `useActiveBackend` hook — and overriding it
  per-test to resolve a cloud backend.
- **Verify pending**: `npx eslint` on the two edited test files (Bash was down).

### 20. Ingest confidential sample documents after 6–11 reviewed — ⛔ PARK

- Gated exactly as the roadmap says: only after the identity/tenant work is reviewed so the
  samples land under tenant/RLS/audit rules rather than before them.

---

## Decision list (only the user can answer these)

| # | Decision | Blocks | Default if unanswered |
|---|---|---|---|
| D1 | How to source a Keycloak image offline (which image/version, carried in via `docker save`/`load`)? | 6, 7, 11, 12-live | Stays 🔴; provisioning scripts authored but unrun |
| D2 | Is there a real AD/LDAP server to federate (LAN) or only a test container? | 8 | Park 8; realm-role RBAC covers the stated split |
| D3 | Run tenants/RLS against the **live** DB via additive migration, or keep on a disposable instance for now? | 9 | Disposable DB prototype; live apply waits |
| D4 | oauth2-proxy vs Traefik, and what it fronts (UI at :8000 only, or also opal/router)? | 11 design | Defer design doc until an image path exists |
| D5 | Per-doc delete: hard delete vs tombstone (audit ledger is append-only)? | 18 | Tombstone — ✅ shipped 2026-09-09 (T-18); a later hard-purge can drop tombstones |
| D6 | Seal cadence + second physical copy of the ledger key? | 14 | Weekly seal; single key copy documented as a risk |
| D7 | Which bigger model file to carry in (size vs citation quality), and its role split? | 15, 16 | Stay on 0.5B until a GGUF is chosen |

## No-decision next actions — done (2026-09-09)

1. ~~Verify item 17~~ ✅ in-process `/health` probe → `llm_connection:true` (see 17).
2. ~~Verify item 19 lint~~ ✅ `npx eslint` clean on the two edited opal test files
   (incl. the now-unused `import/first` disable removal).
3. ~~Ship item 12's mocked-JWKS validator unit tests~~ ✅ `tests/agent/test_auth.py`, 18/18.
4. ~~Draft compose + provisioning + OFFLINE_IMAGES.md~~ ✅ `deployment/compose.yaml`,
   `deployment/keycloak/provision.sh`, `deployment/OFFLINE_IMAGES.md`,
   `deployment/keycloak/import/README.md`. Runs the moment D1 is answered.
5. ~~Prototype item 9 tenants/RLS on a disposable DB~~ ✅ 6/6 checks green
   (`sql/migrations/001_tenants_rls.sql`), prod DB untouched.
6. ~~Scope items 13, 14, 18 as small implementable tasks~~ ✅ below.
7. ~~T-13 direct-access audit capture~~ ✅ shipped + live-verified 2026-09-09
   (`agent/audit_feed.py` → `POST /router/audit/ingest`, source=`agent-direct`;
   7 routes instrumented; 14 agent + 8 router tests; live `:8070` chain verify).
8. ~~T-14 seal cadence + key custody assets~~ ✅ shipped 2026-09-09
   (`deployment/audit-seal/` — `seal-audit.ps1`, weekly task installer + XML,
   `KEY_CUSTODY.md`, README; seal POST live-verified on `:8070`). Installing the
   schedule itself stays user-gated (D6).
9. ~~T-18 per-document delete API~~ ✅ shipped + DB-verified 2026-09-09
   (tombstone `002_document_delete.sql`, `soft_delete_document`, `DELETE
   /documents/{id}` → 204/404, Neo4j `:Document`+`MENTIONS` purge; 8 route tests,
   15/15 disposable-DB checks on fresh schema.sql+001+002, prod DB untouched).

## No-decision next actions — done (2026-09-10)

1. ~~Tune rule-mode graph sparsity (item 16)~~ ✅ `agent/graph_plan.py` deterministic
   planner + case-insensitive extractors + `RELATES_TO.weight`; `tests/ingestion` 75 passed.
2. ~~Ship item 10's DB-level append-only audit mechanics~~ ✅ `agent/audit_db.py`
   (`OPAL_DB_AUDIT_ENABLED`, off) + migration 003 + router-ledger chaining — gated.
3. ~~Ship item 9's app-side tenant scoping~~ ✅ `agent/tenant_scope.py`
   (`OPAL_TENANT_SCOPING_ENABLED`, off), fail-closed; D3 still open for the live apply.
4. ~~Gate `scripts/migrate.py` against bare applies~~ ✅ bare apply REFUSES (exit 2) before
   any connection; `--apply-signed-off <file>|all` required.
5. ~~ASCII-re-encode `egress-watch.ps1` / `sandbox-firewall.ps1`~~ ✅ pure-ASCII
   byte-checked, PS5.1 parse OK (PS5.1 reads UTF-8-no-BOM as ANSI).
6. ~~Electron process supervisor (desktop item 12)~~ ✅ `electron/lib/supervisor.mjs`,
   gated `OPAL_SUPERVISOR=1` (default off, byte-identical fallthrough); 9/9 vitest.
7. ~~Router audit single-writer enforcement (desktop item 13)~~ ✅ OS advisory lock on
   `<ledger>.lock` + key-pinning tail-HMAC; second writer refused loudly; `tests/router`
   146 passed; LIVE on :8060 after restart (tail seq 44, `verify` ok, `anchor` 200 after
   the key unification).
8. ~~Single-source `document_uuid` into `agent/api.py` (item 16 follow-up)~~ ✅ api.py
   imports `graph_plan.document_uuid` (inline uuid5 removed); full suite 395 passed.

## Scoped task specs — items 13, 14, 18 (all 🟢 NOW, no decisions needed)

### T-13 — opal direct-access audit capture path

**Goal:** every protected `agent/api.py` route posts a read/ingest event to the same
append-only store the router hashes, tagged `source=agent-direct`, so direct-to-opal
accesses (bypassing the router) are on the ledger.

- **Instrument these routes** (net-scope/bearer-gated): `/search/hybrid`,
  `/search/vector`, `/search/graph`, `GET /documents/{document_id}`,
  `POST /documents/ingest*`.
- **Write path:** reuse `router/audit.py`'s append chain from the agent process (HTTP post
  to the router's audit append endpoint — verify the exact endpoint/shape in
  `router/main.py`), or a direct shared-store append if that is the existing seam. Must be
  **fire-and-forget**: never await on it in the request path (standing rule — audit must
  not fail or delay the request it records).
- **Fields:** event type (read/ingest), source=`agent-direct`, resource
  (route + document id), actor identity from `request.state.principal` when OIDC is on
  (fall back to a synthetic/anonymous marker when off — same rule as item 10).
- **Tests:** unit-test the capture path with a fake append endpoint; assert (a) the event
  is enqueued/posted, (b) a dead/slow append target never fails the underlying request
  (inject a hung fake, assert request still 200).
- **Verification:** in-process TestClient exercising one instrumented route against a
  fake ledger; then a live router-append smoke check on `:8070` isolated env (job-tmp
  recipe), never touching real `~/.openhands/audit/` or `router/connections.json`.

### T-14 — Periodic `/router/audit/seal` + key custody

**Goal:** bounded, offline-verifiable audit windows + a documented key-custody story.

- **Cadence:** one Windows Task Scheduler task that POSTs `/router/audit/seal` on a
  schedule (proposed default: weekly, Sunday 03:17 local — off-peak). Ship the `.xml`
  export + a one-line `schtasks /create` command in a `deployment/` doc so it is
  reproducible, not a click-click wizard.
- **Key custody:** `KEY_CUSTODY.md` — where the verification private key lives, who/what
  may read it (box owner only), where a mirrored copy of the ledger tail is kept, and the
  recovery steps if the disk dies (re-derive chain from router + mirrored copy; gap = the
  delta since the last mirror). Document the risk of a single copy explicitly.
- **Verification:** run the seal POST once against the isolated `:8070` router; confirm
  the seal row appears in the ledger tail (read-only). The schedule itself is user-gated
  to enable (⚪ — D6), the *assets* (script + doc + schtasks recipe) are not.

### T-18 — Per-document delete API

**Goal:** `DELETE /documents/{document_id}` on `agent/api.py` that removes the document,
its PG vector chunks, and its Neo4j nodes/edges.

- **Design (decision-free default):** **tombstone**, not hard delete — the ledger is
  append-only and a hard delete leaves audit rows pointing at nothing. Implementation:
  `documents.deleted_at TIMESTAMPTZ NULL` (+ partial index `WHERE deleted_at IS NULL`);
  DELETE route sets `deleted_at=now()` and soft-hides from reads (`match_chunks`,
  `hybrid_search`, `GET /documents/{id}` filter on `deleted_at IS NULL`); Neo4j nodes
  relabelled `:DeletedDocument` (kept for audit) or removed — decide on the cheaper path
  during implementation and note it. A later hard-purge task (beyond audit window) can
  physically drop tombstones.
- **Guard:** same net-scope/bearer path as other routes; tenant check once item 9's
  app-side `SET ROLE agent_rls` lands (T-9 follow-up).
- **Tests:** unit-test the route (soft-delete sets flag; read/search routes stop returning
  it; second DELETE → 404 or idempotent 204 — pick one, assert it); assert Neo4j cleanup
  against the running container's graph (read-only assertions).
- **Migration:** additive `sql/migrations/002_document_delete.sql` (idempotent column +
  index). Never part of schema.sql.

### Results — T-13 / T-14 / T-18 all shipped and verified (2026-09-09)

**T-13** — `agent/audit_feed.py` (fire-and-forget feed, never raises, 1.0 s timeout,
`X-Session-API-Key` auth) + `POST /router/audit/ingest` in `router/main.py` (503 without
`ROUTER_INGEST_API_KEY`, 401 wrong key, returns `{ok, seq}`). Instrumented
`/search/{vector,graph,hybrid}`, `GET /documents/{id}`, `POST /documents/ingest*` with
`document_read` / `ingest` events carrying actor from `request.state.principal` (anonymous
when OIDC off). Live-verified: real `post_audit_event` → isolated `:8070` router → ledger
entries `source=agent-direct`, chain verifies (genesis `prev_hash=108c8375…`).
Tests: `tests/agent/test_audit_feed.py` 14/14, `tests/router/test_audit_feed.py` 8/8.

**T-14** — `deployment/audit-seal/` ships `seal-audit.ps1` (POST `/router/audit/seal`,
writes `seal-<stamp>.json` receipt), `install-seal-task.ps1` + `opal-audit-seal-weekly.xml`
(weekly Sunday 03:17, least-privilege, `schtasks /Create /XML` alt), `KEY_CUSTODY.md`
(key location/mirror/recovery), `README.md`. Live-verified on `:8070`: `seal ok seq=1
entries=2`. Installing the task on this box remains user-gated (D6).

**T-18** — tombstone delete. `sql/migrations/002_document_delete.sql` adds `deleted_at`
+ partial active index and redefines `match_chunks`/`hybrid_search`/`get_document_chunks`/
`document_summaries` to filter `deleted_at IS NULL` (CREATE OR REPLACE preserves RLS
grants). `agent/db_utils.py`: `soft_delete_document`, `get_document`/`list_documents`
filter tombstones. `agent/api.py`: `DELETE /documents/{id}` → 204 (missing/already-deleted
→ 404), audits `document_delete`, best-effort Neo4j purge of the source-keyed `:Document`
node + `MENTIONS` edges (entities are corpus-level and survive). Neo4j node is deleted
rather than relabelled `:DeletedDocument`: the uuid is source-keyed, so a still-live
sibling sharing that key would be mislabelled.
Tests: `tests/agent/test_document_delete.py` 8/8; full agent+router suite 284/284.
Disposable-DB: 15/15 on a fresh `schema.sql`+001+002 database (all paths return pre-delete,
0 post-delete, row physically retained, second DELETE no-op, migration re-apply idempotent),
DB dropped afterwards. **Live rollout 2026-09-09 (signed off):** 002 applied to the live
`agentic_rag` DB (22 docs) after a full `pg_dump` restore point at
`~/.openhands/db-backups/agentic_rag_pre_002_20260909-180120.sql`; opal restarted onto
the new code — `GET /documents` returns all 22 (no 500), `DELETE /documents/{id}` live
(404 probe on a fake id), `/health` now `healthy`/`llm_connection:true` (item 17 fix).
Migration 001 (tenants/RLS) is **still not** applied — D3 remains open.

---

**Back to decisions:** D1–D7 remain exactly as the table above — everything authorable
without an image or a live-DB/live-surface change is now authored and verified (through the
2026-09-10 batch, see the No-decision section above); the next blocked step is D1 (carrying
in a Keycloak image) which unblocks 6/7/11/12-live, and D3/D5 which gate live-DB work.
Item 16's sparsity tuning is shipped; the graphiti-upgrade half of 16 stays parked behind D7.
