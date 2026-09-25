<#
.SYNOPSIS
  opal coding-sandbox egress deny (Windows Defender Firewall, PS5.1).

.DESCRIPTION
  Pins the outbound egress of the coding-agent runtimes to loopback + the same
  operator egress allow-list the router guard (router/egress.py) and the agent
  guard (agent/agent_egress.py) enforce in code.

  This is the OS-layer half of the guard + watch + deny control:
    * layer 1 - the code guards REFUSE a public destination before a socket
      opens, for every dial they own;
    * layer 2 - scripts/egress-watch.ps1 OBSERVES and reports (it blocks
      nothing);
    * layer 3 - THIS script, which denies at the OS layer so a child the agent
      spawns (bash/python/node) cannot reach off-box even if the code guard were
      bypassed or its call site forgotten.

  ---------------------------------------------------------------------------
  RULE PRECEDENCE - why the previous revision would have bricked the workbench
  ---------------------------------------------------------------------------
  Windows Firewall evaluates rules in this order: Windows Service Hardening
  rules, connection security rules, authenticated-bypass allow rules, BLOCK
  rules, then ALLOW rules. A BLOCK rule therefore beats an ALLOW rule that
  matches the same traffic. An allow rule can refine a default action; it can
  NOT punch a hole in a block rule (only an IPsec authenticated-bypass rule
  can, and this workbench has no IPsec).

  So the shape "block everything for image X, then allow X -> the allow-list"
  cannot work: the unscoped block wins and every allow rule beside it is
  decoration. The previous revision of this script wrote exactly that - an
  unscoped -Action Block plus -Action Allow rules for the same programs - and
  applying it would have cut the agent's own loopback traffic to Ollama :11434,
  Postgres :5432, Neo4j :7687 and the router :8060.

  The correct shape is subtraction, not exception. This script emits NO allow
  rules. The block rule's -RemoteAddress is the address space MINUS loopback
  MINUS the operator allow-list, so the allow-list is carved out of the block
  set itself: there is no allow rule left to be overruled, and no block rule
  that can match a loopback peer.

  ---------------------------------------------------------------------------
  LOOPBACK AND THE LOCAL SERVICES CANNOT BE BLOCKED
  ---------------------------------------------------------------------------
  This is structural, not a promise:
    1. every block rule carries an explicit -RemoteAddress list; "Any" is never
       written, so a rule can never match the whole address space;
    2. the block set is BUILT by subtracting 127.0.0.0/8 and ::1 from the
       address space, then VERIFIED (Test-BlockSetSafety) to still exclude
       them. If the check fails - a bug here, or a hand-edited rule - the
       script refuses to apply and says why;
    3. every local service (Postgres 5432, Neo4j 7474/7687, the router 8060,
       the knowledge API 8058, Ollama 11434) is reached over 127.0.0.1 or ::1,
       which by (2) is outside every block rule. A pre-flight check
       (Test-ServiceEndpointsLocal) reads the configured service endpoints and
       REFUSES to apply if one of them is not loopback, because that is the one
       configuration in which this script could still cut the workbench;
    4. the script never touches INBOUND rules and never changes a firewall
       profile's default action; it only ever creates outbound rules named
       opal-SBX-*.

  ---------------------------------------------------------------------------
  THE MACHINE'S OWN VIRTUAL-ADAPTER SUBNETS ARE CARVED OUT TOO (IPv4 ONLY)
  ---------------------------------------------------------------------------
  Loopback is not the only way the workbench reaches its own services. On this
  box Postgres and Neo4j are containers: the listening ports are held by the
  container relay (wslrelay.exe) and the container VM is reached over the
  machine's own Hyper-V/WSL virtual adapter - a PRIVATE subnet (172.27.48.0/20
  here) that is inside the default block set. Blocking a relay process to that
  subnet would cut the datastores the agent needs.

  So the block set also subtracts the IPv4 subnets of this machine's own virtual
  adapters (Hyper-V / WSL / Docker, via Get-NetAdapter + Get-NetIPAddress), and
  the carve-out is PRINTED in the plan. It cannot open a hole: a subnet is only
  carved when its base address is private or link-local (Test-IsPrivateOrLocal
  Address), and a /32 is skipped, so the carve can never remove a public address
  from the block set. It is a visible, auditable subtraction - not a silent
  exception.

  IPv4 ONLY - the IPv6 subnets are printed but NOT carved, deliberately. The v6
  block set is three entries (2000::/3, fc00::/7, fe80::/10). Subtracting this
  box's fe80::/64 from fe80::/10 fragments it into ~84 CIDRs - a 28x expansion
  of the remote-address list on every rule, which is not something that can be
  tested on a live box, and which is spent on a path the container relay is not
  observed to use. Instead the v6 adapter subnets are printed in the plan
  ("NOTE virtual-adapter IPv6 subnets are NOT carved"), so the operator can see
  exactly what a v6 carve would cover and ask for it explicitly if a v6 conduit
  is ever introduced and observed.

  Note the carve is belt-and-braces, not an observed necessity: on this box the
  relay forwards over vsock/hvsocket and holds no non-loopback TCP today (its
  only non-Listen socket is the loopback side of the agent's own connect). It is
  carved anyway because the cost of being wrong is a severed datastore on a box
  that is in use, and the cost of carving is one private subnet.

  SAFE BY DEFAULT: with no action switch this is a DRY RUN. It prints the exact
  rules it would create. Rules are created only with -Apply, which also
  requires an elevated shell, and -WhatIf is honoured throughout (so
  "-Apply -WhatIf" still changes nothing). -Remove deletes every opal-SBX-*
  rule, so any mistake is recoverable.

  HONEST LIMITS (this is an egress sandbox, not a security sandbox)
    * No process or kernel isolation (no container, no memory/CPU limits):
      that needs Docker or Windows Sandbox, neither available offline here.
    * -Program is a PATH. A scoped image the agent COPIES or renames
      ("copy python.exe run.exe") is a different program to the firewall and is
      not blocked. Per-image rules are porous by construction: they raise the
      cost of an escape, they do not close it. That is exactly why the code
      guard (layer 1) matters more than this layer, and why the watcher
      (layer 2) exists.
    * The image scope is a SNAPSHOT taken when this script runs. An interpreter
      started later from a venv that did not exist at discovery time, or a
      binary the agent compiles itself, is not in scope. Re-run -Apply after
      the workbench changes shape.
    * DNS is resolved by svchost, which is never in scope, so name lookups
      still work; it is the TCP/UDP to the resolved peer that is blocked.
    * The allow-list is carved out by ADDRESS, not by address and port. An
      entry "10.0.0.5:11434" therefore permits that host on any port, which is
      looser than the code guard's host:port match. The carve-out can never
      reach a public address (an allow entry resolving public is rejected, as
      in the code guard), so the looseness is confined to the local network.
    * The virtual-adapter carve-out (above) is likewise looser than "loopback
      only": while a virtual subnet is carved, a scoped image may reach this
      machine's container VM subnet. That is this box's own VM, not a peer, but
      it is a subnet rather than a single address, and the subnets are read
      from the live adapter list at run time - so the plan output is the
      authority on what was carved. -Status shows the rules that resulted.
    * The carve-out is IPv4 ONLY, so an IPv6 path to the container VM (its
      fe80:: link-local, reached with a zone id) remains blocked. That is a
      deliberate asymmetry, not an oversight: it is the conservative direction
      (it blocks rather than permits), it keeps the v6 remote list at three
      entries instead of ~84, and the relay is not observed to use a v6 TCP
      conduit. The v6 adapter subnets are printed at plan time so the
      asymmetry is visible rather than assumed away.
    * IPv6: the block set covers global unicast (2000::/3), unique-local
      (fc00::/7) and link-local (fe80::/10) - every prefix that can name a real
      peer - rather than the exact complement of ::1, which alone would need
      128 CIDR entries for a single rule. Reserved and unallocated space is
      left alone; it cannot carry traffic to a peer. v4-mapped IPv6 is left to
      the IPv4 rules.
    * A partial apply is possible. Rules are created one at a time under
      -ErrorAction Stop; if creation fails part way (an elevation or WMI
      failure, a malformed remote list), the earlier rules of the plan are
      already live and the script exits non-zero. The ruleset is then
      incomplete rather than absent - some scoped images blocked, others not.
      -Remove deletes every opal-SBX-* rule and is the ONLY recovery; re-run
      -Apply once the cause is fixed. This has never been exercised on this box
      (no rule has ever been created here), so treat it as reasoned, not
      observed.
    * It does not make the box air-gapped. It is one layer, and the weakest
      one. Layers 1 and 2 are the ones that are actually load-bearing.

.PARAMETER AutoDiscover
  Discover the images to sandbox from the workbench process tree (the processes
  listening on -ListenPorts and their descendants). On by default; pass
  -AutoDiscover:$false to scope only what -ImagePath names.

.PARAMETER RuntimeImagesOnly
  Narrow the discovered scope back to python*/node* images only. Off by default
  because that scope is porous (the agent can spawn curl, git, powershell, or a
  binary it compiled itself, none of which match), so the default scope is
  every image in the workbench process tree minus the OS images that never
  dial. Use this switch when the wider scope would firewall something the
  operator needs.

.PARAMETER ImagePath
  Full paths of executables to sandbox (repeatable / comma list). Added to the
  discovered scope. Pinning these is the most precise scope.

.PARAMETER AllowHosts
  Comma/whitespace separated host[:port] egress allow-list (same value as
  EGRESS_ALLOW). Loopback is always allowed and needs no entry.

.PARAMETER AllowFile
  JSON allow-list file {entries:[...]} (the router's ROUTER_EGRESS_FILE).
  Merged with AllowHosts. Read BOM-safely (PS5.1 editors write a UTF-8 BOM).

.PARAMETER ListenPorts
  Ports identifying the workbench listeners whose process tree is searched for
  runtime images. Mirrors scripts/egress-watch.ps1.

.PARAMETER Apply
  Create the ruleset. Requires elevation. Without it the script only prints the
  plan.

.PARAMETER Remove
  Delete every opal-SBX-* rule (the whole sandbox). Requires elevation.
  -Revert is accepted as an alias so the previous switch name keeps working.

.PARAMETER Status
  List the current opal-SBX-* rules and audit each one for the bricking shape
  (an unscoped block, or one covering loopback). Changes nothing.

.PARAMETER SelfTest
  Run the address-set self-tests and exit. These are pure functions - they
  touch no firewall state - so this is the one part of this script that can be
  verified on a live box. Run it after any edit.

.PARAMETER Force
  Apply even though a pre-flight check refused (a configured service endpoint
  is not loopback, or an allow entry resolves to a public address). Each
  refusal names what it saw; read it before overriding.

.EXAMPLE
  # See the plan. Changes nothing (the default).
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sandbox-firewall.ps1 `
      -AllowHosts $env:EGRESS_ALLOW -AllowFile $env:ROUTER_EGRESS_FILE

.EXAMPLE
  # Check the address-set maths on this box (no firewall access at all).
  ... -SelfTest

.EXAMPLE
  # Create the ruleset (elevated), then audit it:
  ... -Apply
  ... -Status

.EXAMPLE
  # Undo everything this script added:
  ... -Remove
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = "Medium")]
param(
    [switch]$AutoDiscover = $true,
    [switch]$RuntimeImagesOnly,
    [string[]]$ImagePath = @(),
    [string]$AllowHosts = "",
    [string]$AllowFile = "",
    [int[]]$ListenPorts = @(3001, 5432, 7474, 7687, 8000, 8058, 8060, 11434, 18000, 18001),
    [switch]$Apply,
    [Alias("Revert")]
    [switch]$Remove,
    [switch]$Status,
    [switch]$SelfTest,
    [switch]$Force
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Continue"

$Script:RulePrefix = "opal-SBX"

# Conditions found by the pure helpers, reported by main. They are recorded
# rather than logged inside the helper because a helper's Write-Log output
# would be captured together with its return value.
$Script:AllowFileError = ""
$Script:BadAllowAddresses = @()
$Script:BadCarveSubnets = @()

# The ports the workbench serves locally. Nothing in this script blocks a port:
# the block is by remote ADDRESS, and every one of these is reached over
# loopback, which is subtracted out of the block set and then verified absent.
$Script:LocalServicePorts = @(5432, 7474, 7687, 8000, 8058, 8060, 11434)

# Address space, per family, as [start, end] ranges of the family's integer
# value. Loopback is subtracted from these before any CIDR is generated.
$Script:BitsV4 = 32
$Script:BitsV6 = 128

# The IPv6 prefixes that can actually name a peer. See HONEST LIMITS.
$Script:V6PeerPrefixes = @("2000::/3", "fc00::/7", "fe80::/10")

# OS images that never carry the agent's egress. They are excluded from the
# discovered scope so the sandbox does not break DNS (svchost), the desktop
# (explorer, the shell hosts) or the security stack. Everything else found in
# the workbench process tree is in scope.
$Script:OsImageDenyList = @(
    "system", "idle", "registry", "memcompression", "smss", "csrss", "wininit",
    "services", "lsass", "winlogon", "svchost", "dwm", "fontdrvhost", "conhost",
    "sihost", "taskhostw", "dllhost", "runtimebroker", "searchindexer",
    "searchprotocolhost", "searchfilterhost", "audiodg", "wmiprvse", "spoolsv",
    "msmpeng", "nissrv", "securityhealthservice", "securityhealthsystray",
    "startmenuexperiencehost", "shellexperiencehost", "textinputhost", "ctfmon",
    "explorer", "widgets", "widgetservice", "applicationframehost",
    "systemsettings", "settingsynchost", "backgroundtaskhost", "wudfhost",
    "trustedinstaller", "tiworker", "sppsvc", "vmcompute", "vmmem", "mssense",
    "mpdefendercoreservice", "openconsole"
)

if (-not $AllowHosts) { $AllowHosts = $env:EGRESS_ALLOW }
if (-not $AllowFile) { $AllowFile = $env:ROUTER_EGRESS_FILE }

function Write-Log([string]$Msg) {
    Write-Output ("{0}  {1}" -f ((Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")), $Msg)
}

function Test-Admin {
    $principal = New-Object Security.Principal.WindowsPrincipal(
        [Security.Principal.WindowsIdentity]::GetCurrent())
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# -- address arithmetic (pure; covered by -SelfTest) --------------------------

function ConvertTo-AddressValue([string]$Address, [int]$Bits) {
    # An IPv4/IPv6 literal as a BigInteger, so ranges can be compared and cut.
    $clean = $Address.Trim().Trim("[", "]")
    $ip = [System.Net.IPAddress]::Parse($clean)
    $bytes = $ip.GetAddressBytes()
    if (($bytes.Length * 8) -ne $Bits) {
        throw "address $Address is not a $Bits-bit address"
    }
    # BigInteger's byte[] constructor is little-endian; the trailing zero byte
    # keeps the value positive for a top bit that would otherwise read signed.
    $little = New-Object byte[] ($bytes.Length + 1)
    for ($i = 0; $i -lt $bytes.Length; $i++) {
        $little[$i] = $bytes[$bytes.Length - 1 - $i]
    }
    $little[$bytes.Length] = 0
    return [System.Numerics.BigInteger]::new($little)
}

function ConvertFrom-AddressValue([System.Numerics.BigInteger]$Value, [int]$Bits) {
    $size = [int]($Bits / 8)
    $raw = $Value.ToByteArray()
    $big = New-Object byte[] $size
    for ($i = 0; $i -lt $size; $i++) {
        if ($i -lt $raw.Length) { $big[$size - 1 - $i] = $raw[$i] } else { $big[$size - 1 - $i] = 0 }
    }
    return ([System.Net.IPAddress]::new([byte[]]$big)).ToString()
}

function Convert-CidrToRange([string]$Cidr, [int]$Bits) {
    $parts = $Cidr.Split("/")
    if ($parts.Count -ne 2) { throw "not a CIDR: $Cidr" }
    $prefix = 0
    if (-not [int]::TryParse($parts[1], [ref]$prefix)) { throw "bad prefix in $Cidr" }
    if ($prefix -lt 0 -or $prefix -gt $Bits) { throw "prefix out of range in $Cidr" }
    $base = ConvertTo-AddressValue $parts[0] $Bits
    $size = [System.Numerics.BigInteger]::Pow(2, ($Bits - $prefix))
    return [pscustomobject]@{ Start = $base; End = ($base + $size - 1) }
}

function Remove-RangeFromRanges($Ranges, [System.Numerics.BigInteger]$CutStart, [System.Numerics.BigInteger]$CutEnd) {
    # Subtract [CutStart, CutEnd] from a list of disjoint [Start, End] ranges.
    # NB: List[psobject], not List[object] -- PowerShell 5.1 throws "Argument
    # types do not match" on @() over a List[object], and every caller wraps
    # the result in @().
    $out = New-Object System.Collections.Generic.List[psobject]
    foreach ($range in @($Ranges)) {
        if ($CutEnd -lt $range.Start -or $CutStart -gt $range.End) {
            [void]$out.Add($range)
            continue
        }
        if ($CutStart -gt $range.Start) {
            [void]$out.Add([pscustomobject]@{ Start = $range.Start; End = ($CutStart - 1) })
        }
        if ($CutEnd -lt $range.End) {
            [void]$out.Add([pscustomobject]@{ Start = ($CutEnd + 1); End = $range.End })
        }
    }
    return @($out)
}

function Convert-RangeToCidrs([System.Numerics.BigInteger]$Start, [System.Numerics.BigInteger]$End, [int]$Bits) {
    # Largest aligned CIDR block that fits at each step. No bitwise operators:
    # alignment is found by division, which keeps this working on the
    # BigInteger type under PowerShell 5.1.
    $out = New-Object System.Collections.Generic.List[string]
    $cursor = $Start
    while ($cursor -le $End) {
        $free = 0
        $probe = $cursor
        while ($free -lt $Bits) {
            if (($probe % 2) -ne 0) { break }
            $probe = $probe / 2
            $free = $free + 1
        }
        while ($true) {
            $size = [System.Numerics.BigInteger]::Pow(2, $free)
            if ((($cursor + $size) - 1) -le $End) { break }
            $free = $free - 1
        }
        $size = [System.Numerics.BigInteger]::Pow(2, $free)
        [void]$out.Add((ConvertFrom-AddressValue $cursor $Bits) + "/" + ($Bits - $free))
        $cursor = $cursor + $size
    }
    return @($out)
}

function Test-CidrContainsAddress([string]$Cidr, [string]$Address) {
    try {
        $bits = $Script:BitsV4
        if ($Address.Contains(":")) { $bits = $Script:BitsV6 }
        $range = Convert-CidrToRange $Cidr $bits
        $value = ConvertTo-AddressValue $Address $bits
    } catch {
        return $false
    }
    return ($value -ge $range.Start -and $value -le $range.End)
}

function Test-IsLoopbackAddress([string]$Address) {
    $clean = $Address.Trim().Trim("[", "]")
    return ($clean -eq "::1") -or ($clean -match "^127\.")
}

function ConvertTo-NetworkCidr([string]$Address, [int]$PrefixLength) {
    # The network (base) address of an interface address, as CIDR. Host bits are
    # cleared by modulo, not by -band: PowerShell 5.1's bitwise operators do not
    # accept BigInteger here, and division is exact. Returns "" when the input
    # is not a usable subnet (a host route or a bad prefix).
    $clean = $Address.Trim().Trim("[", "]")
    if ($clean.Contains("%")) { $clean = $clean.Split("%")[0] }   # v6 zone id
    $bits = $Script:BitsV4
    if ($clean.Contains(":")) { $bits = $Script:BitsV6 }
    if ($PrefixLength -lt 1 -or $PrefixLength -ge $bits) { return "" }
    try {
        $value = ConvertTo-AddressValue $clean $bits
    } catch {
        return ""
    }
    $size = [System.Numerics.BigInteger]::Pow(2, ($bits - $PrefixLength))
    $base = $value - ($value % $size)
    return (ConvertFrom-AddressValue $base $bits) + "/" + $PrefixLength
}

function Get-LocalVirtualSubnets([string]$Family) {
    # Subnets of this machine's OWN Hyper-V / WSL / container virtual adapters,
    # for one address family ("IPv4" or "IPv6"). See the header: the container
    # VM behind them is this box, not a peer, and on this deployment the
    # datastores live there. Read-only; the caller decides which family to
    # carve (today: IPv4 only, so the v6 block set stays small).
    $subnets = New-Object System.Collections.Generic.List[string]
    try {
        $adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue |
            Where-Object { $_.InterfaceDescription -match "Hyper-V|WSL|Docker" })
    } catch {
        return @($subnets)
    }
    foreach ($adapter in $adapters) {
        $addresses = @()
        try {
            $addresses = @(Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -ErrorAction SilentlyContinue)
        } catch { }
        foreach ($address in $addresses) {
            # Wrapped whole: under Set-StrictMode 2.0 a missing property throws,
            # and an adapter that cannot be read must never abort the script.
            try {
                if ([string]$address.AddressFamily -ne $Family) { continue }
                $network = ConvertTo-NetworkCidr ([string]$address.IPAddress) ([int]$address.PrefixLength)
                if (-not $network) { continue }
                # Only ever carve a private/link-local subnet: a carve must never
                # be able to remove a public address from the block set.
                if (-not (Test-IsPrivateOrLocalAddress ($network.Split("/")[0]))) { continue }
                if (-not $subnets.Contains($network)) { [void]$subnets.Add($network) }
            } catch { }
        }
    }
    return @($subnets)
}

function New-BlockCidrs([string[]]$AllowAddresses, [string[]]$CarveSubnets = @()) {
    # The whole point of this function: the block set is the address space with
    # loopback, the allow-list and the local virtual-adapter subnets SUBTRACTED.
    # Nothing it returns can match a loopback peer, and Test-BlockSetSafety
    # re-proves that before we apply.
    $v4Ranges = @([pscustomobject]@{ Start = [System.Numerics.BigInteger]0; End = [System.Numerics.BigInteger]4294967295 })
    $loop = Convert-CidrToRange "127.0.0.0/8" $Script:BitsV4
    $v4Ranges = Remove-RangeFromRanges $v4Ranges $loop.Start $loop.End

    $v6Ranges = New-Object System.Collections.Generic.List[psobject]
    foreach ($prefix in $Script:V6PeerPrefixes) {
        [void]$v6Ranges.Add((Convert-CidrToRange $prefix $Script:BitsV6))
    }
    $v6Loop = Convert-CidrToRange "::1/128" $Script:BitsV6
    $v6Ranges = Remove-RangeFromRanges @($v6Ranges) $v6Loop.Start $v6Loop.End

    foreach ($subnet in @($CarveSubnets)) {
        if (-not $subnet) { continue }
        try {
            if ($subnet.Contains(":")) {
                $subRange = Convert-CidrToRange $subnet $Script:BitsV6
                $v6Ranges = Remove-RangeFromRanges $v6Ranges $subRange.Start $subRange.End
            } else {
                $subRange = Convert-CidrToRange $subnet $Script:BitsV4
                $v4Ranges = Remove-RangeFromRanges $v4Ranges $subRange.Start $subRange.End
            }
        } catch {
            $Script:BadCarveSubnets += $subnet
        }
    }

    foreach ($address in @($AllowAddresses)) {
        if (-not $address) { continue }
        try {
            if ($address.Contains(":")) {
                $value = ConvertTo-AddressValue $address $Script:BitsV6
                $v6Ranges = Remove-RangeFromRanges $v6Ranges $value $value
            } else {
                $value = ConvertTo-AddressValue $address $Script:BitsV4
                $v4Ranges = Remove-RangeFromRanges $v4Ranges $value $value
            }
        } catch {
            $Script:BadAllowAddresses += $address
        }
    }

    $cidrs = New-Object System.Collections.Generic.List[string]
    foreach ($range in @($v4Ranges)) {
        foreach ($cidr in @(Convert-RangeToCidrs $range.Start $range.End $Script:BitsV4)) { [void]$cidrs.Add($cidr) }
    }
    foreach ($range in @($v6Ranges)) {
        foreach ($cidr in @(Convert-RangeToCidrs $range.Start $range.End $Script:BitsV6)) { [void]$cidrs.Add($cidr) }
    }
    return @($cidrs)
}

function Test-BlockSetSafety([string[]]$BlockCidrs) {
    # The gate. Returns @{ Safe = <bool>; Problems = @(...) }.
    $problems = New-Object System.Collections.Generic.List[string]
    if (@($BlockCidrs).Count -eq 0) {
        [void]$problems.Add("block set is empty (nothing would be blocked, so the rule set is meaningless)")
        return [pscustomobject]@{ Safe = $false; Problems = @($problems) }
    }
    foreach ($cidr in @($BlockCidrs)) {
        if ($cidr -eq "Any" -or $cidr -eq "LocalSubnet") {
            [void]$problems.Add("$cidr is a keyword, not a scoped address range")
            continue
        }
        foreach ($probe in @("127.0.0.0", "127.0.0.1", "127.255.255.255", "::1")) {
            if (Test-CidrContainsAddress $cidr $probe) {
                [void]$problems.Add("$cidr covers loopback address $probe - that would cut local IPC")
            }
        }
    }
    return [pscustomobject]@{ Safe = (@($problems).Count -eq 0); Problems = @($problems) }
}

# -- allow-list resolution (mirrors egress-watch.ps1) -------------------------

function Resolve-HostIps([string]$HostName) {
    $list = New-Object System.Collections.Generic.List[string]
    try {
        foreach ($a in [System.Net.Dns]::GetHostAddresses($HostName)) {
            if ($a.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork -or
                $a.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetworkV6) {
                $list.Add($a.ToString().Trim("[", "]").ToLowerInvariant())
            }
        }
    } catch { }
    return $list
}

function Get-AllowEntries {
    # Raw host[:port] strings from -AllowHosts plus the JSON allow-list file.
    $raw = New-Object System.Collections.Generic.List[string]
    foreach ($part in ($AllowHosts -split "[,\s;]+")) {
        $p = $part.Trim()
        if ($p) { [void]$raw.Add($p) }
    }
    if ($AllowFile -and (Test-Path -LiteralPath $AllowFile)) {
        try {
            # ReadAllText auto-detects and strips a UTF-8 BOM (PS5.1 Set-Content
            # -Encoding utf8 writes one); ConvertFrom-Json chokes on it.
            $json = [System.IO.File]::ReadAllText($AllowFile) | ConvertFrom-Json
            foreach ($entry in @($json.entries)) {
                if ($entry -is [string] -and $entry.Trim()) { [void]$raw.Add($entry.Trim()) }
            }
        } catch {
            # Recorded, not logged: this function's output is its return value,
            # and a Write-Log inside it would be captured along with it.
            $Script:AllowFileError = "$AllowFile ($($_.Exception.Message))"
        }
    }
    return @($raw)
}

function Get-AllowTargets {
    # Returns @{ Ip; Port } per resolved target. Loopback entries are dropped:
    # loopback is never in the block set, so they would be noise.
    $targets = New-Object System.Collections.Generic.List[psobject]
    $rejected = New-Object System.Collections.Generic.List[string]
    foreach ($entry in @(Get-AllowEntries)) {
        $hostPart = $entry
        $portPart = $null
        if ($entry -match "^\[(.+)\]:(\d+)$") { $hostPart = $Matches[1]; $portPart = $Matches[2] }
        elseif ($entry -match "^(.+):(\d+)$") { $hostPart = $Matches[1]; $portPart = $Matches[2] }
        elseif ($entry -like "[[]*") { $hostPart = $entry.Trim("[", "]") }
        $portValue = $null
        if ($portPart) { $portValue = [int]$portPart }
        foreach ($ip in @(Resolve-HostIps $hostPart)) {
            if (Test-IsLoopbackAddress $ip) { continue }
            # Same rule as the code guard: a public address is refused even when
            # listed. An allow entry can only ever name a local/LAN peer, so the
            # hole this carves out of the block set can never reach the internet.
            $isPublic = -not (Test-IsPrivateOrLocalAddress $ip)
            if ($isPublic) {
                [void]$rejected.Add("$entry -> $ip (public address; the allow-list may only name local/LAN peers)")
                continue
            }
            [void]$targets.Add([pscustomobject]@{ Ip = $ip; Port = $portValue })
        }
    }
    return [pscustomobject]@{ Targets = @($targets); Rejected = @($rejected) }
}

function Test-IsPrivateOrLocalAddress([string]$Ip) {
    # RFC1918 + loopback + link-local + ULA. Mirrors netscope.DEFAULT_ALLOWED_NETWORKS.
    $clean = $Ip.Trim().Trim("[", "]")
    if ($clean -eq "::1" -or $clean -match "^127\.") { return $true }
    if ($clean -match "^10\.") { return $true }
    if ($clean -match "^192\.168\.") { return $true }
    if ($clean -match "^169\.254\.") { return $true }
    if ($clean -match "^172\.(1[6-9]|2[0-9]|3[01])\.") { return $true }
    if ($clean -match "^(fc|fd)[0-9a-f]{2}:") { return $true }
    if ($clean -match "^fe[89ab][0-9a-f]:") { return $true }
    return $false
}

# -- workbench process tree (mirrors egress-watch.ps1) ------------------------

$Script:ProcCache = $null
$Script:ProcCachedAt = [datetime]::MinValue

function Get-DescendantPids([int]$RootProcessId) {
    if ($Script:ProcCache -eq $null -or (([datetime]::Now - $Script:ProcCachedAt).TotalSeconds -gt 10)) {
        $Script:ProcCache = @{}
        $Script:ProcCachedAt = [datetime]::Now
        try {
            $all = Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId
        } catch { return @() }
        foreach ($p in $all) {
            if ($p.ProcessId) {
                $parent = 0
                if ($p.ParentProcessId) { $parent = $p.ParentProcessId }
                if (-not $Script:ProcCache.ContainsKey([int]$parent)) { $Script:ProcCache[[int]$parent] = @() }
                $Script:ProcCache[[int]$parent] += [int]$p.ProcessId
            }
        }
    }
    $found = New-Object System.Collections.Generic.HashSet[int]
    $queue = New-Object System.Collections.Generic.Queue[int]
    $queue.Enqueue($RootProcessId)
    while ($queue.Count -gt 0) {
        $current = $queue.Dequeue()
        if ($Script:ProcCache.ContainsKey($current)) {
            foreach ($child in $Script:ProcCache[$current]) {
                if ($found.Add([int]$child)) { $queue.Enqueue([int]$child) }
            }
        }
    }
    return @($found)
}

function Get-WorkbenchPids {
    # The processes owning the workbench listeners and their DESCENDANTS. Never
    # their ancestors, so the shell or browser the operator launched the
    # workbench from is not swept into the sandbox.
    $set = New-Object System.Collections.Generic.HashSet[int]
    try {
        $listeners = Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalPort -in $ListenPorts }
        foreach ($listener in @($listeners)) {
            if ($listener.OwningProcess -and $listener.OwningProcess -gt 0) {
                [void]$set.Add([int]$listener.OwningProcess)
                foreach ($child in @(Get-DescendantPids ([int]$listener.OwningProcess))) { [void]$set.Add($child) }
            }
        }
    } catch { }
    if ($set.Count -gt 0) { return @($set) } else { return @() }
}

function Get-ProcessImagePath([int]$ProcessId) {
    # NB: the parameter is not named $Pid - that is the read-only automatic
    # $PID variable, and binding an argument to it throws at runtime.
    try {
        $proc = Get-Process -Id $ProcessId -ErrorAction Stop
        if ($proc -and $proc.Path) { return $proc.Path }
    } catch { }
    return ""
}

function Test-OsImage([string]$Path) {
    if (-not $Path) { return $false }
    $name = [System.IO.Path]::GetFileNameWithoutExtension($Path).ToLowerInvariant()
    return ($Script:OsImageDenyList -contains $name)
}

function Test-RuntimeImage([string]$Path) {
    # The legacy, narrow scope: the code-executor families only. Kept for
    # -RuntimeImagesOnly because it is the least likely to firewall something
    # the operator needs - but it is porous, which is why it is not the default.
    if (-not $Path) { return $false }
    $name = [System.IO.Path]::GetFileName($Path).ToLowerInvariant()
    return ($name -match "^python(\d+)?(w)?\.exe$") -or ($name -match "^(node|nodejs)(\d+)?\.exe$")
}

function Discover-Images {
    $seen = @{}
    foreach ($procId in @(Get-WorkbenchPids)) {
        $path = Get-ProcessImagePath $procId
        if (-not $path) { continue }
        if (Test-OsImage $path) { continue }
        if ($RuntimeImagesOnly -and -not (Test-RuntimeImage $path)) { continue }
        if (-not $seen.ContainsKey($path)) { $seen[$path] = $true }
    }
    return @($seen.Keys)
}

# -- pre-flight: the workbench's own endpoints must be loopback ---------------

function Read-DotEnv([string]$Path) {
    $map = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $map }
    try {
        foreach ($line in [System.IO.File]::ReadAllLines($Path)) {
            $text = $line.Trim()
            if (-not $text -or $text.StartsWith("#")) { continue }
            $split = $text.IndexOf("=")
            if ($split -lt 1) { continue }
            $key = $text.Substring(0, $split).Trim()
            $value = $text.Substring($split + 1).Trim().Trim('"').Trim("'")
            if ($key) { $map[$key] = $value }
        }
    } catch { }
    return $map
}

function Get-ConfiguredValue([string]$Name, $DotEnv) {
    $fromEnv = [System.Environment]::GetEnvironmentVariable($Name)
    if ($fromEnv) { return $fromEnv }
    if ($DotEnv.ContainsKey($Name)) { return $DotEnv[$Name] }
    return ""
}

function Get-HostFromEndpoint([string]$Value) {
    if (-not $Value) { return "" }
    $text = $Value
    $schemeAt = $text.IndexOf("://")
    if ($schemeAt -ge 0) { $text = $text.Substring($schemeAt + 3) }
    $slash = $text.IndexOf("/")
    if ($slash -ge 0) { $text = $text.Substring(0, $slash) }
    $at = $text.LastIndexOf("@")
    if ($at -ge 0) { $text = $text.Substring($at + 1) }
    if ($text.StartsWith("[")) {
        $end = $text.IndexOf("]")
        if ($end -gt 0) { return $text.Substring(1, $end - 1) }
        return $text
    }
    $colon = $text.LastIndexOf(":")
    if ($colon -gt 0) { return $text.Substring(0, $colon) }
    return $text
}

function Test-ServiceEndpointsLocal($DotEnv, [string[]]$AllowAddresses) {
    # The one way this script could still cut the workbench: a service the
    # agent needs is configured on a NON-loopback address that the block set
    # will therefore cover. Refuse rather than apply.
    $problems = New-Object System.Collections.Generic.List[string]
    $vars = @("DATABASE_URL", "NEO4J_URI", "LLM_BASE_URL", "EMBEDDING_BASE_URL", "OPAL_ROUTER_URL")
    $allowed = @{}
    foreach ($address in @($AllowAddresses)) { $allowed[$address.ToLowerInvariant()] = $true }
    foreach ($name in $vars) {
        $value = Get-ConfiguredValue $name $DotEnv
        if (-not $value) { continue }
        $endpointHost = Get-HostFromEndpoint $value
        if (-not $endpointHost) { continue }
        if ($endpointHost -eq "localhost" -or (Test-IsLoopbackAddress $endpointHost)) { continue }
        $resolved = @(Resolve-HostIps $endpointHost)
        $covered = $false
        foreach ($ip in $resolved) {
            if ($allowed.ContainsKey($ip)) { $covered = $true }
        }
        if (-not $covered) {
            [void]$problems.Add(
                "$name points at $endpointHost, which is not loopback and not in the allow-list - the block set would cover it")
        }
    }
    return @($problems)
}

# -- firewall rule helpers ----------------------------------------------------

function Get-SbxRules {
    try {
        return @(Get-NetFirewallRule -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like "$Script:RulePrefix-*" })
    } catch {
        return @()
    }
}

function Get-RuleRemoteAddresses($Rule) {
    try {
        $filter = $Rule | Get-NetFirewallAddressFilter -ErrorAction SilentlyContinue
        if ($null -eq $filter) { return @() }
        return @($filter.RemoteAddress)
    } catch {
        return @()
    }
}

function Get-RuleProgram($Rule) {
    try {
        $filter = $Rule | Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue
        if ($null -eq $filter) { return "" }
        return [string]$filter.Program
    } catch {
        return ""
    }
}

function Test-RuleSafe($Rule) {
    # Audit an existing rule for the bricking shape.
    $problems = New-Object System.Collections.Generic.List[string]
    if ([string]$Rule.Direction -ne "Outbound") {
        [void]$problems.Add("direction is $($Rule.Direction), not Outbound")
    }
    if ([string]$Rule.Action -eq "Block") {
        $remotes = @(Get-RuleRemoteAddresses $Rule)
        if ($remotes.Count -eq 0) {
            [void]$problems.Add("block rule has no remote-address scope (implicitly Any)")
        }
        foreach ($remote in $remotes) {
            if ($remote -eq "Any" -or $remote -eq "LocalSubnet") {
                [void]$problems.Add("block rule remote address is $remote (unscoped)")
                continue
            }
            foreach ($probe in @("127.0.0.1", "::1")) {
                if (Test-CidrContainsAddress $remote $probe) {
                    [void]$problems.Add("block rule covers $probe via $remote")
                }
            }
        }
    }
    return @($problems)
}

function Remove-SbxRules {
    # Returns the count of rules found. It does NOT log: this function's output
    # is its return value, and a Write-Log here would be captured with it.
    $existing = @(Get-SbxRules)
    foreach ($rule in $existing) {
        if ($PSCmdlet.ShouldProcess($rule.Name, "Remove firewall rule")) {
            Remove-NetFirewallRule -Name $rule.Name -ErrorAction Stop
        }
    }
    return $existing.Count
}

function Show-SbxRules {
    $existing = @(Get-SbxRules)
    if ($existing.Count -eq 0) {
        Write-Log "no $Script:RulePrefix-* rules present (the OS layer is NOT deployed)"
        return
    }
    foreach ($rule in $existing) {
        $remotes = @(Get-RuleRemoteAddresses $rule)
        $program = Get-RuleProgram $rule
        Write-Log ("rule {0}  enabled={1}  action={2}  direction={3}" -f `
            $rule.Name, $rule.Enabled, $rule.Action, $rule.Direction)
        Write-Log ("    program: {0}" -f $(if ($program) { $program } else { "(any)" }))
        Write-Log ("    remote : {0}" -f $(if ($remotes.Count -gt 0) { ($remotes -join ", ") } else { "(unset)" }))
        foreach ($problem in @(Test-RuleSafe $rule)) {
            Write-Log ("    UNSAFE: {0}" -f $problem)
        }
    }
}

