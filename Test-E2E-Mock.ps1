#Requires -Version 5.1
# End-to-end test: engine -> mock qBittorrent WebAPI -> verified port change.
# Self-contained: the ProtonVPN log is a fixture written into a temporary folder (config LogDirectory),
# so the real ProtonVPN logs are never read. The fixture forwards a port that differs from the mock's
# starting listen_port, so a change can only come from the engine. NAT-PMP is sent to a closed local
# UDP port, so the test never talks to a real VPN gateway.
# Windows only: the engine keeps the qBittorrent password with DPAPI, which is not available on other
# platforms. Runs under Windows PowerShell 5.1 or PowerShell 7 on Windows.
$ErrorActionPreference = 'Stop'

$engine        = Join-Path $PSScriptRoot 'ProtonPortSync.ps1'
$mockScript    = Join-Path $PSScriptRoot 'Test-MockQbtServer.ps1'
$isWindowsHost = ($PSVersionTable.PSEdition -ne 'Core') -or $IsWindows
$psHost        = (Get-Process -Id $PID).Path     # the PowerShell that runs this test
$work          = Join-Path ([IO.Path]::GetTempPath()) ('pps-e2e-' + [guid]::NewGuid().ToString('N'))
$logDir        = Join-Path $work 'logs'
$cfgFile       = Join-Path $work 'config.json'
$stateFile     = Join-Path $work 'mock-state.json'
$errorLog      = Join-Path $work 'mock-errors.log'
$forwarded     = 51820      # the port the fixture log announces (the mock starts on 51274)
$mock          = $null
$failed        = $false

# Hide the child windows where that is possible (Start-Process has no -WindowStyle on Linux/macOS).
$hidden = @{}
if ($isWindowsHost) { $hidden['WindowStyle'] = 'Hidden' }

function Get-FreePort {
    param([ValidateSet('Tcp', 'Udp')][string]$Kind = 'Tcp')
    if ($Kind -eq 'Tcp') {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
        $listener.Start()
        $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
        $listener.Stop()
        return $port
    }
    $udp = New-Object System.Net.Sockets.UdpClient 0
    $port = ([System.Net.IPEndPoint]$udp.Client.LocalEndPoint).Port
    $udp.Close()
    return $port
}

function Invoke-EngineOnce {
    # Runs the engine in its own PowerShell so the real exit code is seen (0 = sync succeeded).
    param([string]$ConfigPath)
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -ConfigPath "{1}" -Once' -f $engine, $ConfigPath
    $p = Start-Process -FilePath $psHost -ArgumentList $arguments -Wait -PassThru @hidden
    return $p.ExitCode
}

