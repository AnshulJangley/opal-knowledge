# Desktop data plane — Docker is a prerequisite

**Status:** decided · 2026-09-09
**Applies to:** the Electron desktop build of the opal Sovereign AI Workbench

## The problem

The Electron app packages the UI and the opal agent-server. It does not
package the data plane. Three services live entirely outside the app bundle:

| Service | Where it runs today | Port |
|---|---|---|
| PostgreSQL + pgvector | Docker (`agentic-rag-postgres`) | 5432 |
| Neo4j | Docker (`agentic-rag-neo4j`) | 7687, 7474 |
| Ollama | native service | 11434 |

Before this decision, `electron/main.mjs` waited only on ports 8000, 18000 and
18001 — the UI and agent-server. Nothing in the desktop build knew the stores
existed. On a machine without them the app booted "successfully" and then
answered questions with no citations and no explanation, because retrieval was
returning empty rather than erroring.

## The decision

**Docker Desktop is a documented prerequisite of the desktop build.** The app
detects the data plane at startup and reports precisely what is missing; it
does not embed, bundle, or install it.

## Options considered

**Embed / replace the stores** — pgvector → SQLite + `sqlite-vec`, Neo4j →
recursive CTEs or an embedded graph. The best sovereignty story: a true
single-file appliance with no prerequisites. Rejected as the largest possible
rewrite: `db_utils.py`, `graph_utils.py`, `sql/schema.sql`, every migration,
and all of the SQL functions (`match_chunks`, `hybrid_search`) would be
rewritten, and `graphiti-core` is Neo4j-bound so the knowledge-graph builder
would be dropped entirely. It also cannot be started here — new native
packages cannot be fetched on an air-gapped box (see `OFFLINE_IMAGES.md`).

**Bundle native servers** — ship PostgreSQL and Neo4j binaries inside the app.
Keeps all SQL and Cypher unchanged. Rejected on packaging cost: Neo4j needs a
bundled JVM (~200MB+), builds must be produced per-OS, pgvector has to be
compiled into a portable Postgres build (that combination is not available
off-the-shelf), and Neo4j Community's GPLv3 licence needs review before
redistribution.

**Docker as a prerequisite** — chosen. Preserves 100% of the existing data
layer, ships soonest, and carries the least risk. The cost is a real one and is
accepted: end users must install Docker Desktop, which is heavy and slightly
weakens the "sovereign appliance" pitch.

## What the operator must have

1. **Docker Desktop**, running.
2. The two container images already present locally — `pgvector/pgvector:pg16`
   and `neo4j:5.26-community`. On an air-gapped box these arrive by
   `docker save` / `docker load`; see `OFFLINE_IMAGES.md`. There is no
   `docker pull` on this machine.
3. The containers started, either ad hoc (as today) or via
   `docker compose -f deployment/compose.yaml up -d` — read the header of
   `compose.yaml` first, the existing containers are not owned by compose.
4. **Ollama** running natively with at least the embedding model
   (`nomic-embed-text`) and one chat model.

## How the app enforces it

`electron/lib/data-plane-preflight.mjs` (opal repo) probes all three
services concurrently while the backend boots, so it adds no startup latency,
and classifies the result:

- **Ollama** is `required` — nothing infers without it.
- **Postgres** and **Neo4j** are `optional` — chat still works; document
  search, ingest, citations and graph queries do not.

`docker info` is probed too, but only to explain *why* the stores are down:
"Docker is installed but not running" is far more actionable than "PostgreSQL
is unreachable". Ports are env-overridable (`POSTGRES_PORT`, `NEO4J_BOLT_PORT`,
`OLLAMA_PORT`, `OPAL_DATA_PLANE_HOST`).

### The preflight never blocks startup

This is deliberate in both directions. With the stores down, chat is unaffected
and blocking would be worse than the problem. With Ollama down the app is not
much use, but the user can still reach the `/model-servers` page to repoint the
router — locking them out of the UI would remove the only available fix. The
report goes to the startup log (visible in the splash's "Show details" and the
terminal) at `warn` for a degraded plane and `error` for a missing required
service.

## Windows-only operator components — scoping (desktop-audit item 11)

A slice of the workbench is **Windows-specific and operator-launched**, and
must never be treated as part of the cross-platform app bundle or required
for startup on any OS:

