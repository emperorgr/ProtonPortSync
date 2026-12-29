#Requires -Version 5.1
# End-to-end test: engine -> mock qBittorrent WebAPI -> verified port change.
# The mock listens on a free loopback port that differs from the ProtonVPN forwarded port,
# so the port qBittorrent ends up with can only have come from the engine.
$ErrorActionPreference = 'Stop'

$engine     = Join-Path $PSScriptRoot 'ProtonPortSync.ps1'
$mockScript = Join-Path $PSScriptRoot 'Test-MockQbtServer.ps1'
$stateFile  = Join-Path $env:TEMP 'pps-mock-state.json'
$cfgFile    = Join-Path $env:TEMP 'pps-e2e-config.json'
$errorLog   = Join-Path $env:TEMP 'pps-mock-errors.log'
$mock       = $null
$failed     = $false

function Get-FreeLoopbackPort {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
    $listener.Stop()
    return $port
}

function Invoke-EngineOnce {
    # Runs the engine in its own PowerShell so the real exit code is seen (0 = sync succeeded).
    param([string]$ConfigPath)
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -ConfigPath "{1}" -Once' -f $engine, $ConfigPath
    $p = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -Wait -PassThru -WindowStyle Hidden
    return $p.ExitCode
}

try {
    # 1. Learn the forwarded port the engine will see, then pick a mock port that is not that port.
    . $engine -ConfigPath $cfgFile          # dot-sourcing only loads the functions
    Add-Type -AssemblyName System.Security
    $blob = [Security.Cryptography.ProtectedData]::Protect(
                [Text.Encoding]::UTF8.GetBytes('secret'), $null, 'CurrentUser')
    $cfg = [pscustomobject]@{
        WebUiUrl          = ''
        Username          = 'admin'
        PasswordProtected = [Convert]::ToBase64String($blob)
        LogDirectory      = ''
        NatPmpGateway     = '10.2.0.1'
        NatPmpPort        = 5351
        IntervalSeconds   = 20
        LastAppliedPort   = 0
    }
    $found = Get-ProtonReservedPort -Config $cfg
    if (-not $found) { throw 'no forwarded port found in the ProtonVPN logs' }
    $expectPort = [int]$found.Port
    $port = Get-FreeLoopbackPort
    while ($port -eq $expectPort) { $port = Get-FreeLoopbackPort }

    # 2. Start the mock on that port and wait until it answers.
    if (Test-Path -LiteralPath $stateFile) { Remove-Item -LiteralPath $stateFile -Force }
    $mock = Start-Process -FilePath 'powershell.exe' -PassThru -WindowStyle Hidden -ArgumentList (
        '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Port {1} -StateFile "{2}" -ErrorLog "{3}"' -f
        $mockScript, $port, $stateFile, $errorLog)

    $ready = $false
    for ($i = 0; $i -lt 40 -and -not $ready; $i++) {
        if ($mock.HasExited) { throw 'the mock server exited early (see the error log)' }
        try {
            $null = Invoke-WebRequest "http://127.0.0.1:$port/api/v2/app/version" -UseBasicParsing -TimeoutSec 1
            $ready = $true
        } catch { Start-Sleep -Milliseconds 250 }
    }
    if (-not $ready) { throw 'Mock server did not start' }
    Write-Host ("Mock qBittorrent is up on port {0} (ProtonVPN forwards {1})." -f $port, $expectPort) -ForegroundColor Green

    # 3. Config pointing at the mock.
    $cfg.WebUiUrl = "http://127.0.0.1:$port"
    $cfg | ConvertTo-Json | Set-Content -LiteralPath $cfgFile -Encoding UTF8
    $setBefore = [int](Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json).set_preferences

    Write-Host "`n--- Running engine -Once ---" -ForegroundColor Cyan
    $exit = Invoke-EngineOnce -ConfigPath $cfgFile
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
    if ([int]$state.listen_port -ne $expectPort)     { throw "expected listen_port $expectPort, got $($state.listen_port)" }
    Write-Host ("`nPASS: qBittorrent port synced to {0}" -f $expectPort) -ForegroundColor Green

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
    if ($failed -and (Test-Path -LiteralPath $errorLog)) {
        Write-Host '--- mock server errors ---' -ForegroundColor Yellow
        Get-Content -LiteralPath $errorLog
    }
    foreach ($f in @($stateFile, $cfgFile, $errorLog)) {
        Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue
    }
    Write-Host 'Mock server stopped.'
}

if ($failed) { exit 1 }
