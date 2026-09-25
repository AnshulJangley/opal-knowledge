# Audit seal job (roadmap item 14)

Bounded, offline-verifiable audit windows: a weekly scheduled task posts an
operator checkpoint (a *seal*) to the router's `/router/audit/seal`, chaining a
`{tail_seq, tail_hash, entries}` record at the ledger tail, and writes a JSON
receipt beside the ledger. Anything that happens between two seals is bounded —
an auditor who has the ledger tail at any seal can verify everything since.

## Files

| File | Purpose |
|---|---|
| `seal-audit.ps1` | The seal itself: POST `/router/audit/seal`, write a receipt. Env-configurable (`ROUTER_SEAL_URL`, `ROUTER_SEAL_OUT_DIR`). |
| `install-seal-task.ps1` | Registers the weekly Windows task (`opal-audit-seal-weekly`, Sunday 03:17). |
| `opal-audit-seal-weekly.xml` | Reviewable task export; `schtasks /Create /TN ... /XML ... /F` as the no-script alternative. |
| `KEY_CUSTODY.md` | Where the HMAC key + ledger live, who may read them, mirroring, and failure/recovery. |

## Manual run (any time)

```powershell
powershell -ExecutionPolicy Bypass -File deployment\audit-seal\seal-audit.ps1
```

Point it at a non-default router with `$env:ROUTER_SEAL_URL`.

## Install the schedule

```powershell
powershell -ExecutionPolicy Bypass -File deployment\audit-seal\install-seal-task.ps1
# verify:
Get-ScheduledTask -TaskName opal-audit-seal-weekly | Format-List *
# or run on demand:
Start-ScheduledTask -TaskName opal-audit-seal-weekly
```

## Verify a seal landed

```powershell
# read-only check against the live router:
curl.exe -s http://127.0.0.1:8060/router/audit/verify
# last record kind should be "seal" with a tail_seq/tail_hash matching the
# receipt under %USERPROFILE%\.openhands\audit\seals\
```

Security note: `/router/audit/seal` is intentionally unauthenticated (loopback
operator endpoint). Keep the router loopback-bound; on a LAN-bound router
(`BIND_SCOPE=lan`) prefer a firewall rule or a reverse proxy guard before
exposing this endpoint.