# -- self-test (pure functions; the only testable part of this script) --------

$Script:TestPass = 0
$Script:TestFail = 0

function Assert-True([bool]$Condition, [string]$Name) {
    if ($Condition) {
        $Script:TestPass = $Script:TestPass + 1
        Write-Log ("  PASS  " + $Name)
    } else {
        $Script:TestFail = $Script:TestFail + 1
        Write-Log ("  FAIL  " + $Name)
    }
}

function Invoke-SelfTest {
    Write-Log "sandbox-firewall self-test (pure address maths; no firewall access)"
    Write-Log "-- conversions"
    Assert-True ((ConvertFrom-AddressValue (ConvertTo-AddressValue "127.0.0.1" 32) 32) -eq "127.0.0.1") "v4 address round-trips"
    Assert-True ((ConvertFrom-AddressValue (ConvertTo-AddressValue "::1" 128) 128) -eq "::1") "v6 address round-trips"
    Assert-True ((ConvertFrom-AddressValue (ConvertTo-AddressValue "2001:db8::1" 128) 128) -eq "2001:db8::1") "v6 global round-trips"

    Write-Log "-- cidr ranges"
    $full = @(Convert-RangeToCidrs ([System.Numerics.BigInteger]0) ([System.Numerics.BigInteger]4294967295) 32)
    Assert-True (($full.Count -eq 1) -and ($full[0] -eq "0.0.0.0/0")) "full v4 space is one 0.0.0.0/0"
    $half = @(Convert-RangeToCidrs (ConvertTo-AddressValue "128.0.0.0" 32) (ConvertTo-AddressValue "255.255.255.255" 32) 32)
    Assert-True (($half.Count -eq 1) -and ($half[0] -eq "128.0.0.0/1")) "aligned half is one /1"
    $pair = @(Convert-RangeToCidrs (ConvertTo-AddressValue "10.0.0.1" 32) (ConvertTo-AddressValue "10.0.0.2" 32) 32)
    Assert-True (($pair.Count -eq 2) -and ($pair[0] -eq "10.0.0.1/32") -and ($pair[1] -eq "10.0.0.2/32")) "unaligned pair splits"
    $aligned = @(Convert-RangeToCidrs (ConvertTo-AddressValue "10.0.0.0" 32) (ConvertTo-AddressValue "10.0.0.1" 32) 32)
    Assert-True (($aligned.Count -eq 1) -and ($aligned[0] -eq "10.0.0.0/31")) "aligned pair collapses to one /31"

    Write-Log "-- cidr containment"
    Assert-True (Test-CidrContainsAddress "127.0.0.0/8" "127.0.0.1") "127.0.0.0/8 contains 127.0.0.1"
    Assert-True (-not (Test-CidrContainsAddress "0.0.0.0/2" "127.0.0.1")) "0.0.0.0/2 does not contain 127.0.0.1"
    Assert-True (Test-CidrContainsAddress "::/0" "::1") "::/0 contains ::1"
    Assert-True (-not (Test-CidrContainsAddress "2000::/3" "::1")) "2000::/3 does not contain ::1"
    Assert-True (-not (Test-CidrContainsAddress "127.0.0.0/8" "::1")) "mismatched families do not match"

    Write-Log "-- the default block set"
    $block = @(New-BlockCidrs @())
    $safety = Test-BlockSetSafety $block
    Assert-True ($safety.Safe) "default block set passes the safety gate"
    $coversLoopback = $false
    foreach ($cidr in $block) {
        foreach ($probe in @("127.0.0.0", "127.0.0.1", "127.255.255.254", "127.255.255.255", "::1")) {
            if (Test-CidrContainsAddress $cidr $probe) { $coversLoopback = $true }
        }
    }
    Assert-True (-not $coversLoopback) "no block cidr covers any loopback address"
    Assert-True (-not (($block -contains "0.0.0.0/0") -or ($block -contains "Any"))) "no unscoped block entry"
    $coversPublic = $false
    foreach ($cidr in $block) { if (Test-CidrContainsAddress $cidr "8.8.8.8") { $coversPublic = $true } }
    Assert-True ($coversPublic) "block set still covers a public address (8.8.8.8)"
    $coversLan = $false
    foreach ($cidr in $block) { if (Test-CidrContainsAddress $cidr "10.0.0.5") { $coversLan = $true } }
    Assert-True ($coversLan) "block set still covers an unlisted LAN address (10.0.0.5)"
    $coversV6 = $false
    foreach ($cidr in $block) { if (Test-CidrContainsAddress $cidr "2606:4700::1111") { $coversV6 = $true } }
    Assert-True ($coversV6) "block set covers a public v6 address"

    Write-Log "-- the allow-list carve-out"
    $carved = @(New-BlockCidrs @("10.0.0.5", "2001:db8::5"))
    $stillAllowed = $false
    foreach ($cidr in $carved) {
        if (Test-CidrContainsAddress $cidr "10.0.0.5") { $stillAllowed = $true }
        if (Test-CidrContainsAddress $cidr "2001:db8::5") { $stillAllowed = $true }
    }
    Assert-True (-not $stillAllowed) "allow-listed v4 and v6 addresses are carved out"
    $carvedSafety = Test-BlockSetSafety $carved
    Assert-True ($carvedSafety.Safe) "carved block set still passes the safety gate"
    $neighbour = $false
    foreach ($cidr in $carved) { if (Test-CidrContainsAddress $cidr "10.0.0.6") { $neighbour = $true } }
    Assert-True ($neighbour) "carving one address leaves its neighbour blocked"

    Write-Log "-- network-cidr derivation"
    Assert-True ((ConvertTo-NetworkCidr "172.27.48.1" 20) -eq "172.27.48.0/20") "v4 subnet base is masked"
    Assert-True ((ConvertTo-NetworkCidr "10.1.2.3" 24) -eq "10.1.2.0/24") "v4 /24 base is masked"
    Assert-True ((ConvertTo-NetworkCidr "192.168.5.130" 25) -eq "192.168.5.128/25") "unaligned v4 base is masked"
    Assert-True ((ConvertTo-NetworkCidr "fe80::efc3:891c:5177:83b5%57" 64) -eq "fe80::/64") "v6 zone id is stripped and masked"
    Assert-True ((ConvertTo-NetworkCidr "fd00::1" 64) -eq "fd00::/64") "v6 ULA base is masked"
    Assert-True ((ConvertTo-NetworkCidr "10.0.0.1" 32) -eq "") "a host route is not a subnet"
    Assert-True ((ConvertTo-NetworkCidr "not-an-address" 24) -eq "") "garbage yields no subnet"

    Write-Log "-- the virtual-adapter carve-out"
    $carvedSub = @(New-BlockCidrs @() @("172.27.48.0/20"))
    $subStillBlocked = $false
    $subNeighbourBlocked = $false
    $subCoversPublic = $false
    $subCoversLoopback = $false
    foreach ($cidr in $carvedSub) {
        if (Test-CidrContainsAddress $cidr "172.27.48.1") { $subStillBlocked = $true }
        if (Test-CidrContainsAddress $cidr "172.31.0.9") { $subNeighbourBlocked = $true }
        if (Test-CidrContainsAddress $cidr "8.8.8.8") { $subCoversPublic = $true }
        if (Test-CidrContainsAddress $cidr "127.0.0.1") { $subCoversLoopback = $true }
    }
    Assert-True (-not $subStillBlocked) "a carved virtual subnet is not blocked"
    Assert-True ($subNeighbourBlocked) "the rest of the private space stays blocked"
    Assert-True ($subCoversPublic) "carving a subnet does not unblock public addresses"
    Assert-True (-not $subCoversLoopback) "carving a subnet does not unblock loopback"
    Assert-True ($carvedSub.Count -le 32) ("carving one /20 stays bounded ({0} entries, was 8)" -f $carvedSub.Count)
    $carveSafety = Test-BlockSetSafety $carvedSub
    Assert-True ($carveSafety.Safe) "a carved block set still passes the safety gate"
    $badCarve = @(New-BlockCidrs @() @("999.1.2.3/24"))
    Assert-True ($Script:BadCarveSubnets.Count -gt 0) "an unparseable carve subnet is recorded, not thrown"
    $Script:BadCarveSubnets = @()

    Write-Log "-- the safety gate catches the bricking shape"
    $brick = Test-BlockSetSafety @("0.0.0.0/0")
    Assert-True (-not $brick.Safe) "0.0.0.0/0 is rejected"
    $brickV6 = Test-BlockSetSafety @("2000::/3", "::/0")
    Assert-True (-not $brickV6.Safe) "::/0 is rejected"
    $keyword = Test-BlockSetSafety @("Any")
    Assert-True (-not $keyword.Safe) "the Any keyword is rejected"
    $empty = Test-BlockSetSafety @()
    Assert-True (-not $empty.Safe) "an empty block set is rejected"

    Write-Log "-- classification of allow entries"
    Assert-True (Test-IsLoopbackAddress "127.0.0.1") "127.0.0.1 is loopback"
    Assert-True (Test-IsLoopbackAddress "::1") "::1 is loopback"
    Assert-True (-not (Test-IsLoopbackAddress "10.0.0.5")) "10.0.0.5 is not loopback"
    Assert-True (Test-IsPrivateOrLocalAddress "10.0.0.5") "10.0.0.5 is local"
    Assert-True (Test-IsPrivateOrLocalAddress "192.168.1.10") "192.168.1.10 is local"
    Assert-True (Test-IsPrivateOrLocalAddress "172.16.0.9") "172.16.0.9 is local"
    Assert-True (Test-IsPrivateOrLocalAddress "fd00::1") "fd00::1 is local"
    Assert-True (-not (Test-IsPrivateOrLocalAddress "8.8.8.8")) "8.8.8.8 is public"
    Assert-True (-not (Test-IsPrivateOrLocalAddress "2606:4700::1111")) "a public v6 address is public"

    Write-Log "-- endpoint parsing"
    Assert-True ((Get-HostFromEndpoint "postgresql://postgres:postgres@localhost:5432/db") -eq "localhost") "parses a postgres URL"
    Assert-True ((Get-HostFromEndpoint "bolt://127.0.0.1:7687") -eq "127.0.0.1") "parses a bolt URI"
    Assert-True ((Get-HostFromEndpoint "http://[::1]:11434/v1") -eq "::1") "parses a bracketed v6 URL"

    Write-Log ("self-test: {0} passed, {1} failed" -f $Script:TestPass, $Script:TestFail)
}

