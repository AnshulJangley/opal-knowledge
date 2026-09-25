<#
.SYNOPSIS
  opal egress watcher (no-install, Windows PowerShell 5.1).

  Samples the outbound TCP connections of the workbench process set every
  second or two and proves -- visibly, in the /network monitor and on the
  router audit chain -- that nothing dials a destination outside loopback and
  the operator egress allow-list.

  This is the "watch" half of the guard+watch egress control:
    * the router guard (router/egress.py) REFUSES unlisted destinations in
      code, before any socket opens;
    * this watcher OBSERVES what the whole workbench process set is actually
      dialing at the OS layer, and posts any external attempt (and periodic
      heartbeats) to the router, which chains them into the audit ledger and
      the /router/egress/events feed that the /network page shows.

  It never blocks anything and never writes outside the paths it is told to
  write to. Blocking (an OS-level egress deny) is the separate
  scripts/sandbox-firewall.ps1 control.

.PARAMETER RouterUrl
  Base URL of the model router (:8060). Default http://127.0.0.1:8060.
.PARAMETER IngestKey
  X-Session-API-Key value the router expects for POST /router/egress/report
  (same convention as the audit anchor). Defaults to $env:OPAL_INGEST_KEY,
  then $env:ROUTER_INGEST_API_KEY. When unset the watcher logs locally only.
