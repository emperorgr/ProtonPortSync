#Requires -Version 5.1
<#
.SYNOPSIS
    ProtonVPN -> qBittorrent port synchronizer.

.DESCRIPTION
    ProtonVPN reserves exactly ONE externally reachable port per VPN session.
    That port is not freely choosable: asking NAT-PMP for any other port returns
    a mapping that ProtonVPN does not actually forward. So the port must be
    DISCOVERED, then pushed into qBittorrent's listen_port via the WebAPI.

    Discovery order:
      1. ProtonVPN client log  ("Port pair <external>-><internal>")
      2. NAT-PMP confirmation against the VPN gateway (10.2.0.1:5351)
         The NAT-PMP map request also refreshes the lease for both TCP and UDP.

.PARAMETER Once
    Run a single detection/sync cycle and exit (useful for testing).

.PARAMETER Status
    Print current status (detected port, qBittorrent port, VPN state) and exit.

.PARAMETER SupportBundle
    Create a zip with the log, settings (password removed), status and the health checks,
    with public IP addresses removed, to attach to a bug report. Saved on your Desktop.

.PARAMETER IntervalSeconds
    Poll interval for the background loop, in seconds. 0 or omitted means: use the
    IntervalSeconds value in config.json; if that is also 0 or missing, 20 is used.
    The final value is never below 5 seconds (a lower value is raised to 5).

.PARAMETER CheckUpdate
    Check GitHub for a newer release and report it, without installing.

.PARAMETER Update
    Check GitHub and install a newer release now. A running background service is
    restarted on the new version. (The background service also does this by itself
    every few hours unless "AutoUpdate" is false in config.json.)

.EXAMPLE
    .\ProtonPortSync.ps1 -Once
.EXAMPLE
    .\ProtonPortSync.ps1 -Status
#>
[CmdletBinding()]
param(
    [string]$ConfigPath = (Join-Path $env:LOCALAPPDATA 'ProtonPortSync\config.json'),
    [int]$IntervalSeconds = 0,
    [switch]$Once,
    [switch]$Status,
    [switch]$CheckUpdate,
    [switch]$Update,
    [switch]$SupportBundle
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security

$script:Version = '1.3.2'

# Self-updater (optional: the engine works without this file).
$script:InstallDir = $PSScriptRoot
$script:UpdaterLoaded = $false
$updaterPath = Join-Path $PSScriptRoot 'ProtonPortSync.Updater.ps1'
if (Test-Path -LiteralPath $updaterPath) {
    try { . $updaterPath; $script:UpdaterLoaded = $true } catch { }
}

# Status file, port-change hook, port check, health checks, support bundle (optional file).
$script:ToolsLoaded = $false
$toolsPath = Join-Path $PSScriptRoot 'ProtonPortSync.Tools.ps1'
if (Test-Path -LiteralPath $toolsPath) {
    try { . $toolsPath; $script:ToolsLoaded = $true } catch { }
}
$script:Cycle = $null
$script:LastPortChangeUtc = $null
$script:PortReachable = $null
$script:PortCheckedUtc = $null

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

function Get-DefaultConfig {
    [pscustomobject]@{
        WebUiUrl          = 'http://127.0.0.1:8080'
        Username          = 'admin'
        PasswordProtected = ''            # base64 DPAPI blob, never plaintext
        LogDirectory      = ''            # empty = auto-detect
        NatPmpGateway     = '10.2.0.1'
        NatPmpPort        = 5351
        IntervalSeconds   = 20
        LastAppliedPort   = 0
        AutoUpdate        = $true         # install new GitHub releases automatically
        UpdateCheckHours  = 6
        StatusFile        = $true         # write status.json next to config.json
        OnPortChange      = ''            # full path of a .ps1/.cmd/.bat/.exe to run after a port change
        PortCheck         = $false        # opt-in: ask an internet service if the port is really open
        PortCheckUrl      = 'https://portcheck.transmissionbt.com/{port}'
        PortCheckMinutes  = 30
    }
}

function Get-Config {
    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        throw "Config not found: $ConfigPath. Run ProtonPortSync.Setup.ps1 first."
    }
    $raw = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8
    $cfg = $raw | ConvertFrom-Json
    $def = Get-DefaultConfig
    foreach ($p in $def.PSObject.Properties) {
        if ($null -eq $cfg.PSObject.Properties[$p.Name]) {
            $cfg | Add-Member -NotePropertyName $p.Name -NotePropertyValue $p.Value
        }
    }
    return $cfg
}

function Save-Config {
    param($Config)
    $dir = Split-Path -Parent $ConfigPath
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $Config | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $ConfigPath -Encoding UTF8
}

function Protect-String {
    param([string]$Plain)
    $bytes = [Text.Encoding]::UTF8.GetBytes($Plain)
    $blob  = [Security.Cryptography.ProtectedData]::Protect($bytes, $null, 'CurrentUser')
    return [Convert]::ToBase64String($blob)
}