# -- main ---------------------------------------------------------------------

if ($SelfTest) {
    # Called as a statement, not captured: its output is the report, and it
    # leaves its verdict in $Script:TestFail.
    Invoke-SelfTest
    if ($Script:TestFail -gt 0) { exit 5 }
    exit 0
}

if ($Status) {
    Show-SbxRules
    exit 0
}

if ($Remove) {
    if (-not (Test-Admin)) {
        Write-Log "ERROR -Remove requires an elevated shell (firewall rules)."
        exit 3
    }
    Write-Log "removing every $Script:RulePrefix-* rule"
    $removed = Remove-SbxRules
    Write-Log "sandbox reverted ($removed rule(s) removed)."
    exit 0
}
# Allow-list -> resolved targets.
$allow = Get-AllowTargets
if ($Script:AllowFileError) {
    Write-Log "WARN allow-file unreadable, continuing without it: $($Script:AllowFileError)"
}
foreach ($entry in @($allow.Rejected)) {
    Write-Log "REFUSED allow entry: $entry"
}
if (@($allow.Rejected).Count -gt 0 -and -not $Force) {
    Write-Log "ERROR the allow-list names a public address. The code guard refuses those too"
    Write-Log "      (an allow entry may only name a local/LAN peer). Fix the entry, or pass -Force to ignore it."
    exit 4
}
$allowAddresses = @()
foreach ($target in @($allow.Targets)) { $allowAddresses += $target.Ip }

