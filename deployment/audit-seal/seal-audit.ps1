# Seal the opal router audit ledger (roadmap item 14)
#
# POSTs to the router's /router/audit/seal endpoint -- an operator checkpoint
# chained at the ledger tail -- and writes a JSON receipt next to the ledger so
# an unattended seal leaves an auditable artifact.
#
# Configurable via env:
#   ROUTER_SEAL_URL       default http://127.0.0.1:8060/router/audit/seal
#   ROUTER_SEAL_OUT_DIR   default %USERPROFILE%\.openhands\audit\seals
#
# The seal endpoint is unauthenticated by design and must stay loopback-bound
# (the router binds loopback unless BIND_SCOPE=lan). Never expose it on the
# institute network.

$ErrorActionPreference = 'Stop'

$RouterUrl = if ($env:ROUTER_SEAL_URL) { $env:ROUTER_SEAL_URL } else { 'http://127.0.0.1:8060/router/audit/seal' }
$OutDir    = if ($env:ROUTER_SEAL_OUT_DIR) { $env:ROUTER_SEAL_OUT_DIR } else { Join-Path $HOME '.openhands\audit\seals' }

try {
    $resp = Invoke-RestMethod -Uri $RouterUrl -Method Post -TimeoutSec 10
    New-Item -ItemType Directory -Force $OutDir | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $receipt = Join-Path $OutDir ("seal-{0}.json" -f $stamp)
    $resp | ConvertTo-Json -Depth 6 | Set-Content -Encoding utf8 $receipt
    Write-Output ("seal ok seq={0} entries={1} receipt={2}" -f $resp.seq, $resp.verify.entries, $receipt)
    exit 0
}
catch {
    Write-Output ("seal FAILED: {0}" -f $_.Exception.Message)
    exit 1
}