function Unprotect-String {
    param([string]$Blob)
    if ([string]::IsNullOrWhiteSpace($Blob)) { return '' }
    $bytes = [Convert]::FromBase64String($Blob)
    $plain = [Security.Cryptography.ProtectedData]::Unprotect($bytes, $null, 'CurrentUser')
    return [Text.Encoding]::UTF8.GetString($plain)
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

$script:LogFile = Join-Path (Split-Path -Parent $ConfigPath) 'ProtonPortSync.log'
$script:Quiet   = $false   # background loop sets this so it never spams a console
$script:QbtSession = $null # cached WebAPI session, re-created only when it expires

function Write-Log {
    param(
        [string]$Message,
        [ValidateSet('INFO','WARN','ERROR','OK')][string]$Level = 'INFO',
        [switch]$Force
    )
    $line = '{0} [{1}] {2}' -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $Level, $Message
    # Suppress identical consecutive messages so a steady state does not flood the log.
    $key = "$Level|$Message"
    if (-not $Force -and ($key -eq $script:LastLogKey)) { return }
    $script:LastLogKey = $key
    if (-not $script:Quiet) { Write-Host $line }
    try {
        $dir = Split-Path -Parent $script:LogFile
        if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
        if ((Test-Path -LiteralPath $script:LogFile) -and
            (Get-Item -LiteralPath $script:LogFile).Length -gt 1MB) {
            Move-Item -LiteralPath $script:LogFile -Destination "$script:LogFile.old" -Force
        }
        Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8
    } catch { }
}

# ---------------------------------------------------------------------------
# ProtonVPN log parsing
# ---------------------------------------------------------------------------

function Get-ProtonLogDirectory {
    param($Config)
    if ($Config.LogDirectory -and (Test-Path -LiteralPath $Config.LogDirectory)) {
        return $Config.LogDirectory
    }
    # Reuse the last directory we found while it still exists.
    if ($script:LogDirCache -and (Test-Path -LiteralPath $script:LogDirCache)) {
        return $script:LogDirCache
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Proton\Proton VPN\Logs'),
        (Join-Path $env:APPDATA      'Proton\Proton VPN\Logs'),
        (Join-Path $env:LOCALAPPDATA 'ProtonVPN\Logs')
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) { $script:LogDirCache = $c; return $c }
    }
    # Last resort: search under the user profile for a folder named "Proton VPN\Logs".
    # This walk is slow, so do it at most once every 5 minutes.
    if ($script:LogDirNextSearch -and (Get-Date) -lt $script:LogDirNextSearch) { return $null }
    $script:LogDirNextSearch = (Get-Date).AddMinutes(5)
    $hit = Get-ChildItem -Path $env:LOCALAPPDATA -Directory -Recurse -Depth 4 -ErrorAction SilentlyContinue |
           Where-Object { $_.FullName -like '*Proton VPN\Logs' } |
           Select-Object -First 1
    if ($hit) { $script:LogDirCache = $hit.FullName; return $hit.FullName }
    return $null
}

function ConvertFrom-ProtonTimestamp {
    param([string]$Value)
    # e.g. 2026-11-20T16:27:37.103Z  -> UTC DateTime
    $clean = $Value.Trim()
    return [datetime]::Parse($clean, [Globalization.CultureInfo]::InvariantCulture,
                             [Globalization.DateTimeStyles]'AdjustToUniversal,AssumeUniversal')
}

function Get-ProtonReservedPort {
    <#
        Returns the most recent port pair ProtonVPN announced, or $null.
        Object: Port (external), InternalPort, TimestampUtc, SourceFile
    #>
    param($Config)

    $dir = Get-ProtonLogDirectory -Config $Config
    if (-not $dir) {
        Write-Log 'ProtonVPN log directory not found.' 'WARN'
        return $null
    }

    $files = Get-ChildItem -LiteralPath $dir -Filter 'client-logs*.txt' -File -ErrorAction SilentlyContinue
    if (-not $files) {
        Write-Log "No client-logs*.txt in '$dir'." 'WARN'
        return $null
    }

    $best = $null
    foreach ($f in $files) {
        # Tail is enough: the newest announcement is always near the end.
        $lines = Get-Content -LiteralPath $f.FullName -Tail 800 -ErrorAction SilentlyContinue
        if (-not $lines) { continue }

        foreach ($line in $lines) {
            $m = [regex]::Match($line, '^(\d{4}-\d{2}-\d{2}T[0-9:.]+Z).*Port pair (\d+)->(\d+)')
            if (-not $m.Success) { continue }

            try { $ts = ConvertFrom-ProtonTimestamp $m.Groups[1].Value } catch { continue }
            # TryParse, not a cast: a huge number must skip this line, not throw.
            $ext = 0; $int = 0
            if (-not [int]::TryParse($m.Groups[2].Value, [ref]$ext)) { continue }
            if (-not [int]::TryParse($m.Groups[3].Value, [ref]$int)) { continue }
            if ($ext -lt 1 -or $ext -gt 65535) { continue }

            if (-not $best -or $ts -gt $best.TimestampUtc) {
                $best = [pscustomobject]@{
                    Port         = $ext
                    InternalPort = $int
                    TimestampUtc = $ts
                    SourceFile   = $f.FullName
                }
            }
        }
    }

    return $best
}