| Component | Scope | Why it is Windows-only |
|---|---|---|
| `ocr_helper.ps1` (opal root) | OCR engine `win` for scanned PDFs/images (`Windows.Media.Ocr` + `Windows.Data.Pdf`) | WinRT + PowerShell 5.1; on macOS/Linux the OCR chain falls back to `tesseract`/`moondream` |
| `scripts/egress-watch.ps1` | OS-layer outbound-TCP watcher (posts to `/router/egress/report`) | PowerShell 5.1 + `Get-NetTCPConnection`; watcher, not firewall |
| `scripts/sandbox-firewall.ps1` | Coding-**egress** sandbox: per-image firewall deny (`opal-SBX-*` rules). **Not a security sandbox** — see the note below | Windows Firewall (per-image); requires an elevated shell for `-Apply`/`-Revert` |
| `deployment/audit-seal/install-seal-task.ps1` + `seal-audit.ps1` | Weekly `/router/audit/seal` Task Scheduler job | Task Scheduler + PowerShell |

> **On the word "sandbox".** `sandbox-firewall.ps1` is an *egress* control: it
> denies outbound connections from the agent's runtime images, nothing more. It
> provides no process, kernel, memory or CPU isolation, and it does not confine
> the agent's filesystem access — the agent can still write any file the OS
> account can write, so confidential material needs workspace separation or
> ACLs rather than the sandbox. It also scopes only the images it is told about.
> The script's own help repeats this under "HONEST LIMITS"; do not cite it as
> containment when describing this deployment.

Packaging rules (electron-builder / installers):

1. **None of these files may be bundled as app-invoked code** — they are
   operator tools that run in a repo checkout, not inside the packaged app.
   Do not add them to `files:`/`extraResources:` in
   `electron-builder.config.mjs`.
2. **Nothing in the app's startup path may probe or require them.** The
   preflight above is the only startup check and it touches none of these.
3. Each script is self-guarding: it exits with a clear message when run on a
   non-Windows host or without elevation, and defaults to a no-op plan run
   (`sandbox-firewall.ps1` dry-runs unless `-Apply` is passed).
4. These scripts are pure ASCII (house rule: PowerShell 5.1 reads UTF-8-no-BOM
   as ANSI, so non-ASCII mangles) — re-encoded 2026-09-10, byte-checked
   `[^\x00-\x7F]` clean, PS5.1 parse OK.

## Live health surfacing — shipped

The preflight above runs once, at boot. A container stopped *while* the app is
running was then still discovered the old way — as retrieval that silently
returns nothing. **That follow-up has since been delivered**; it is no longer an
open item. Two pieces, split across the process boundary exactly as the
follow-up note predicted:

| Piece | Location | What it does |
|---|---|---|
| Live watcher (Electron main) | `electron/lib/data-plane-watch.mjs` | Re-runs the service probes on a 30 s interval (`OPAL_DATA_PLANE_WATCH_MS`, floored at 5 s) and runs the expensive `docker info` probe only on a tick where something is already down. Edge-triggered: it pushes a report over the context bridge only when the health state actually changes. On by default (`OPAL_DATA_PLANE_WATCH=0` is the kill switch; boot-time preflight is unaffected by it). |
| In-app banner (React) | `src/components/features/alerts/data-plane-banner.tsx`, pure logic in `src/opal/data-plane/` | Renders an outage in the shell — tone `error` for a missing *required* service, `warning` for a degraded plane — naming each down service with its consequence and its fix command, plus "Check again" and a dismiss scoped to the current health state. Renders nothing in a browser build, where there is no bridge. |

So "a container stopped mid-session is silent" no longer holds while the app is
running.

### Known gap in that banner, and the `:8058` error

The **shipped** banner probes **Ollama, PostgreSQL and Neo4j only**, so it
cannot see the two Python services — the knowledge API (`:8058`) and the model
router (`:8060`). Its probe set *is* the preflight's: the packaged
`resources/app/lib/data-plane-preflight.mjs` in the 2026-09-13 `win-unpacked`
build defines exactly three services (`ollama`, `postgres`, `neo4j`) and
contains no reference to either port.

That gap is the cause of the bare-launch error
**`Failed to fetch. Tried http://127.0.0.1:8058`**: the renderer cannot reach
the knowledge API, and nothing in the shell's health report knows that service
exists, so the failure arrives with no explanation. The fix is to start the
Python services (`scripts/start-opal-stack.ps1` in the opal repo), not anything
the banner can do.

*Recorded, not fixed here — owned by another agent.* For context, the
uncommitted working tree already extends `electron/lib/data-plane-preflight.mjs`
to five services (adding `router` and `knowledge-api`, both `optional`, with
actionable hints) and the banner renders any down service generically; that
change is simply not in the packaged build yet.
