#Requires -Version 5.1
<#
.SYNOPSIS
    Live test: corrupts the real qBittorrent listen port, then proves the engine fixes it.

.DESCRIPTION
    This is DESTRUCTIVE in a small way: it moves the live qBittorrent instance to
    port 40000 (or 40001) for a few seconds, so torrents are briefly unreachable. It then
    runs one sync cycle and checks that the port became the ProtonVPN forwarded port.
    Whatever happens, the ORIGINAL listen port is put back at the end (try/finally).

    Note: if ProtonVPN forwards a different port than qBittorrent had before the test,
    the restore puts the original port back, so qBittorrent is out of sync again until
    the background service corrects it.

    Requires a configured ProtonPortSync (run ProtonPortSync.Setup.ps1 first), ProtonVPN
    connected with a forwarded port, and a running qBittorrent instance.

.PARAMETER Yes
    Skip the confirmation prompt.

.EXAMPLE
    .\Test-RealClient.ps1
#>
[CmdletBinding()]
param([switch]$Yes)

$ErrorActionPreference = 'Stop'

$enginePath = Join-Path $PSScriptRoot 'ProtonPortSync.ps1'
$configPath = Join-Path $env:LOCALAPPDATA 'ProtonPortSync\config.json'

if (-not (Test-Path -LiteralPath $configPath)) {
    throw "No configuration found at $configPath. Run ProtonPortSync.Setup.ps1 first."
}

if (-not $Yes) {
    Write-Host 'This temporarily changes the listen port of the LIVE qBittorrent instance.' -ForegroundColor Yellow
    $answer = Read-Host 'Continue? (y/N)'
    if ($answer -notmatch '^(y|yes)$') { Write-Host 'Aborted.'; return }
}

. $enginePath -ConfigPath $configPath

$cfg = Get-Config
$qbt = New-QbtSession -Config $cfg
$original = (Get-QbtListenPort -Qbt $qbt).ListenPort
Write-Host ("Authenticated OK. Current listen_port = {0}" -f $original) -ForegroundColor Green

$bogus = if ($original -ne 40000) { 40000 } else { 40001 }
$passed = $false

try {
    Write-Host ("Setting a deliberately wrong port ({0})..." -f $bogus)
    Set-QbtListenPort -Qbt $qbt -Port $bogus
    Start-Sleep -Milliseconds 600
    $wrong = (Get-QbtListenPort -Qbt $qbt).ListenPort
    Write-Host ("Now listen_port = {0} (expected {1})" -f $wrong, $bogus)

    # The expected value is the port ProtonVPN announces now, not the port qBittorrent had before.
    $vpn = Get-ProtonReservedPort -Config $cfg
    if (-not $vpn) { throw 'ProtonVPN has not announced a forwarded port, so the sync cannot be checked.' }
    $detected = [int]$vpn.Port
    Write-Host ("ProtonVPN forwards port {0}" -f $detected)

    Write-Host 'Running the sync cycle...' -ForegroundColor Cyan
    $ok = Invoke-SyncCycle -Config $cfg
    $fixed = (Get-QbtListenPort -Qbt $qbt).ListenPort
    Write-Host ("After sync: listen_port = {0}, cycle returned {1}" -f $fixed, $ok)

    $passed = ($wrong -eq $bogus) -and ($fixed -eq $detected) -and [bool]$ok
    if ($passed) {
        Write-Host ("PASS: real qBittorrent port was corrected {0} -> {1}" -f $bogus, $detected) -ForegroundColor Green
    } else {
        Write-Host 'FAIL' -ForegroundColor Red
    }
}
finally {
    # Put the original listen port back, even if the test stopped half way.
    try {
        $now = (Get-QbtListenPort -Qbt $qbt).ListenPort
        if ($now -ne $original) {
            Set-QbtListenPort -Qbt $qbt -Port $original
            Write-Host ("Restored the original listen_port {0}." -f $original)
        }
    } catch {
        Write-Host ("WARN: could not restore listen_port {0}: {1}" -f $original, $_.Exception.Message) -ForegroundColor Yellow
    }
}

if (-not $passed) { exit 1 }