# ---------------------------------------------------------------------------
# NAT-PMP (RFC 6886) - ProtonVPN gateway
# ---------------------------------------------------------------------------

function Send-NatPmpRequest {
    <#
        Opcode 0 = external address, 1 = map UDP, 2 = map TCP (RFC 6886).
        Returns $null on timeout / error / non-zero result code.
    #>
    param(
        [ValidateSet(0,1,2)][int]$Opcode,
        [int]$InternalPort = 0,
        [int]$SuggestedPort = 0,
        [int]$Lifetime = 60,
        [int]$TimeoutMs = 2500,
        [string]$Gateway,
        [int]$GatewayPort
    )

    $req = New-Object byte[] 12
    $req[0] = 0
    $req[1] = [byte]$Opcode
    $req[2] = 0; $req[3] = 0
    $req[4] = [byte](($InternalPort  -shr 8) -band 0xFF)
    $req[5] = [byte]($InternalPort   -band 0xFF)
    $req[6] = [byte](($SuggestedPort -shr 8) -band 0xFF)
    $req[7] = [byte]($SuggestedPort  -band 0xFF)
    $req[8]  = [byte](($Lifetime -shr 24) -band 0xFF)
    $req[9]  = [byte](($Lifetime -shr 16) -band 0xFF)
    $req[10] = [byte](($Lifetime -shr 8)  -band 0xFF)
    $req[11] = [byte]($Lifetime -band 0xFF)

    $udp = $null
    try {
        $udp = New-Object System.Net.Sockets.UdpClient
        $udp.Client.ReceiveTimeout = $TimeoutMs
        $udp.Connect($Gateway, $GatewayPort)
        [void]$udp.Send($req, $req.Length)

        $ep = New-Object System.Net.IPEndPoint([System.Net.IPAddress]::Any, 0)
        $resp = $udp.Receive([ref]$ep)
    }
    catch {
        return $null          # gateway unreachable => VPN down or NAT-PMP blocked
    }
    finally {
        if ($udp) { $udp.Dispose() }
    }

    if (-not $resp -or $resp.Length -lt 12) { return $null }

    $result = ([int]$resp[2] -shl 8) -bor [int]$resp[3]
    if ($result -ne 0) { return $null }

    $out = [pscustomobject]@{
        ResultCode = $result
        ExternalIp = $null
        InternalPort = 0
        ExternalPort = 0
    }

    if ($Opcode -eq 0) {
        $out.ExternalIp = '{0}.{1}.{2}.{3}' -f $resp[8], $resp[9], $resp[10], $resp[11]
    }
    elseif ($resp.Length -ge 16) {
        $out.InternalPort = ([int]$resp[8]  -shl 8) -bor [int]$resp[9]
        $out.ExternalPort = ([int]$resp[10] -shl 8) -bor [int]$resp[11]
    }
    return $out
}

function Test-PortForwarded {
    <#
        Confirms (and refreshes) the mapping for $Port on both TCP and UDP.
        Returns $true only when the gateway echoes back the SAME external port,
        which is the signature of ProtonVPN's real forwarded port.
    #>
    param($Config, [int]$Port)

    $udp = Send-NatPmpRequest -Opcode 1 -InternalPort $Port -SuggestedPort $Port -Lifetime 60 `
                              -Gateway $Config.NatPmpGateway -GatewayPort ([int]$Config.NatPmpPort)
    $tcp = Send-NatPmpRequest -Opcode 2 -InternalPort $Port -SuggestedPort $Port -Lifetime 60 `
                              -Gateway $Config.NatPmpGateway -GatewayPort ([int]$Config.NatPmpPort)

    $tcpOk = ($tcp -and $tcp.ExternalPort -eq $Port)
    $udpOk = ($udp -and $udp.ExternalPort -eq $Port)
    return [pscustomobject]@{ Tcp = $tcpOk; Udp = $udpOk; Ok = ($tcpOk -and $udpOk) }
}

function Get-VpnPublicIp {
    param($Config)
    $r = Send-NatPmpRequest -Opcode 0 -Gateway $Config.NatPmpGateway -GatewayPort ([int]$Config.NatPmpPort)
    if ($r) { return $r.ExternalIp }
    return $null
}

# ---------------------------------------------------------------------------
# qBittorrent WebAPI
# ---------------------------------------------------------------------------