try {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null

    # 1. Fixture ProtonVPN log: an hour-old announcement (must be ignored) and the current one (must win).
    $now = [datetime]::UtcNow
    Set-Content -LiteralPath (Join-Path $logDir 'client-logs-e2e.txt') -Encoding ASCII -Value @(
        ('{0} [INFO] Port pair 40000->40000' -f $now.AddHours(-1).ToString('yyyy-MM-ddTHH:mm:ss.fffZ')),
        ('{0} [INFO] Port pair {1}->{1}' -f $now.ToString('yyyy-MM-ddTHH:mm:ss.fffZ'), $forwarded))

    # 2. A mock port that is not the forwarded port, and a closed UDP port for NAT-PMP.
    $port    = Get-FreePort
    while ($port -eq $forwarded) { $port = Get-FreePort }
    $natPort = Get-FreePort -Kind Udp

    # The password is stored with DPAPI, as Setup does.
    Add-Type -AssemblyName System.Security
    $blob = [Security.Cryptography.ProtectedData]::Protect(
                [Text.Encoding]::UTF8.GetBytes('secret'), $null, 'CurrentUser')
    $cfg = [pscustomobject]@{
        WebUiUrl          = "http://127.0.0.1:$port"
        Username          = 'admin'
        PasswordProtected = [Convert]::ToBase64String($blob)
        LogDirectory      = $logDir
        NatPmpGateway     = '127.0.0.1'
        NatPmpPort        = $natPort
        IntervalSeconds   = 20
        LastAppliedPort   = 0
    }
    $cfg | ConvertTo-Json | Set-Content -LiteralPath $cfgFile -Encoding UTF8

    # 3. Start the mock and wait until it answers.
    $mockArgs = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Port {1} -StateFile "{2}" -ErrorLog "{3}"' -f
                $mockScript, $port, $stateFile, $errorLog
    $mock = Start-Process -FilePath $psHost -ArgumentList $mockArgs -PassThru @hidden

    $ready = $false
    for ($i = 0; $i -lt 40 -and -not $ready; $i++) {
        if ($mock.HasExited) { throw 'the mock server exited early (see the error log)' }
        try {
            $null = Invoke-WebRequest "http://127.0.0.1:$port/api/v2/app/version" -UseBasicParsing -TimeoutSec 1
            $ready = $true
        } catch { Start-Sleep -Milliseconds 250 }
    }
    if (-not $ready) { throw 'Mock server did not start' }
    Write-Host ("Mock qBittorrent is up on port {0} (the fixture forwards {1})." -f $port, $forwarded) -ForegroundColor Green

    $setBefore = [int](Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json).set_preferences

    Write-Host "`n--- Running engine -Once ---" -ForegroundColor Cyan
    $exit  = Invoke-EngineOnce -ConfigPath $cfgFile
    $state = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json

    Write-Host "`n--- Results ---" -ForegroundColor Cyan
    Write-Host ("engine exit code      : {0}" -f $exit)
    Write-Host ("logins performed      : {0}" -f $state.logins)
    Write-Host ("setPreferences calls  : {0} (before the run: {1})" -f $state.set_preferences, $setBefore)
    Write-Host ("last setPreferences   : {0}" -f $state.last_body)
    Write-Host ("listen_port now       : {0}" -f $state.listen_port)

    if ($exit -ne 0)                                 { throw "the engine exited with code $exit" }
    if ([int]$state.logins -lt 1)                    { throw 'the engine did not log in to the mock' }
    if ([int]$state.set_preferences -le $setBefore)  { throw 'the engine did not send setPreferences' }
    if ([int]$state.listen_port -ne $forwarded)      { throw "expected listen_port $forwarded, got $($state.listen_port)" }
    Write-Host ("`nPASS: qBittorrent port synced to {0} (the newest announcement, not the hour-old one)" -f $forwarded) -ForegroundColor Green

    # 4. Idempotency: a second run must not write the preferences again.
    $setAfterFirst  = [int]$state.set_preferences
    $bodyAfterFirst = $state.last_body
    $exit2  = Invoke-EngineOnce -ConfigPath $cfgFile
    $state2 = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
    if ($exit2 -ne 0) { throw "the second engine run exited with code $exit2" }
    if (([int]$state2.set_preferences -ne $setAfterFirst) -or ($state2.last_body -ne $bodyAfterFirst)) {
        throw ("the second run rewrote the preferences (calls {0} -> {1})" -f $setAfterFirst, $state2.set_preferences)
    }
    Write-Host 'PASS: second run was a no-op (idempotent)' -ForegroundColor Green
}
catch {
    $failed = $true
    Write-Host ("FAIL: {0}" -f $_.Exception.Message) -ForegroundColor Red
}
finally {
    if ($mock -and -not $mock.HasExited) { Stop-Process -Id $mock.Id -Force }
    if ($failed) {
        if (Test-Path -LiteralPath $errorLog) {
            Write-Host '--- mock server errors ---' -ForegroundColor Yellow
            Get-Content -LiteralPath $errorLog
        }
        $engineLog = Join-Path $work 'ProtonPortSync.log'
        if (Test-Path -LiteralPath $engineLog) {
            Write-Host '--- engine log (last 30 lines) ---' -ForegroundColor Yellow
            Get-Content -LiteralPath $engineLog -Tail 30
        }
    }
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host 'Mock server stopped.'
}

if ($failed) { exit 1 }