Write-Log ("allow-list targets (loopback implicit, never blocked): {0}" -f @($allow.Targets).Count)
foreach ($target in @($allow.Targets)) {
    $suffix = ""
    if ($target.Port) { $suffix = ":" + $target.Port }
    Write-Log ("  allow: {0}{1}" -f $target.Ip, $suffix)
}

# The block set: address space minus loopback minus the local virtual-adapter
# subnets minus the allow-list.
#
# Only the IPv4 subnets are carved. An IPv6 carve would fragment the v6 block
# set from 3 entries to ~84 on this box (subtracting fe80::/64 from fe80::/10),
# an untestable 28x expansion of every rule for a path the container relay is
# not observed to use -- it forwards over vsock/hvsocket and holds no
# non-loopback TCP. The v6 adapter addresses are PRINTED instead, so an operator
# who needs that carve can see exactly what it would be. See HONEST LIMITS.
$carveSubnets = @(Get-LocalVirtualSubnets "IPv4")
$virtualV6 = @(Get-LocalVirtualSubnets "IPv6")
$blockCidrs = @(New-BlockCidrs $allowAddresses $carveSubnets)
foreach ($bad in @($Script:BadAllowAddresses)) {
    Write-Log "WARN ignoring unparseable allow address: $bad"
}
foreach ($bad in @($Script:BadCarveSubnets)) {
    Write-Log "WARN ignoring unparseable virtual-adapter subnet: $bad"
}
if ($carveSubnets.Count -gt 0) {
    Write-Log ("carved out (this machine's own virtual adapters, never blocked): {0}" -f ($carveSubnets -join ", "))
}
if ($virtualV6.Count -gt 0) {
    Write-Log ("NOTE virtual-adapter IPv6 subnets are NOT carved (v6 block set stays 3 entries): {0}" -f ($virtualV6 -join ", "))
}
$safety = Test-BlockSetSafety $blockCidrs
if (-not $safety.Safe) {
    Write-Log "ERROR the computed block set failed the loopback safety gate. NOTHING was changed:"
    foreach ($problem in @($safety.Problems)) { Write-Log "      $problem" }
    exit 4
}