function New-QbtSession {
    <#
        Authentication notes (verified against qBittorrent 5.2.3 source):

        * CSRF: WebApplication::isCrossOriginRequest() returns false when BOTH the
          Origin and Referer headers are absent ("lets be permissive here"), which is
          the supported path for Web API clients. Sending a header risks a mismatch.
        * Login success: qBittorrent 5.2.0 and later reply 204 with an empty body; older
          versions reply 200 with "Ok.". This code does not depend on the status code:
          a body that is not "Fails." is accepted, then /app/version confirms the session.
        * Login failure before qBittorrent 5.2: HTTP 200 with the body "Fails.".
        * Wrong password: HTTP 401. Too many failures: HTTP 403 "banned".
    #>
    param($Config)
    $base = $Config.WebUiUrl.TrimEnd('/')
    if (-not $script:HttpWarned -and $base -match '^http://' -and
        $base -notmatch '^http://(127\.0\.0\.1|localhost|\[::1\])([:/]|$)') {
        $script:HttpWarned = $true
        Write-Log 'WebUI URL is plain HTTP on a non-local address: the password is sent unencrypted. Prefer https:// or a local qBittorrent.' 'WARN'
    }
    $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
    $password = Unprotect-String $Config.PasswordProtected

    try {
        $resp = Invoke-WebRequest -Uri "$base/api/v2/auth/login" -Method Post `
                    -Body @{ username = $Config.Username; password = $password } `
                    -WebSession $session -UseBasicParsing -TimeoutSec 8
    }
    catch [System.Net.WebException] {
        $code = 0
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }

        if ($code -eq 401) {
            throw 'qBittorrent rejected the username/password (401 Unauthorized).'
        }
        if ($code -eq 403) {
            $text = ''
            try {
                $sr = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
                $text = $sr.ReadToEnd()
            } catch { }
            if ($text -match 'banned') {
                throw 'qBittorrent has banned this IP after repeated failed logins. Restart qBittorrent (clears the in-memory ban) or wait for the ban to expire.'
            }
            throw "qBittorrent denied the request (HTTP Forbidden, not a ban). $text"
        }
        throw "qBittorrent WebAPI unreachable: $($_.Exception.Message)"
    }

    if ($resp.Content -match '^\s*Fails') {
        throw 'qBittorrent rejected the username/password (login returned Fails).'
    }
    if ($resp.Content -and ($resp.Content -notmatch '^Ok\.')) {
        throw "Unexpected login response from qBittorrent: '$($resp.Content)'"
    }

    # Definitive check: an authenticated endpoint must answer with this session.
    $verify = Invoke-WebRequest -Uri "$base/api/v2/app/version" -WebSession $session `
                                -UseBasicParsing -TimeoutSec 8
    if ($verify.StatusCode -ne 200) {
        throw 'Login did not establish an authenticated session.'
    }

    return [pscustomobject]@{ Base = $base; Session = $session }
}

function Get-QbtConnection {
    <#
        Returns a cached authenticated session. qBittorrent keeps sessions alive for
        about an hour, so reusing one avoids a login every poll (and keeps the
        qBittorrent log clean). Callers re-authenticate on 401/403.
    #>
    param($Config, [switch]$ForceRefresh)
    if ($ForceRefresh -or -not $script:QbtSession) {
        $script:QbtSession = New-QbtSession -Config $Config
    }
    return $script:QbtSession
}

function Get-QbtListenPort {
    param($Qbt)
    $r = Invoke-WebRequest -Uri "$($Qbt.Base)/api/v2/app/preferences" -WebSession $Qbt.Session `
                           -UseBasicParsing -TimeoutSec 8
    $prefs = $r.Content | ConvertFrom-Json
    return [pscustomobject]@{
        ListenPort = [int]$prefs.listen_port
        RandomPort = [bool]$prefs.random_port
        Upnp       = [bool]$prefs.upnp
        NatPmp     = ([bool]$prefs.PSObject.Properties['natpmp'] -and [bool]$prefs.natpmp)
        Interface  = $(if ($null -ne $prefs.PSObject.Properties['current_network_interface']) { [string]$prefs.current_network_interface } else { '' })
    }
}

