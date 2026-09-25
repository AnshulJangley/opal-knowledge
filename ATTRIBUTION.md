# Attribution

This repository is a modified fork of **agentic-rag-knowledge-graph**.

- Upstream: https://github.com/Alejandro-Candela/agentic-rag-knowledge-graph
- License: MIT — see [`LICENSE`](LICENSE), retained unmodified.

## What the `opal` changes are

- **Multi-upstream model router** (`:8060`) — a slug-keyed connection store
  with probe-based discovery, per-role routing (code / general / vision /
  embedding / reasoning), and qualified model ids. Decisions are logged to
  `router/decisions.jsonl`.
- **Automatic document grounding** — every fresh conversational request is
  retrieved against the local corpus and a `<KNOWLEDGE>` block is injected
  before forwarding, so answers can cite local documents.
- **Deny-by-default outbound egress guard** — an operator allow-list that
  refuses a public destination *before any socket opens*. Refusals are chained
  onto the audit ledger.
- **OCR ingest** for scanned PDFs and images, with a ranked engine chain.
- **Two-layer immutable audit ledger** — Python stdlib HMAC-SHA256 hash chain
  on the router, cross-anchored with the UI's WebCrypto chain. Append-only
  under a single-writer lock.
- **Operator identity** — every audit row attributes to a configured
  `OPAL_OPERATOR_ID`. The OIDC validator is complete but dormant; real
  per-user identity is not yet live.
- **SQL migrations** under `sql/migrations/` for tenant row-level security,
  document tombstoning, the audit table, hybrid-search repairs, and ingest
  idempotency. **Not all of these are applied** — check the ledger with
  `python scripts/migrate.py --status` before assuming a schema state.

## Companion repository

The desktop UI that consumes this service is a separate repository: `opal`.

## About this snapshot

Taken **2026-09-25** from a working tree that carried uncommitted changes, and
published as a **single commit** rather than with upstream history.

Two stray router log files (`router.log.bak-*`, `router.err.log.bak-*`) present
in the source working tree are **deliberately excluded** — they contain request
lines and audit-ledger paths and do not belong in a repository.