Write-Log ("block set: {0} CIDR entries, verified to exclude 127.0.0.0/8 and ::1" -f $blockCidrs.Count)

# Pre-flight: anything the workbench needs off-box must be allow-listed, or the
# block set will cut it.
$dotEnv = Read-DotEnv (Join-Path (Split-Path -Parent $PSScriptRoot) ".env")
$endpointProblems = @(Test-ServiceEndpointsLocal $dotEnv $allowAddresses)
foreach ($problem in $endpointProblems) {
    Write-Log "PRE-FLIGHT: $problem"
}
if (@($endpointProblems).Count -gt 0 -and -not $Force) {
    Write-Log "ERROR a configured service endpoint is not loopback and not allow-listed. Applying now would"
    Write-Log "      cut the agent off that service. Add it to -AllowHosts / the allow-list file, move the"
    Write-Log "      endpoint back to loopback, or pass -Force to accept that."
    exit 4
}

# Scope: explicit images plus, by default, every non-OS image in the
# workbench process tree.
$scope = New-Object System.Collections.Generic.List[string]
$seen = @{}
foreach ($image in @($ImagePath)) {
    $trimmed = $image.Trim().Trim('"')
    if ($trimmed -and -not $seen.ContainsKey($trimmed)) { $seen[$trimmed] = $true; [void]$scope.Add($trimmed) }
}
if ($AutoDiscover) {
    foreach ($image in @(Discover-Images)) {
        if (-not $seen.ContainsKey($image)) { $seen[$image] = $true; [void]$scope.Add($image) }
    }
}