.PARAMETER AllowHosts
  Comma/whitespace separated host[:port] egress allow-list (same value as the
  router's EGRESS_ALLOW). Loopback is always allowed and needs no entry.
.PARAMETER AllowFile
  Path to a JSON allow-list file {entries:[...]} (router ROUTER_EGRESS_FILE).
  Merged with AllowHosts.
.PARAMETER IntervalSeconds
  Seconds between sweeps. Default 1.5 (a sampling ceiling -- TCP that opens and
  closes between sweeps is not observed; the code guard is the deterministic
  layer for router-owned dials).
.PARAMETER HeartbeatEvery
  Post a heartbeat summary to the router every N sweeps (default 20).
.PARAMETER ListenPorts
  The workbench listening ports that identify the process set to watch. The
  watcher watches each listener PLUS its child processes (the agent-server's
  bash/editor children are captured this way).
.PARAMETER MaxSweeps
  Stop after N sweeps (default 0 = run until Ctrl+C).
.PARAMETER LogFile
  Optional path for a local append-only log. Default: none (console only).
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\egress-watch.ps1 `
      -IngestKey $env:OPAL_INGEST_KEY -AllowFile $env:OPAL_EGRESS_DIR\allow.json
#>
[CmdletBinding()]
param(
    [string]$RouterUrl = "http://127.0.0.1:8060",
    [string]$IngestKey = "",
    [string]$AllowHosts = "",
    [string]$AllowFile = "",
    [double]$IntervalSeconds = 1.5,
    [int]$HeartbeatEvery = 20,
    [int[]]$ListenPorts = @(3001, 8000, 8058, 8060, 11434, 18000, 18001),
    [int]$MaxSweeps = 0,
    [string]$LogFile = ""
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Continue"

if (-not $IngestKey) { $IngestKey = $env:OPAL_INGEST_KEY }
if (-not $IngestKey) { $IngestKey = $env:ROUTER_INGEST_API_KEY }
if (-not $AllowHosts) { $AllowHosts = $env:EGRESS_ALLOW }
if (-not $AllowFile) { $AllowFile = $env:ROUTER_EGRESS_FILE }

$script:LastWrite = [datetime]::Now
function Write-Log([string]$Msg) {
    # PS5.1 has no Get-Date -AsUTC (that arrived in PS 6) -- stamp UTC explicitly.
    $line = "{0}  {1}" -f ((Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")), $Msg
    Write-Output $line
    if ($LogFile) {
        try { Add-Content -Path $LogFile -Value $line -Encoding UTF8 } catch { }
    }
}

# -- helpers -----------------------------------------------------------------

function Test-LoopbackAddr([string]$Ip) {
    try {
        $addr = [System.Net.IPAddress]::Parse($Ip)
    } catch { return $false }
    return $addr.Equals([System.Net.IPAddress]::Loopback) -or
           $addr.Equals([System.Net.IPAddress]::IPv6Loopback) -or
           ($addr.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork -and
            $addr.GetAddressBytes()[0] -eq 127)
}

function Test-PrivateAddr([string]$Ip) {
    try { $addr = [System.Net.IPAddress]::Parse($Ip) } catch { return $false }
    $b = $addr.GetAddressBytes()
    if ($addr.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
        if ($b[0] -eq 10) { return $true }
        if ($b[0] -eq 172 -and $b[1] -ge 16 -and $b[1] -le 31) { return $true }
        if ($b[0] -eq 192 -and $b[1] -eq 168) { return $true }
        if ($b[0] -eq 169 -and $b[1] -eq 254) { return $true }   # link-local
        return $false
    }
    # IPv6: ULA fc00::/7 or link-local fe80::/10.
    return ($b[0] -eq 0xfc -or $b[0] -eq 0xfd -or $b[0] -eq 0xfe -and $b[1] -ge 0x80 -and $b[1] -le 0xbf)
}

# Loopback plus allow-list: only "external" remote IPs (public, or LAN not
# explicitly allowed) are red-flagged.
function Resolve-HostIps([string]$HostName) {
    $list = New-Object System.Collections.Generic.List[string]
    try {
        foreach ($a in [System.Net.Dns]::GetHostAddresses($HostName)) {
            if ($a.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
                $list.Add($a.ToString())
            } elseif ($a.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetworkV6) {
                $list.Add($a.ToString().ToLowerInvariant())
            }
        }
    } catch { }
    return $list
}

$script:AllowMap = @{}          # "<ip>|port"  or  "<ip>|*" -> True
$script:AllowResolvedAt = [datetime]::MinValue

function Update-AllowMap {
    $raw = @()
    foreach ($part in ($AllowHosts -split "[,\s;]+")) {
        $p = $part.Trim()
        if ($p) { $raw += $p }
    }
    if ($AllowFile -and (Test-Path $AllowFile)) {
        try {
            # ReadAllText auto-detects and strips a UTF-8 BOM (PS5.1 editors /
            # Set-Content -Encoding utf8 write one); ConvertFrom-Json chokes on it.
            $j = [System.IO.File]::ReadAllText($AllowFile) | ConvertFrom-Json
            foreach ($e in @($j.entries)) { if ($e -is [string] -and $e.Trim()) { $raw += $e.Trim() } }
        } catch {
            Write-Log "WARN allow-file unreadable: $AllowFile ($_)"
        }
    }
    $map = @{}
    foreach ($entry in $raw) {
        # entry = host[:port]
        $hostPart = $entry; $portPart = "*"
        if ($entry -match "^\[(.+)\]:(\d+)$") { $hostPart = $matches[1]; $portPart = $matches[2] }
        elseif ($entry -match "^(.+):(\d+)$") { $hostPart = $matches[1]; $portPart = $matches[2] }
        elseif ($entry -like "[[]*") { $hostPart = $entry.Trim('[', ']') }
        foreach ($ip in @(Resolve-HostIps $hostPart)) {
            $map["$ip|$portPart"] = $true
        }
    }
    $script:AllowMap = $map
    $script:AllowResolvedAt = [datetime]::Now
}

function Test-AllowAllowed([string]$Ip, [string]$Port) {
    if ($script:AllowMap.ContainsKey("$Ip|$Port")) { return $true }
    if ($script:AllowMap.ContainsKey("$Ip|*")) { return $true }
    # Re-resolve hostnames periodically in case DNS changed.
    if (([datetime]::Now - $script:AllowResolvedAt).TotalSeconds -gt 120) { Update-AllowMap }
    if ($script:AllowMap.ContainsKey("$Ip|$Port")) { return $true }
    if ($script:AllowMap.ContainsKey("$Ip|*")) { return $true }
    return $false
}

# -- workbench process set (listeners + descendants) -------------------------

$script:ProcCache = $null
$script:ProcCachedAt = [datetime]::MinValue

function Get-DescendantPids([int]$RootPid) {
    # Build a child->parent index from a (cached) Win32_Process snapshot.
    if ($script:ProcCache -eq $null -or (([datetime]::Now - $script:ProcCachedAt).TotalSeconds -gt 10)) {
        $script:ProcCache = @{}
        $script:ProcCachedAt = [datetime]::Now
        try {
            $all = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId
        } catch { return @() }
        foreach ($p in $all) {
            if ($p.ProcessId) {
                $ppid = if ($p.ParentProcessId) { $p.ParentProcessId } else { 0 }
                if (-not $script:ProcCache.ContainsKey([int]$ppid)) { $script:ProcCache[[int]$ppid] = @() }
                $script:ProcCache[[int]$ppid] += [int]$p.ProcessId
            }
        }
    }
    $found = New-Object System.Collections.Generic.HashSet[int]
    $queue = New-Object System.Collections.Generic.Queue[int]
    $queue.Enqueue($RootPid)
    while ($queue.Count -gt 0) {
        $cur = $queue.Dequeue()
        if ($script:ProcCache.ContainsKey($cur)) {
            foreach ($child in $script:ProcCache[$cur]) {
                if ($found.Add([int]$child)) { $queue.Enqueue([int]$child) }
            }
        }
    }
    return @($found)
}

function Get-WorkbenchPids {
    $set = New-Object System.Collections.Generic.HashSet[int]
    try {
        $listeners = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalPort -in $ListenPorts }
        foreach ($l in @($listeners)) {
            if ($l.OwningProcess -and $l.OwningProcess -gt 0) {
                [void]$set.Add([int]$l.OwningProcess)
                foreach ($d in @(Get-DescendantPids ([int]$l.OwningProcess))) { [void]$set.Add($d) }
            }
        }
    } catch { }
    # Force an array even when nothing is found -- an empty HashSet would
    # otherwise enumerate to nothing and $pids at the call site would be $null,
    # which .Count (under Set-StrictMode 2.0) rejects.
    if ($set.Count -gt 0) { return @($set) } else { return @() }
}

# -- router reporting --------------------------------------------------------

$script:ReportUrl = "$RouterUrl/router/egress/report".TrimEnd('/')
$script:HeartbeatCounters = @{ allowed_local = 0; allowed_lan = 0; external = 0 }
$script:RecentExternal = @{}   # "ip:port" -> ts of last report (dedupe)

function Send-Events([object[]]$Events) {
    if (-not $IngestKey) { return }        # local-only mode: log lines already emitted
    if ($Events.Count -eq 0) { return }
    $body = @{ events = $Events } | ConvertTo-Json -Depth 6
    try {
        $null = Invoke-RestMethod -Uri $script:ReportUrl -Method Post `
            -ContentType "application/json" -Headers @{ "X-Session-API-Key" = $IngestKey } `
            -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 10
    } catch {
        Write-Log "WARN could not report to router: $_"
    }
}

# -- main loop ---------------------------------------------------------------

Write-Log "egress-watch start router=$RouterUrl interval=${IntervalSeconds}s listenPorts=$($ListenPorts -join ',')"
Update-AllowMap
Write-Log "allow entries resolved: $($script:AllowMap.Count) ip|port keys"

$sweep = 0
while ($true) {
    $sweep++
    $batch = @()
    $pids = @(Get-WorkbenchPids)   # always an array (may be empty)
    if ($pids.Count -gt 0) {
        try {
            $conns = @(Get-NetTCPConnection -ErrorAction SilentlyContinue |
                Where-Object {
                    $_.RemoteAddress -and
                    ($_.State -eq "Established" -or $_.State -eq "SynSent") -and
                    $_.OwningProcess -and
                    ($pids -contains [int]$_.OwningProcess)
                })
        } catch { $conns = @() }
        $seen = @{}
        foreach ($c in $conns) {
            $ip = $c.RemoteAddress.Trim('[', ']')
            $port = [string]$c.RemotePort
            $key = "$ip|$port"
            if ($seen.ContainsKey($key)) { continue }
            $seen[$key] = $true
            if (Test-LoopbackAddr $ip) {
                $script:HeartbeatCounters.allowed_local++
                continue
            }
            if (Test-AllowAllowed $ip $port) {
                $script:HeartbeatCounters.allowed_lan++
                continue
            }
            # External / not allow-listed.
            $script:HeartbeatCounters.external++
            $nature = if (Test-PrivateAddr $ip) { "lan-not-allow-listed" } else { "public-external" }
            $procName = $c.OwningProcess
            try {
                $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
                if ($p) { $procName = $p.ProcessName }
            } catch { }
            $last = $script:RecentExternal[$key]
            $now = Get-Date
            if (-not $last -or (($now - $last).TotalSeconds -gt 30)) {
                Write-Log "EXTERNAL $nature  $ip`:$port  pid=$($c.OwningProcess) ($procName)"
                $batch += @{
                    source    = "watcher"
                    action    = "external"
                    component = "watch"
                    target    = "$ip`:$port"
                    host      = $ip
                    port      = [int]$port
                    pid       = [int]$c.OwningProcess
                    process   = $procName
                    reason    = "$nature not in egress allow-list"
                }
                $script:RecentExternal[$key] = $now
            }
        }
    }

    if ($sweep % $HeartbeatEvery -eq 0) {
        $sum = @{}
        foreach ($k in $script:HeartbeatCounters.Keys) { $sum[$k] = $script:HeartbeatCounters[$k] }
        $hb = @{
            source    = "watcher"
            action    = "heartbeat"
            component = "watch"
            reason    = ("sweep={0} processes={1} allowed_local={2} allowed_lan={3} external={4} external_dests={5}" -f `
                $sweep, $pids.Count, $sum.allowed_local, $sum.allowed_lan, $sum.external, $script:RecentExternal.Count)
        }
        $batch += $hb
        Write-Log "heartbeat $($hb.reason)"
    }

    if ($batch.Count -gt 0) { Send-Events @($batch) }
    if ($MaxSweeps -gt 0 -and $sweep -ge $MaxSweeps) {
        Write-Log "egress-watch stop after $sweep sweeps"
        break
    }
    Start-Sleep -Seconds $IntervalSeconds
}