function Set-QbtListenPort {
    param($Qbt, [int]$Port)
    $json = ConvertTo-Json @{ listen_port = $Port } -Compress
    $body = @{ json = $json }
    Invoke-WebRequest -Uri "$($Qbt.Base)/api/v2/app/setPreferences" -Method Post -Body $body `
                      -WebSession $Qbt.Session -UseBasicParsing -TimeoutSec 8 | Out-Null
}

# ---------------------------------------------------------------------------
# Sync cycle
# ---------------------------------------------------------------------------

function Invoke-SyncCycle {
    param($Config)

    $script:Cycle = [pscustomobject]@{
        State = 'starting'; InSync = $false; VpnConnected = $false
        VpnPort = $null; QbtPort = $null; Error = $null
    }
    $found = Get-ProtonReservedPort -Config $Config
    if (-not $found) {
        $script:Cycle.State = 'vpn_down'
        Write-Log 'No ProtonVPN port announcement found - is the VPN connected?' 'WARN'
        return $false
    }
    $script:Cycle.VpnConnected = $true
    $script:Cycle.VpnPort = $found.Port

    $age = [int](([datetime]::UtcNow) - $found.TimestampUtc).TotalSeconds
    $fresh = ($age -ge -120 -and $age -le 300)   # Proton re-announces every ~60s

    $verify = Test-PortForwarded -Config $Config -Port $found.Port
    $vpnIp  = Get-VpnPublicIp -Config $Config

    # These two warnings repeat every cycle while the result is unchanged. They are logged only
    # when their result (port, TCP, UDP) differs from the last one logged, so the log is not
    # flooded by warnings that alternate with the OK lines.
    if (-not $verify.Ok) {
        $sig = '{0}|{1}|{2}' -f $found.Port, $verify.Tcp, $verify.Udp
        if (-not $fresh) {
            $script:Cycle.State = 'port_unverified'
            if ($script:LastStaleSig -ne $sig) {
                $script:LastStaleSig = $sig
                Write-Log ("Port {0} could not be verified (TCP={1} UDP={2}) and the log entry is stale. Skipping." -f
                           $found.Port, $verify.Tcp, $verify.Udp) 'WARN'
            }
            return $false
        }
        if ($script:LastVerifySig -ne $sig) {
            $script:LastVerifySig = $sig
            Write-Log ("Port {0} not confirmed by NAT-PMP (TCP={1} UDP={2}); log entry is fresh. Proceeding." -f
                       $found.Port, $verify.Tcp, $verify.Udp) 'WARN'
        }
    }
    else {
        $script:LastVerifySig = ''
        $script:LastStaleSig = ''
    }

    if ($script:LastDetectedPort -ne $found.Port) {
        $script:LastDetectedPort = $found.Port
        Write-Log ("Detected ProtonVPN port {0} (internal {1}, VPN IP {2})" -f
                   $found.Port, $found.InternalPort, $(if ($vpnIp) { $vpnIp } else { 'unknown' }))
    }

    # --- qBittorrent -------------------------------------------------------
    # After a 401 do NOT keep retrying: five bad logins get this IP banned.
    # Resume only once config.json has been changed (e.g. Setup re-run).
    if ($script:AuthFailedStamp) {
        $stamp = (Get-Item -LiteralPath $ConfigPath -ErrorAction SilentlyContinue).LastWriteTimeUtc
        if ($stamp -eq $script:AuthFailedStamp) {
            $script:Cycle.State = 'auth_failed'
            $script:Cycle.Error = 'qBittorrent rejected the username or password.'
            return $false
        }
        $script:AuthFailedStamp = $null
        Write-Log 'Configuration changed; retrying qBittorrent login.'
    }
    $qbt = $null
    try {
        $qbt = Get-QbtConnection -Config $Config
        try {
            $current = Get-QbtListenPort -Qbt $qbt
        }
        catch {
            # Session expired, or qBittorrent was restarted: re-authenticate once.
            $script:QbtSession = $null
            $qbt = Get-QbtConnection -Config $Config
            $current = Get-QbtListenPort -Qbt $qbt
        }

        if ($current.RandomPort) {
            Write-Log 'qBittorrent has "random_port" enabled - it may override this sync. Consider disabling it.' 'WARN'
        }

        $script:Cycle.QbtPort = $current.ListenPort
        if ($current.ListenPort -eq $found.Port) {
            Write-Log ("qBittorrent already listens on {0}; nothing to do." -f $found.Port) 'OK'
        }
        else {
            Set-QbtListenPort -Qbt $qbt -Port $found.Port
            Start-Sleep -Milliseconds 400
            $after = Get-QbtListenPort -Qbt $qbt
            if ($after.ListenPort -eq $found.Port) {
                Write-Log ("Updated qBittorrent listen_port {0} -> {1}" -f $current.ListenPort, $found.Port) 'OK'
                $script:Cycle.QbtPort = $after.ListenPort
                $script:LastPortChangeUtc = [datetime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
                if ($script:ToolsLoaded) {
                    try { Invoke-PortChangeHook -Config $Config -OldPort $current.ListenPort -NewPort $found.Port } catch { }
                }
            }
            else {
                $script:Cycle.State = 'error'
                $script:Cycle.QbtPort = $after.ListenPort
                $script:Cycle.Error = "qBittorrent did not accept the new port (still $($after.ListenPort))."
                Write-Log ("qBittorrent did not accept the new port (still {0})." -f $after.ListenPort) 'ERROR'
                return $false
            }
        }

        if ($Config.LastAppliedPort -ne $found.Port) {
            $Config.LastAppliedPort = $found.Port
            # Save only this field, on a fresh copy of config.json, so a Setup change made
            # while the loop was running is not overwritten with this stale copy.
            try {
                $freshConfig = Get-Config
                $freshConfig.LastAppliedPort = $found.Port
                Save-Config -Config $freshConfig
            } catch {
                Write-Log "Could not save LastAppliedPort: $($_.Exception.Message)" 'WARN'
            }
        }
        $script:Cycle.State = 'in_sync'
        $script:Cycle.InSync = $true
        return $true
    }
    catch {
        $msg = $_.Exception.Message
        $script:Cycle.Error = $msg
        $script:Cycle.State = 'error'
        if ($msg -match 'banned') {
            $script:Cycle.State = 'qbt_banned'
            # Do not hammer the endpoint: stay away for 5 minutes.
            $script:BanBackoffUntil = (Get-Date).AddMinutes(5)
            Write-Log $msg 'ERROR'
        }
        elseif ($msg -match 'rejected the username') {
            $script:Cycle.State = 'auth_failed'
            $script:AuthFailedStamp = (Get-Item -LiteralPath $ConfigPath -ErrorAction SilentlyContinue).LastWriteTimeUtc
            Write-Log ($msg + ' Not retrying until the configuration changes - re-run ProtonPortSync.Setup.ps1.') 'ERROR'
        }
        elseif ($msg -match 'Unexpected login') {
            Write-Log $msg 'ERROR'
        }
        elseif ($msg -match 'unreachable|Unable to connect|timed out') {
            $script:Cycle.State = 'qbt_unreachable'
            Write-Log $msg 'WARN'
        }
        else {
            Write-Log "qBittorrent sync failed: $msg" 'ERROR'
        }
        return $false
    }
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

function Test-AuthFailedFromStatusFile {
    <# True when status.json says auth_failed and config.json has not changed since it was
       written. -Status then reports that instead of logging in again (each failed login
       counts towards qBittorrent's ban). Any problem here means: not blocked. #>
    param($Config)
    try {
        if (-not $script:ToolsLoaded) { return $false }
        $sfPath = Get-StatusFilePath -ConfigPath $ConfigPath
        if (-not $sfPath -or -not (Test-Path -LiteralPath $sfPath)) { return $false }
        $sf = Get-Content -LiteralPath $sfPath -Raw | ConvertFrom-Json
        if (-not $sf -or ([string]$sf.state -ne 'auth_failed')) { return $false }
        $cfgTime = (Get-Item -LiteralPath $ConfigPath).LastWriteTimeUtc
        $sfTime  = (Get-Item -LiteralPath $sfPath).LastWriteTimeUtc
        return ($cfgTime -le $sfTime)
    } catch {
        return $false
    }
}

function Get-StatusSnapshot {
    <# Gathers everything -Status and -SupportBundle report on (talks to the VPN gateway and qBittorrent). #>
    param($Config)
    $found = Get-ProtonReservedPort -Config $Config
    $snap = [pscustomobject]@{
        Version = $script:Version; VpnIp = (Get-VpnPublicIp -Config $Config)
        Found = $found; AgeSec = $null; Verify = $null
        QbtOk = $false; QbtError = $null; QbtPort = $null
        RandomPort = $false; Upnp = $false; Iface = ''
        PortReachable = $script:PortReachable; InSync = $false
    }
    if ($found) {
        $snap.AgeSec = [int](([datetime]::UtcNow) - $found.TimestampUtc).TotalSeconds
        $snap.Verify = Test-PortForwarded -Config $Config -Port $found.Port
    }
    try {
        if (Test-AuthFailedFromStatusFile -Config $Config) {
            throw 'qBittorrent rejected the username or password (not retried; re-run Setup).'
        }
        $qbt = New-QbtSession -Config $Config
        $cur = Get-QbtListenPort -Qbt $qbt
        $snap.QbtOk = $true
        $snap.QbtPort = $cur.ListenPort
        $snap.RandomPort = $cur.RandomPort
        $snap.Upnp = $cur.Upnp
        $snap.Iface = $cur.Interface
        $snap.InSync = [bool]($found -and $cur.ListenPort -eq $found.Port)
    } catch {
        $snap.QbtError = $_.Exception.Message
    }
    if ($script:ToolsLoaded -and $Config.PortCheck -and $found -and $snap.InSync) {
        $snap.PortReachable = Test-PortReachable -Config $Config -Port $found.Port
    }
    return $snap
}

function Show-Status {
    param($Config)
    $snap = Get-StatusSnapshot -Config $Config
    $found = $snap.Found

    Write-Host ''
    Write-Host '  ProtonVPN -> qBittorrent status' -ForegroundColor Cyan
    Write-Host '  --------------------------------'
    Write-Host ("  Version            : {0} (auto-update {1})" -f $script:Version,
        $(if (-not $script:UpdaterLoaded) { 'unavailable' } elseif ($Config.AutoUpdate) { 'on' } else { 'off' }))
    Write-Host ("  VPN reachable      : {0}" -f $(if ($snap.VpnIp) { "yes ($($snap.VpnIp))" } else { 'no' }))
    if ($found) {
        Write-Host ("  VPN forwarded port : {0} (log age {1}s, internal {2})" -f $found.Port, $snap.AgeSec, $found.InternalPort)
        Write-Host ("  NAT-PMP confirm    : TCP={0} UDP={1}" -f $snap.Verify.Tcp, $snap.Verify.Udp)
    } else {
        Write-Host '  VPN forwarded port : not found'
    }
    if ($snap.QbtOk) {
        Write-Host ("  qBittorrent port   : {0}" -f $snap.QbtPort)
        if ($snap.InSync) {
            Write-Host '  Sync               : IN SYNC' -ForegroundColor Green
        } else {
            Write-Host '  Sync               : OUT OF SYNC' -ForegroundColor Yellow
        }
    } else {
        Write-Host ("  qBittorrent        : error - {0}" -f $snap.QbtError) -ForegroundColor Red
    }

    if ($script:ToolsLoaded) {
        Write-Host ''
        Write-Host '  Checks' -ForegroundColor Cyan
        foreach ($item in (Get-HealthChecks -Snap $snap -Config $Config)) {
            $color = switch ($item.Level) { 'OK' { 'Green' } 'WARN' { 'Yellow' } 'ERROR' { 'Red' } default { 'Gray' } }
            Write-Host ("  [{0,-5}] {1}" -f $item.Level, $item.Message) -ForegroundColor $color
            if ($item.Hint) { Write-Host ("          -> {0}" -f $item.Hint) -ForegroundColor DarkGray }
        }
    }
    Write-Host ''
}

function Invoke-Main {
    try {
        # Background service: take the single-instance mutex and count this start attempt
        # BEFORE loading the config, so a start that fails on a bad config still counts
        # towards the rollback of a new version. A start that loses the mutex race is not
        # a start attempt and exits quietly.
        $mutex = $null
        if (-not ($Status -or $SupportBundle -or $CheckUpdate -or $Update -or $Once)) {
            $mutex = New-Object System.Threading.Mutex($false, 'Global\ProtonPortSync')
            $acquired = $false
            try {
                $acquired = $mutex.WaitOne(0)
            }
            catch [System.Threading.AbandonedMutexException] {
                # The previous instance was killed while holding the mutex. We now own it,
                # so this is the normal watchdog-restart path, not an error.
                $acquired = $true
            }
            if (-not $acquired) {
                Write-Log 'Another instance is already running. Exiting.' 'INFO'
                return
            }
            if ($script:UpdaterLoaded) {
                try { [void](Register-UpdateStartAttempt) } catch { }
            }
        }

        $config = Get-Config

        if ($Status) {
            Show-Status -Config $config
            return
        }

        if ($SupportBundle) {
            if (-not $script:ToolsLoaded) {
                Write-Host 'ProtonPortSync.Tools.ps1 is not present in this folder.' -ForegroundColor Yellow
                return $false
            }
            $snap = Get-StatusSnapshot -Config $config
            $zip = New-SupportBundle -Config $config -Snap $snap -ConfigPath $ConfigPath -OutDir ([Environment]::GetFolderPath('Desktop'))
            Write-Host ''
            Write-Host "Support bundle created: $zip" -ForegroundColor Green
            Write-Host 'It contains your recent log, settings without the password, and the health checks.'
            Write-Host 'Public IP addresses and your Windows user name are removed. Look inside before sharing,'
            Write-Host 'then attach it to a GitHub issue: https://github.com/emperorgr/ProtonPortSync/issues'
            return
        }

        if ($CheckUpdate -or $Update) {
            if (-not $script:UpdaterLoaded) {
                Write-Host 'The updater (ProtonPortSync.Updater.ps1) is not present in this folder.' -ForegroundColor Yellow
                return $false
            }
            $u = Invoke-AutoUpdate -Config $config -CheckOnly:([bool]$CheckUpdate)
            Write-Host $u.Message
            if ($u.Result -eq 'updated') {
                $n = Restart-RunningService
                if ($n -gt 0) { Write-Host 'The background service was restarted on the new version.' }
                else { Write-Host 'Start the service again (or wait for the 10-minute watchdog) to run the new version.' }
            }
            if ($u.Result -eq 'error') { return $false }
            return
        }

        if ($Once) {
            Write-Log 'Running single sync cycle.'
            if (Test-AuthFailedFromStatusFile -Config $config) {
                # Same guard as the background loop: a rejected password is not retried (each
                # failed login counts towards qBittorrent's ban) until config.json changes.
                $script:Cycle = [pscustomobject]@{
                    State = 'auth_failed'; InSync = $false; VpnConnected = $false
                    VpnPort = $null; QbtPort = $null
                    Error = 'qBittorrent rejected the username or password.'
                }
                Write-Log 'qBittorrent rejected the username or password earlier and the configuration has not changed; not logging in again. Re-run ProtonPortSync.Setup.ps1.' 'ERROR'
                $onceResult = $false
            }
            else {
                $onceResult = Invoke-SyncCycle -Config $config
            }
            if ($script:ToolsLoaded) { try { Write-StatusFile -Config $config -Cycle $script:Cycle -Path (Get-StatusFilePath -ConfigPath $ConfigPath) -Force } catch { } }
            return $onceResult
        }

        # --- background loop -----------------------------------------------
        # Parameter first, then config.json, then 20 seconds (0 means "not set").
        $interval = 20
        if ($IntervalSeconds -gt 0) { $interval = $IntervalSeconds }
        elseif ([int]$config.IntervalSeconds -gt 0) { $interval = [int]$config.IntervalSeconds }
        if ($interval -lt 5) { $interval = 5 }   # applied to the final value, whatever its source

        Write-Log "ProtonPortSync $script:Version started (interval ${interval}s, WebUI $($config.WebUiUrl))."

        $script:Quiet = $true   # from here on, log to file only

        $updatePending = $false
        $nextUpdateCheck = $null
        if ($script:UpdaterLoaded) {
            try {
                $pending = Resolve-PendingUpdate
                if ($pending -eq 'rollback') {
                    $mutex.ReleaseMutex(); $mutex.Dispose()
                    [void](Start-ServiceRelaunch)
                    exit 0
                }
                $updatePending = ($pending -eq 'pending')
                $nextUpdateCheck = Get-NextUpdateCheck -Config $config
            } catch {
                Write-Log "Update bookkeeping failed: $($_.Exception.Message)" 'WARN'
                # Never leave automatic checks disabled because of a bookkeeping error.
                $nextUpdateCheck = (Get-Date).AddHours(1)
            }
        }

        # Probation is timed with a stopwatch, which is not affected by wall-clock changes.
        $probation = [System.Diagnostics.Stopwatch]::StartNew()
        $script:SuccessfulCycles = 0       # cycles that ended 'in_sync' (the port is applied and confirmed)
        $script:HealthyCycles = 0          # cycles with no exception and no 'error' (the loop is alive and sound)
        $script:UnhandledCycleErrors = 0   # cycles that threw an exception out of Invoke-SyncCycle
        $attemptsReset = $false
        $lastHeartbeat = Get-Date
        while ($true) {
            try { $config = Get-Config } catch { }   # keep the last good config if the file is mid-write
            $inSync = $false
            try {
                $inSync = Invoke-SyncCycle -Config $config
                if ($script:Cycle) {
                    if ($script:Cycle.State -eq 'in_sync') { $script:SuccessfulCycles++ }
                    if ($script:Cycle.State -ne 'error') { $script:HealthyCycles++ }
                }
            }
            catch {
                # An unexpected error in one cycle must not end the service.
                $script:UnhandledCycleErrors++
                if ($script:Cycle) { $script:Cycle.State = 'error'; $script:Cycle.Error = $_.Exception.Message }
                Write-Log "Sync cycle failed: $($_.Exception.Message)" 'ERROR'
            }
            if ($script:ToolsLoaded) {
                try {
                    Invoke-PortCheckIfDue -Config $config -Cycle $script:Cycle
                    Write-StatusFile -Config $config -Cycle $script:Cycle -Path (Get-StatusFilePath -ConfigPath $ConfigPath)
                } catch { }
            }

            # A freshly installed version is confirmed when either:
            #  - it has run 3 minutes AND 3 cycles ended in_sync (the port really was applied), or
            #  - it has run 30 minutes AND 30 cycles were healthy (no exception, no 'error'), which
            #    covers a loop that is alive while the environment is not ready (e.g. qBittorrent
            #    closed, or no VPN port announced).
            $elapsedMin = $probation.Elapsed.TotalMinutes
            if ($updatePending -and (
                    (($elapsedMin -ge 3) -and ($script:SuccessfulCycles -ge 3)) -or
                    (($elapsedMin -ge 30) -and ($script:HealthyCycles -ge 30)))) {
                $updatePending = $false
                try { Confirm-UpdateHealthy } catch { }
            }

            # A pending version that has run 10 minutes with no unhandled exception gets its
            # start count reset (once per process), so restarts with qBittorrent closed cannot
            # reach the rollback limit by themselves.
            if ($updatePending -and (-not $attemptsReset) -and ($elapsedMin -ge 10) -and ($script:UnhandledCycleErrors -eq 0)) {
                $attemptsReset = $true
                try { [void](Reset-UpdateStartAttempts) } catch { }
            }

            # Automatic update check (every UpdateCheckHours; persisted across restarts).
            if ($script:UpdaterLoaded -and $config.AutoUpdate -and $nextUpdateCheck -and ((Get-Date) -ge $nextUpdateCheck)) {
                $u = $null
                try { $u = Invoke-AutoUpdate -Config $config } catch { }
                if ($u -and $u.Result -eq 'updated') {
                    Write-Log "$($u.Message) Restarting." 'OK' -Force
                    $mutex.ReleaseMutex(); $mutex.Dispose()   # free the lock so the new copy can start at once
                    [void](Start-ServiceRelaunch)
                    exit 0
                }
                if ($u -and $u.Result -eq 'error') {
                    Write-Log $u.Message 'WARN'
                    $nextUpdateCheck = Get-NextUpdateCheck -Config $config -AfterError
                } else {
                    if ($u) { Write-Log $u.Message 'INFO' }
                    $nextUpdateCheck = Get-NextUpdateCheck -Config $config
                }
            }

            # Heartbeat every 30 minutes so "no log output" never looks like a dead service.
            if (((Get-Date) - $lastHeartbeat).TotalMinutes -ge 30) {
                $lastHeartbeat = Get-Date
                $state = if ($inSync) { 'in sync' } else { 'NOT in sync' }
                Write-Log ("Heartbeat: service alive, {0} (port {1})" -f $state, $config.LastAppliedPort) -Force
            }

            $wait = $interval
            if ($script:BanBackoffUntil -and (Get-Date) -lt $script:BanBackoffUntil) {
                $wait = [int](([datetime]$script:BanBackoffUntil - (Get-Date)).TotalSeconds)
                if ($wait -lt 30) { $wait = 30 }
            }
            Start-Sleep -Seconds $wait
        }
    }
    catch {
        Write-Log "Fatal: $($_.Exception.Message)" 'ERROR'
        Write-Host "Fatal: $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

# Only start when executed directly; dot-sourcing loads the functions for tests.
if ($MyInvocation.InvocationName -ne '.') {
    $mainResult = Invoke-Main
    if ($mainResult -eq $false) { exit 1 }
}