$valid = New-Object System.Collections.Generic.List[string]
foreach ($image in @($scope)) {
    if (Test-Path -LiteralPath $image) { [void]$valid.Add($image) }
    else { Write-Log "WARN image not found on disk (skipped): $image" }
}
$scope = $valid

$scopeMode = "every non-OS image in the workbench process tree"
if ($RuntimeImagesOnly) { $scopeMode = "python*/node* images only (-RuntimeImagesOnly)" }
Write-Log ("scope ({0}): {1} image(s)" -f $scopeMode, $scope.Count)
foreach ($image in @($scope)) { Write-Log "  scope image: $image" }
if ($scope.Count -eq 0) {
    Write-Log "no images in scope. Start the workbench (agent-server/router), or pass -ImagePath <full exe path>."
    Write-Log "run with -Status to see current rules; nothing changed."
    exit 2
}

# -- plan ---------------------------------------------------------------------

$plan = New-Object System.Collections.Generic.List[psobject]
$index = 0
foreach ($image in @($scope)) {
    $index = $index + 1
    $name = "{0}-{1:D2}-BLOCK" -f $Script:RulePrefix, $index
    [void]$plan.Add([pscustomobject]@{ Name = $name; Program = $image; Remotes = $blockCidrs })
}

Write-Log "--------------------------------------------- PLAN"
Write-Log ("{0} outbound Block rule(s). NO allow rules: an allow rule can never override" -f $plan.Count)
Write-Log "a block rule (block outranks allow), so the allow-list is carved out of the block set itself."
foreach ($rule in $plan) {
    Write-Log ("  {0}  action=Block  direction=Outbound  profile=Any" -f $rule.Name)
    Write-Log ("      program : {0}" -f $rule.Program)
    Write-Log ("      remotes : {0}" -f ($rule.Remotes -join ", "))
}
Write-Log "  local services: loopback to 5432 / 7474 / 7687 / 8000 / 8058 / 8060 / 11434 is NOT in any block set (verified)."
if ($carveSubnets.Count -gt 0) {
    Write-Log ("  container/virtual subnets also outside the block set: {0}" -f ($carveSubnets -join ", "))
}
Write-Log "  inbound rules are never touched; no profile default action is changed."

