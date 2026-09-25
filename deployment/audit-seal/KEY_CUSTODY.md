# Audit ledger key custody (roadmap item 14)

The router's immutable audit ledger (`router/audit.py`) is an HMAC-SHA256 hash
chain. Every entry's MAC is computed with a 32-byte secret key the router
process holds. That key is the *verification* key — anyone holding it can
verify the chain; losing it makes the chain unverifiable. This page records
where it lives, who may read it, and what happens when things go wrong.

## Where the key and ledger live

| Thing | Default location | Env override | Notes |
|---|---|---|---|
| HMAC verification key | `%USERPROFILE%\.openhands\audit-keys\ledger.key` | `OPAL_AUDIT_KEY_DIR` or `ROUTER_AUDIT_KEY_FILE` | 32 random bytes, created on first router start, `0600` best-effort |
| Ledger file | `%USERPROFILE%\.openhands\audit\ledger.jsonl` | `OPAL_AUDIT_DIR` or `ROUTER_AUDIT_FILE` | append-only JSONL, one chained record per line |
| Seal receipts | `%USERPROFILE%\.openhands\audit\seals\seal-<stamp>.json` | — | written by the weekly seal job |

All paths are env-overridable and live **out of the repo tree** so neither the
key nor the ledger can be committed by mistake.

### Key and ledger are in separate directories by default

The HMAC key (`ledger.key`) and the ledger it authenticates (`ledger.jsonl`)
default to **different directories** — `audit-keys\` and `audit\` respectively.
This means an operator can grant read access to the ledger for compliance review
without exposing the key that authenticates it.

Environment variables that control the split:

| Variable | Purpose | Default |
|---|---|---|
| `OPAL_AUDIT_DIR` | Directory for the ledger and seal receipts | `%USERPROFILE%\.openhands\audit` |
| `OPAL_AUDIT_KEY_DIR` | Directory for the HMAC key only | `%USERPROFILE%\.openhands\audit-keys` |
| `ROUTER_AUDIT_FILE` | Full path override for the ledger file | `<OPAL_AUDIT_DIR>\ledger.jsonl` |
| `ROUTER_AUDIT_KEY_FILE` | Full path override for the key file | `<OPAL_AUDIT_KEY_DIR>\ledger.key` |

**Backward compatibility:** if `OPAL_AUDIT_DIR` is set but `OPAL_AUDIT_KEY_DIR`
is not, the key directory falls back to the same value as `OPAL_AUDIT_DIR` — so
existing single-directory deployments are unaffected. Multi-user or audited
deployments should set `OPAL_AUDIT_KEY_DIR` to a restricted volume, an
encrypted container, or a USB stick.

Verify the actual paths on this box with:

```powershell
Get-ChildItem $env:USERPROFILE\.openhands\audit
Get-ChildItem $env:USERPROFILE\.openhands\audit-keys
```

## Who may read it

- The local Windows account the router runs under (this single-operator
  workbench) — that account's file ACL is the boundary.
- Nothing else. The key is never embedded in config, env, the repo, or the
  ledger itself.
- The router's own `/router/audit/verify` endpoint re-reads the key to replay
  the chain; the UI's audit page renders that replay.

## Mirroring (the recommended copy)

A single key copy is the documented risk (decision D6's default). Reduce it by
copying **both** the key and the ledger to a second location — an encrypted
container on a second drive, or a USB stick kept with the machine — at the same
cadence as the seal (weekly):

```powershell
# after a seal run, from the workbench:
Copy-Item "$env:USERPROFILE\.openhands\audit\ledger.jsonl" <mirror-dir>\
Copy-Item "$env:USERPROFILE\.openhands\audit\ledger.key"   <mirror-dir>\
Copy-Item "$env:USERPROFILE\.openhands\audit\seals\*"      <mirror-dir>\seals\
```

The mirrored files are the recovery source; keep the mirror offline (a backup
that is online is a backup that can be tampered with in the same incident).

## Failure and recovery

- **Ledger file corrupts / is tampered with.** `verify()` reports the first
  broken `seq` and reason. Restore from the mirror, then check the seal
  receipts for the last known-good tail (`tail_seq`/`tail_hash`).
- **Key file lost.** The chain cannot be HMAC-verified (every MAC is
  unverifiable), though the `prev_hash` links still detect alteration. Restore
  the key from the mirror; a router restart re-derives the tail from disk, so a
  restored key + ledger resume verifying immediately.
- **Key and ledger both lost.** The chain is unrecoverable — the genesis
  pre-image is a constant, but without the prior tail a fresh ledger starts a
  *new* chain at seq 0. The audit gap equals the time since the last mirror
  (bounded by the seal cadence). Delete the stale files, restart the router to
  mint a fresh key + genesis, and record the incident.
- **Disk dies.** Same as above; the offline mirror is the restore point. The
  window you cannot reconstruct is exactly the delta since the last mirror —
  which is why the seal + mirror cadence is the guarantee.

## Test it

```powershell
# Isolated smoke check (never touches the real ledger):
#   boot a throwaway router with ROUTER_AUDIT_FILE / KEY_FILE overridden,
#   then run the seal script pointed at it:
$env:ROUTER_SEAL_URL = "http://127.0.0.1:8070/router/audit/seal"
powershell -ExecutionPolicy Bypass -File deployment\audit-seal\seal-audit.ps1
#   => "seal ok seq=N ... receipt=..."  and  /router/audit/verify says ok:true
```