if (-not $Apply) {
    Write-Log "DRY RUN - nothing was changed. Pass -Apply (elevated) to create these rules, or -Remove to delete them."
    exit 0
}

if (-not (Test-Admin)) {
    Write-Log "ERROR -Apply requires an elevated shell (firewall rules)."
    exit 3
}

# Apply: replace any prior opal-SBX-* ruleset with the verified plan.
$removed = Remove-SbxRules
if ($removed -gt 0) { Write-Log "removed $removed prior $Script:RulePrefix-* rule(s)" }

$created = 0
foreach ($rule in $plan) {
    if (-not $PSCmdlet.ShouldProcess($rule.Name, "Create outbound block rule")) { continue }
    $display = "opal sandbox: deny outbound for " + (Split-Path $rule.Program -Leaf)
    $description = "opal egress sandbox (layer 3). Block outbound to every address except loopback and the operator allow-list. Loopback is never in this set."
    Write-Log ("creating {0} for {1}" -f $rule.Name, (Split-Path $rule.Program -Leaf))
    New-NetFirewallRule -Name $rule.Name `
        -DisplayName $display `
        -Description $description `
        -Direction Outbound `
        -Action Block `
        -Program $rule.Program `
        -Profile Any `
        -Enabled True `
        -RemoteAddress $rule.Remotes `
        -ErrorAction Stop | Out-Null
    $created = $created + 1
}

Write-Log "sandbox applied: $created $Script:RulePrefix-* rule(s) for $($scope.Count) image(s)."
Write-Log "Verify with: powershell -File scripts\sandbox-firewall.ps1 -Status"
Write-Log "Undo with:   powershell -File scripts\sandbox-firewall.ps1 -Remove"
exit 0
