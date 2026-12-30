#Requires -Version 5.1
<#
.SYNOPSIS
    Tests the self-updater (ProtonPortSync.Updater.ps1) without touching the network
    or your real installation: a fake GitHub (release feed + archives) and a temporary
    install folder are used.

.PARAMETER Live
    Additionally query the real GitHub repository (feed, API and archive download),
    validating the newest real release WITHOUT installing it. If GITHUB_TOKEN is set
    (CI), the REST and feed calls send it as an Authorization header.
#>
[CmdletBinding()]
param([switch]$Live)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem

$repoRoot = $PSScriptRoot
$script:pass = 0
$script:fail = 0
function Assert-That {
    param([bool]$Condition, [string]$Message)
    if ($Condition) { $script:pass++; Write-Host "  ok   $Message" }
    else            { $script:fail++; Write-Host "  FAIL $Message" -ForegroundColor Red }
}

# --- minimal stand-ins for what the main script provides -----------------------
$script:LogLines = @()
function Write-Log { param([string]$Message, [string]$Level = 'INFO', [switch]$Force) $script:LogLines += "$Level $Message" }
$script:Version = '1.0.0'

$tmp = Join-Path ([IO.Path]::GetTempPath()) ('pps-test-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null
$script:InstallDir     = Join-Path $tmp 'install'
$script:UpdateStateDir = Join-Path $tmp 'state'
New-Item -ItemType Directory -Path $script:InstallDir, $script:UpdateStateDir | Out-Null

. (Join-Path $repoRoot 'ProtonPortSync.Updater.ps1')

# --- fixtures --------------------------------------------------------------------
$allowed = @(Get-ChildItem -LiteralPath $repoRoot -File | Where-Object { Test-UpdateFileName $_.Name })
foreach ($f in $allowed) { Copy-Item -LiteralPath $f.FullName -Destination $script:InstallDir }

$fixtures = Join-Path $tmp 'fixtures'
New-Item -ItemType Directory -Path $fixtures | Out-Null

function New-FakeRelease {
    <# Creates fixtures\<tag>.zip shaped like GitHub's source archive. #>
    param([string]$Tag, [string]$VersionInside, [string]$Mutate = '')
    $root = Join-Path $fixtures ("src-$Tag\ProtonPortSync-" + $Tag.TrimStart('v'))
    New-Item -ItemType Directory -Path $root -Force | Out-Null
    foreach ($f in $allowed) { Copy-Item -LiteralPath $f.FullName -Destination $root }
    $main = Join-Path $root 'ProtonPortSync.ps1'
    $text = [IO.File]::ReadAllText($main)
    $text = $text -replace "\`$script:Version = '[0-9.]+'", "`$script:Version = '$VersionInside'"
    [IO.File]::WriteAllText($main, $text)
    if ($Mutate -eq 'syntax') { [IO.File]::WriteAllText((Join-Path $root 'Test-Broken.ps1'), 'function { {{ oops') }
    $zip = Join-Path $fixtures "$Tag.zip"
    if (Test-Path $zip) { Remove-Item $zip -Force }
    [IO.Compression.ZipFile]::CreateFromDirectory((Join-Path $fixtures "src-$Tag"), $zip)
    if ($Mutate -eq 'reserved') {
        # Device names are added as zip entries only: nothing is ever written to disk here.
        $z = [IO.Compression.ZipFile]::Open($zip, 'Update')
        foreach ($name in @('ProtonPortSync-x/NUL.cmd', 'ProtonPortSync-x/COM1.cmd')) {
            $e = $z.CreateEntry($name)
            $w = New-Object IO.StreamWriter($e.Open()); $w.Write('@echo off'); $w.Dispose()
        }
        $z.Dispose()
    }
    if ($Mutate -eq 'big') {
        # 6 MB of zeros: compresses to almost nothing, but the uncompressed total is over the 5 MB cap.
        $z = [IO.Compression.ZipFile]::Open($zip, 'Update')
        $e = $z.CreateEntry('ProtonPortSync-x/Test-Big.ps1')
        $s = $e.Open(); $buf = New-Object 'byte[]' (6MB); $s.Write($buf, 0, $buf.Length); $s.Dispose()
        $z.Dispose()
    }
    if ($Mutate -eq 'slip') {
        $z = [IO.Compression.ZipFile]::Open($zip, 'Update')
        foreach ($name in @('ProtonPortSync-evil/../../evil.ps1', 'ProtonPortSync-evil/..\..\evil.cmd', '../evil.ps1', 'ProtonPortSync-evil/sub/nested.ps1')) {
            $e = $z.CreateEntry($name)
            $w = New-Object IO.StreamWriter($e.Open()); $w.Write('Write-Host evil'); $w.Dispose()
        }
        $z.Dispose()
    }
}
function Get-DirHash { param([string]$Dir)
    (Get-ChildItem -LiteralPath $Dir -File | Sort-Object Name | ForEach-Object { (Get-FileHash -LiteralPath $_.FullName).Hash }) -join ',' }

function New-TestBackup {
    <# A stand-in backup folder; -Complete adds the marker that makes it usable. #>
    param([string]$Path, [switch]$Complete)
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $Path 'ProtonPortSync.ps1') -Value '# backup stub' -Encoding ASCII
    if ($Complete) { Set-Content -LiteralPath (Join-Path $Path '.complete') -Value '0.0.0' -Encoding ASCII }
}

function Set-TestState {
    <# Writes update-state.json with the given fields (others take their defaults). #>
    param([hashtable]$Fields = @{})
    $s = [ordered]@{ LastCheckUtc = ''; SkipVersions = @(); PendingFrom = ''; PendingTo = ''; PendingAttempts = 0
                     PendingBackup = ''; PendingSince = ''; RestoreFailed = $false }
    foreach ($k in $Fields.Keys) { $s[$k] = $Fields[$k] }
    Save-UpdateState ([pscustomobject]$s)
}

$script:FeedTags = @()
function Get-FeedText {
    $entries = foreach ($t in $script:FeedTags) {
        "<entry><id>tag:github.com,2008:Repository/1/$t</id><updated>2026-11-25T00:00:00Z</updated>" +
        "<link rel=`"alternate`" type=`"text/html`" href=`"https://github.com/emperorgr/ProtonPortSync/releases/tag/$t`"/>" +
        "<title>$t</title></entry>"
    }
    '<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><id>x</id><title>Releases</title>' + ($entries -join '') + '</feed>'
}

# Replace the network primitives with fakes (the real ones are exercised with -Live).
if (-not $Live) {
    $script:FeedFails = $false
    $script:TagCalls = @()          # tags whose releases/tags/<tag> record was requested
    $script:PrereleaseTags = @()    # tags the fake GitHub reports as pre-releases
    $script:TagFails = $false       # make the releases/tags/<tag> call fail
    function Get-UpdateWebText {
        param([string]$Uri)
        if ($Uri -like '*releases.atom') { if ($script:FeedFails) { throw 'feed unavailable' }; return (Get-FeedText) }
        if ($Uri -like '*/releases/tags/*') {
            $tag = ($Uri -split '/')[-1]
            $script:TagCalls += $tag
            if ($script:TagFails) { throw 'API rate limit reached' }
            $pre = if ($script:PrereleaseTags -contains $tag) { 'true' } else { 'false' }
            return ('{"tag_name":"' + $tag + '","draft":false,"prerelease":' + $pre + '}')
        }
        if ($Uri -like '*/releases?per_page=*') {
            return '[{"tag_name":"v99.0.0","draft":true,"prerelease":false},{"tag_name":"v50.0.0","draft":false,"prerelease":true},' +
                   '{"tag_name":"macos-v0.1.0-beta.1","draft":false,"prerelease":true},{"tag_name":"v9.10.0","draft":false,"prerelease":false},' +
                   '{"tag_name":"v9.9.0","draft":false,"prerelease":false}]'
        }
        throw "unexpected URI $Uri"
    }
    function Save-UpdateFile {
        param([string]$Uri, [string]$OutFile)
        if ($Uri -notmatch '/archive/refs/tags/(v[0-9.]+)\.zip$') { throw "unexpected URI $Uri" }
        Copy-Item -LiteralPath (Join-Path $fixtures "$($Matches[1]).zip") -Destination $OutFile
    }
}

try {
    if (-not $Live) {
        Write-Host 'Version parsing and release selection'
        Assert-That ((ConvertTo-UpdateVersion 'v1.2.3') -eq [version]'1.2.3') 'v1.2.3 parses'
        Assert-That ($null -eq (ConvertTo-UpdateVersion 'v1.2.3-beta.1')) 'beta suffix is rejected'
        Assert-That ($null -eq (ConvertTo-UpdateVersion 'macos-v0.1.0-beta.1')) 'macOS tag is rejected'
        Assert-That ($null -eq (ConvertTo-UpdateVersion 'v1.2')) 'two-part version is rejected'
        Assert-That ($null -eq (ConvertTo-UpdateVersion '1.2.3')) 'a version without the v prefix is rejected'
        Assert-That ($null -eq (ConvertTo-UpdateVersion 'v1.2.3.4')) 'a four-part version is rejected'
        $skipped = [pscustomobject]@{ SkipVersions = @('1.2.3') }
        Assert-That (Test-UpdateVersionSkipped -State $skipped -Tag 'v1.2.3') 'skip entry without v matches the v tag'
        Assert-That (-not (Test-UpdateVersionSkipped -State $skipped -Tag 'v1.2.4')) 'a different version is not skipped'
        Assert-That (Test-UpdateVersionSkipped -State ([pscustomobject]@{ SkipVersions = @('v1.2.5') }) -Tag '1.2.5') 'skip entry with v matches a tag without v'

        $script:FeedTags = @('macos-v0.1.0-beta.1', 'v1.1.1', 'v9.9.0', 'v9.10.0', 'v10.0.0-beta.1', 'v1.1.0')
        $latest = Get-LatestRelease
        Assert-That ($latest.Tag -eq 'v9.10.0') 'feed: picks v9.10.0 (numeric order, ignores beta and macOS tags)'
        $script:FeedFails = $true
        $latest = Get-LatestRelease
        Assert-That ($latest.Tag -eq 'v9.10.0') 'API fallback: ignores drafts and pre-releases'
        $script:FeedFails = $false
        $script:FeedTags = @('macos-v0.1.0-beta.1')
        Assert-That ((Get-LatestRelease).Tag -eq 'v9.10.0') 'feed without a usable tag falls back to the API'

        Write-Host 'Feed result is confirmed through releases/tags/<tag>'
        $script:FeedTags = @('v1.1.1', 'v9.9.9')
        $script:PrereleaseTags = @('v9.9.9')
        $latest = Get-LatestRelease
        Assert-That ($latest.Tag -eq 'v9.10.0') 'the feed picks v9.9.9, but GitHub marks it a pre-release, so the API list is used'
        $script:PrereleaseTags = @()
        $script:FeedTags = @('v9.9.0')
        $script:TagCalls = @()
        $script:TagFails = $true
        $latest = Get-LatestRelease
        Assert-That ($latest.Tag -eq 'v9.9.0') 'a failed tag check keeps the feed result (the API would have given v9.10.0)'
        $script:TagFails = $false
        $latest = Get-LatestRelease
        Assert-That (($latest.Tag -eq 'v9.9.0') -and (@($script:TagCalls) -contains 'v9.9.0')) 'a stable feed result is confirmed by a releases/tags/<tag> request'

        Write-Host 'Check only / up to date'
        $script:FeedTags = @('v1.1.1', 'v9.10.0')
        New-FakeRelease -Tag 'v9.10.0' -VersionInside '9.10.0'
        $before = Get-DirHash $script:InstallDir
        $r = Invoke-AutoUpdate -Config $null -CheckOnly
        Assert-That ($r.Result -eq 'available') 'newer release reported as available'
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'check-only changes nothing'
        $script:Version = '9.10.0'
        Assert-That ((Invoke-AutoUpdate -Config $null).Result -eq 'uptodate') 'same version -> up to date'
        $script:Version = '1.0.0'

        Write-Host 'Install'
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'updated') "update installed ($($r.Message))"
        $main = [IO.File]::ReadAllText((Join-Path $script:InstallDir 'ProtonPortSync.ps1'))
        Assert-That ($main -match "\`$script:Version = '9\.10\.0'") 'main script is the new version'
        Assert-That (-not (Get-ChildItem -LiteralPath $script:InstallDir -Filter '*.new')) 'no .new leftovers'
        $state = Get-UpdateState
        Assert-That ($state.PendingTo -eq '9.10.0' -and $state.PendingFrom -eq '1.0.0') 'pending marker written'
        $since = Get-PendingSince -State $state
        Assert-That (($null -ne $since) -and ([Math]::Abs(([datetime]::UtcNow - $since).TotalMinutes) -lt 5)) 'the marker records when the update was installed (PendingSince)'
        Assert-That (Test-Path (Join-Path $state.PendingBackup 'ProtonPortSync.ps1')) 'backup of the old files exists'
        $backupMain = [IO.File]::ReadAllText((Join-Path $state.PendingBackup 'ProtonPortSync.ps1'))
        Assert-That ($backupMain -notmatch "Version = '9\.10\.0'") 'backup holds the OLD version'
        $bakFile = Join-Path $state.PendingBackup 'ProtonPortSync.ps1'
        [IO.File]::WriteAllText($bakFile, '# SENTINEL')
        $kept = Backup-CurrentInstall
        Assert-That (($kept -eq $state.PendingBackup) -and ([IO.File]::ReadAllText($bakFile) -eq '# SENTINEL')) 'an existing complete backup is not overwritten'
        [IO.File]::WriteAllText($bakFile, $backupMain)
        Assert-That ($state.LastCheckUtc -ne '') 'last check time recorded'
        $stateFile = Join-Path $script:UpdateStateDir 'update-state.json'
        $stateBytes = [IO.File]::ReadAllBytes($stateFile)
        Assert-That ($stateBytes[0] -eq 0x7B) 'state file is written without a byte-order mark'
        Assert-That (-not (Test-Path -LiteralPath "$stateFile.tmp")) 'state is written atomically (no temp file left)'
        $script:FeedTags = @('v9.10.0', 'v9.50.0')
        $gate = Invoke-AutoUpdate -Config $null
        Assert-That ($gate.Result -eq 'pending') 'a newer release waits while an update is on probation'
        $script:FeedTags = @('v9.10.0')

        Write-Host 'Probation, confirmation and rollback'
        $script:Version = '9.10.0'
        $script:StartAttemptRegistered = $false
        Register-UpdateStartAttempt
        Register-UpdateStartAttempt
        Assert-That ([int](Get-UpdateState).PendingAttempts -eq 1) 'a process counts its start once, however often it registers'
        Assert-That ((Resolve-PendingUpdate) -eq 'pending') 'first start of new version -> on probation'
        Confirm-UpdateHealthy
        Assert-That ((Get-UpdateState).PendingTo -eq '') 'healthy start clears the marker'
        Assert-That ((Resolve-PendingUpdate) -eq 'none') 'nothing pending afterwards'

        # simulate a version that cannot stay up
        $script:Version = '1.0.0'
        New-FakeRelease -Tag 'v9.11.0' -VersionInside '9.11.0'
        $script:FeedTags = @('v9.11.0')
        Assert-That ((Invoke-AutoUpdate -Config $null).Result -eq 'updated') 'second update installed'
        $script:Version = '9.11.0'
        $script:StartAttemptRegistered = $false
        $firstHash = Get-DirHash $script:InstallDir
        1..3 | ForEach-Object { $x = Resolve-PendingUpdate; Assert-That ($x -eq 'pending') "start $_ of 3 tolerated" }
        $x = Resolve-PendingUpdate
        Assert-That ($x -eq 'rollback') 'fourth failed start -> rollback'
        $restored = [IO.File]::ReadAllText((Join-Path $script:InstallDir 'ProtonPortSync.ps1'))
        Assert-That ($restored -notmatch "Version = '9\.11\.0'") 'old files restored'
        Assert-That ((Get-UpdateState).SkipVersions -contains 'v9.11.0') 'bad version added to the skip list'
        $script:Version = '1.0.0'
        Assert-That ((Invoke-AutoUpdate -Config $null).Result -eq 'skipped') 'skipped version is not retried'

        Write-Host 'Rollback without a backup'
        $script:StartAttemptRegistered = $false
        $script:Version = '9.20.0'
        Save-UpdateState ([pscustomobject]@{ LastCheckUtc = ''; SkipVersions = @(); PendingFrom = '1.0.0'; PendingTo = '9.20.0'; PendingAttempts = 3; PendingBackup = (Join-Path $tmp 'no-such-backup') })
        Assert-That ((Resolve-PendingUpdate) -eq 'none') 'failed start with no backup: nothing restored, so none (not rollback)'
        Assert-That ((Get-UpdateState).SkipVersions -contains 'v9.20.0') 'the failed version is still skipped'

        Write-Host 'Bad archives are rejected before anything changes'
        New-Item -ItemType Directory -Path $script:UpdateStateDir -Force | Out-Null
        Remove-Item (Join-Path $script:UpdateStateDir 'update-state.json') -Force
        $script:Version = '1.0.0'
        New-FakeRelease -Tag 'v9.12.0' -VersionInside '9.12.0' -Mutate 'syntax'
        $script:FeedTags = @('v9.12.0')
        $before = Get-DirHash $script:InstallDir
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'error' -and $r.Message -match 'syntax error') "syntax error rejected ($($r.Message))"
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'install folder untouched after syntax error'

        New-FakeRelease -Tag 'v9.13.0' -VersionInside '0.0.1'
        $script:FeedTags = @('v9.13.0')
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'error' -and $r.Message -match 'not 9\.13\.0') "version mismatch rejected ($($r.Message))"
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'install folder untouched after version mismatch'

        Write-Host 'Zip-slip and unexpected entries'
        New-FakeRelease -Tag 'v9.14.0' -VersionInside '9.14.0' -Mutate 'slip'
        $script:FeedTags = @('v9.14.0')
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'updated') "valid files still install ($($r.Message))"
        $stray = @(Get-ChildItem -LiteralPath $tmp -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -in 'evil.ps1', 'evil.cmd', 'nested.ps1' })
        Assert-That ($stray.Count -eq 0) ('no file escaped or was extracted from nested paths' +
            $(if ($stray.Count) { ' - found: ' + (($stray | ForEach-Object { $_.FullName }) -join '; ') } else { '' }))
        Assert-That (-not (Test-Path (Join-Path ([IO.Path]::GetTempPath()) 'evil.ps1'))) 'nothing written to the temp folder'

        Write-Host 'Reserved device names and the size cap'
        Assert-That ((Test-WindowsReservedName 'NUL.cmd') -and (Test-WindowsReservedName 'COM1.cmd') -and (Test-WindowsReservedName 'lpt9')) 'NUL, COM1 and LPT9 are reserved (any case, any extension)'
        Assert-That ((-not (Test-WindowsReservedName 'CONSOLE.cmd')) -and (-not (Test-WindowsReservedName 'COM10.cmd')) -and (-not (Test-WindowsReservedName 'ProtonPortSync.ps1'))) 'similar names are not reserved'
        Remove-Item -LiteralPath (Join-Path $script:UpdateStateDir 'update-state.json') -Force -ErrorAction SilentlyContinue
        New-FakeRelease -Tag 'v9.16.0' -VersionInside '9.16.0' -Mutate 'reserved'
        $reservedStage = Join-Path $tmp 'stage-reserved'
        New-Item -ItemType Directory -Path $reservedStage | Out-Null
        Expand-UpdateArchive -Zip (Join-Path $fixtures 'v9.16.0.zip') -StageDir $reservedStage
        $staged = @(Get-ChildItem -LiteralPath $reservedStage -File | ForEach-Object { $_.Name })
        Assert-That (($staged -contains 'ProtonPortSync.ps1') -and ($staged -notcontains 'NUL.cmd') -and ($staged -notcontains 'COM1.cmd')) 'reserved device names are skipped silently and valid files are still extracted'
        New-FakeRelease -Tag 'v9.17.0' -VersionInside '9.17.0' -Mutate 'big'
        $script:Version = '1.0.0'
        $script:FeedTags = @('v9.17.0')
        $before = Get-DirHash $script:InstallDir
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'error' -and $r.Message -match 'too large') "an archive over 5 MB of files is refused ($($r.Message))"
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'install folder untouched after the size refusal'

        Write-Host 'Git checkout is never modified'
        $script:Version = '1.0.0'
        New-FakeRelease -Tag 'v9.15.0' -VersionInside '9.15.0'
        $script:FeedTags = @('v9.15.0')
        New-Item -ItemType Directory -Path (Join-Path $script:InstallDir '.git') | Out-Null
        $before = Get-DirHash $script:InstallDir
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'skipped' -and $r.Message -match 'git checkout') 'git checkout -> skipped'
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'git checkout untouched'
        Remove-Item (Join-Path $script:InstallDir '.git') -Recurse -Force

        Write-Host 'Unreadable state file'
        $statePath = Join-Path $script:UpdateStateDir 'update-state.json'
        Set-Content -LiteralPath $statePath -Value '{ this is not json' -Encoding ASCII
        $script:Version = '1.0.0'
        $script:FeedTags = @('v9.18.0')
        New-FakeRelease -Tag 'v9.18.0' -VersionInside '9.18.0'
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'error' -and $r.Message -match 'cannot be read') 'an unreadable state file blocks the install (no rollback protection)'
        Assert-That ((Get-Content -LiteralPath $statePath -Raw).Trim() -eq '{ this is not json') 'the unreadable state file is left exactly as it was'
        Remove-Item -LiteralPath $statePath -Force

        Write-Host 'Scheduling'
        $cfg = [pscustomobject]@{ UpdateCheckHours = 6 }
        $next = Get-NextUpdateCheck -Config $cfg
        Assert-That ($next -ge (Get-Date).AddMinutes(1.5)) 'next check is not immediate after a restart'
        $err = Get-NextUpdateCheck -Config $cfg -AfterError
        Assert-That ($err -le (Get-Date).AddMinutes(61)) 'retry after an error within an hour'
        Assert-That ((Get-UpdateCheckHours -Config ([pscustomobject]@{ UpdateCheckHours = 0.2 })) -eq 1) 'interval clamped to >= 1 hour'
        Assert-That ((Get-UpdateCheckHours -Config ([pscustomobject]@{ UpdateCheckHours = 1000 })) -eq 168) 'interval clamped to <= 168 hours'
        Assert-That ((Get-UpdateCheckHours -Config ([pscustomobject]@{ UpdateCheckHours = 0 })) -eq 6) 'unset interval -> 6 hours'

        Write-Host 'Clock problems'
        $future = [pscustomobject]@{ LastCheckUtc = [datetime]::UtcNow.AddDays(30).ToString('o') }
        Set-Content -LiteralPath (Join-Path $script:UpdateStateDir 'update-state.json') -Value ($future | ConvertTo-Json) -Encoding ASCII
        Assert-That ((Get-NextUpdateCheck -Config $cfg) -le (Get-Date).AddMinutes(3)) 'a last check far in the future does not postpone checks'
        Remove-Item -LiteralPath (Join-Path $script:UpdateStateDir 'update-state.json') -Force

        Write-Host 'Next check time (clamped to one interval)'
        $now0 = Get-Date
        $cfg6 = [pscustomobject]@{ UpdateCheckHours = 6 }
        Set-TestState @{ LastCheckUtc = [datetime]::UtcNow.AddHours(-1).ToString('o') }
        $n1 = Get-NextUpdateCheck -Config $cfg6
        Assert-That ([Math]::Abs(($n1 - $now0.AddHours(5)).TotalMinutes) -lt 1) 'last check one hour ago -> next check in five hours (last + interval)'
        Set-TestState @{ LastCheckUtc = [datetime]::UtcNow.AddHours(2).ToString('o') }
        $n2 = Get-NextUpdateCheck -Config $cfg6
        Assert-That ([Math]::Abs(($n2 - $now0.AddHours(6)).TotalMinutes) -lt 1) 'last check up to one interval ahead -> capped at now + interval'
        Set-TestState @{ LastCheckUtc = [datetime]::UtcNow.AddDays(30).ToString('o') }
        $n3 = Get-NextUpdateCheck -Config $cfg6
        Assert-That ([Math]::Abs(($n3 - $now0.AddMinutes(2)).TotalMinutes) -lt 1) 'last check far ahead -> due now (two-minute settle time)'
        Remove-Item -LiteralPath (Join-Path $script:UpdateStateDir 'update-state.json') -Force

        Write-Host 'State file edge cases'
        $utf8 = New-Object Text.UTF8Encoding $false
        $statePath = Join-Path $script:UpdateStateDir 'update-state.json'
        [IO.File]::WriteAllText($statePath, '   ' + "`r`n", $utf8)
        $s = Get-UpdateState
        Assert-That (($s.LastCheckUtc -eq '') -and ($s.PendingTo -eq '') -and (-not $script:UpdateStateUnreadable)) 'a whitespace-only state file means defaults'
        [IO.File]::WriteAllText($statePath, '', $utf8)
        $s = Get-UpdateState
        Assert-That (($s.LastCheckUtc -eq '') -and (-not $script:UpdateStateUnreadable)) 'an empty state file means defaults'
        [IO.File]::WriteAllText($statePath, '{ bad json', $utf8)
        $next = Get-NextUpdateCheck -Config $cfg6
        Assert-That (($next -ge (Get-Date).AddMinutes(59)) -and ($next -le (Get-Date).AddMinutes(61))) 'an unreadable state file: the next check is one hour later, not two minutes'
        Remove-Item -LiteralPath $statePath -Force

        Write-Host 'Pending marker age'
        $script:Version = '1.0.0'
        $script:FeedTags = @('v9.22.0')
        New-FakeRelease -Tag 'v9.22.0' -VersionInside '9.22.0'
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.21.5'; PendingAttempts = 1; PendingSince = [datetime]::UtcNow.AddMinutes(-30).ToString('o') }
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'pending') 'a marker started 30 minutes ago still blocks a newer release'
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.21.5'; PendingAttempts = 1; PendingSince = [datetime]::UtcNow.AddHours(-25).ToString('o') }
        $r = Invoke-AutoUpdate -Config $null
        Assert-That ($r.Result -eq 'updated') 'a marker older than 24 hours no longer blocks the update'
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.21.6'; PendingAttempts = 1; PendingSince = '' }
        $r = Invoke-AutoUpdate -Config $null
        Assert-That (($r.Result -eq 'pending') -and -not [string]::IsNullOrEmpty((Get-UpdateState).PendingSince)) 'a marker from an older version gets a start time now and blocks'

        Write-Host 'Backups: temp folder, completion marker, pruning'
        $backupRoot = Join-Path $script:UpdateStateDir 'backup'
        Remove-Item -LiteralPath $backupRoot -Recurse -Force -ErrorAction SilentlyContinue
        Set-TestState
        $script:Version = '5.5.5'
        $dest = Backup-CurrentInstall
        Assert-That ((Test-BackupComplete -BackupDir $dest) -and ((Get-Content -LiteralPath (Join-Path $dest '.complete') -Raw).Trim() -eq '5.5.5')) 'backup goes to a .tmp folder, gets the .complete marker, then is renamed to the version'
        Assert-That (-not (Test-Path -LiteralPath (Join-Path $backupRoot '5.5.5.tmp'))) 'no .tmp folder is left behind'
        New-TestBackup -Path (Join-Path $backupRoot '5.6.0')
        $script:Version = '5.6.0'
        $redo = Backup-CurrentInstall
        Assert-That ((Test-BackupComplete -BackupDir $redo) -and -not ((Get-Content -LiteralPath (Join-Path $redo 'ProtonPortSync.ps1') -Raw) -match 'backup stub')) 'an incomplete backup of the same version is rebuilt from the running files'

        # Pruning keeps the three newest folders, plus the new one and the one the pending marker names
        Remove-Item -LiteralPath $backupRoot -Recurse -Force
        $oldest = Join-Path $backupRoot '1.0.0'
        New-TestBackup -Path $oldest -Complete
        (Get-Item -LiteralPath $oldest).LastWriteTime = (Get-Date).AddDays(-30)
        foreach ($n in 1..4) {
            $p = Join-Path $backupRoot "2.0.$n"
            New-TestBackup -Path $p -Complete
            (Get-Item -LiteralPath $p).LastWriteTime = (Get-Date).AddDays(-$n)
        }
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '5.7.0'; PendingAttempts = 1; PendingBackup = $oldest; PendingSince = [datetime]::UtcNow.ToString('o') }
        $script:Version = '5.7.0'
        $newDest = Backup-CurrentInstall
        $left = @(Get-ChildItem -LiteralPath $backupRoot -Directory | ForEach-Object { $_.Name } | Sort-Object)
        Assert-That ((Test-Path -LiteralPath $newDest) -and (Test-Path -LiteralPath $oldest)) 'pruning never removes the new backup or the one the pending marker points to'
        Assert-That (($left -join ',') -eq '1.0.0,2.0.1,2.0.2,5.7.0') "older backups are pruned, keeping the three newest ($($left -join ', '))"

        Write-Host 'Install refuses an incomplete backup'
        Set-TestState
        $script:Version = '1.0.0'
        New-FakeRelease -Tag 'v9.21.0' -VersionInside '9.21.0'
        $script:FeedTags = @('v9.21.0')
        $brokenBackup = Join-Path $tmp 'broken-backup'
        New-TestBackup -Path $brokenBackup
        function Backup-CurrentInstall { return $brokenBackup }
        $before = Get-DirHash $script:InstallDir
        $r = Invoke-AutoUpdate -Config $null
        Remove-Item Function:\Backup-CurrentInstall
        . (Join-Path $repoRoot 'ProtonPortSync.Updater.ps1')
        Assert-That (($r.Result -eq 'error') -and ($r.Message -match 'backup of the current version is incomplete')) 'an incomplete backup stops the install'
        Assert-That ((Get-UpdateState).PendingTo -eq '') 'no pending marker is written when the backup is incomplete'
        Assert-That ((Get-DirHash $script:InstallDir) -eq $before) 'install folder untouched when the backup is incomplete'

        Write-Host 'Launcher and service start'
        $savedSystemRoot = $env:SystemRoot
        $env:SystemRoot = $tmp
        try {
            $vbsPath = Join-Path $script:InstallDir 'ProtonPortSync.vbs'
            Set-Content -LiteralPath $vbsPath -Value 'Set sh = CreateObject("WScript.Shell")' -Encoding ASCII
            Update-LauncherIfOld
            $vb = [IO.File]::ReadAllBytes($vbsPath)
            Assert-That (($vb[0] -eq 0xFF) -and ($vb[1] -eq 0xFE)) 'an ASCII launcher from an older Setup is rewritten as UTF-16 with a byte-order mark (FF FE)'
            $vbText = [IO.File]::ReadAllText($vbsPath, [Text.Encoding]::Unicode)
            Assert-That (($vbText -match 'WScript\.Shell') -and ($vbText -match 'ProtonPortSync\.ps1')) 'the regenerated launcher runs ProtonPortSync.ps1 hidden'
            # No Get-FileHash here: SystemRoot is faked, and 5.1 cannot load its crypto provider then.
            $h1 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($vbsPath))
            Update-LauncherIfOld
            Assert-That ([Convert]::ToBase64String([IO.File]::ReadAllBytes($vbsPath)) -eq $h1) 'a launcher already in UTF-16 is left alone'

            $script:Launched = @()
            function Start-Process { [CmdletBinding()] param([string]$FilePath, $ArgumentList, [string]$WorkingDirectory, [string]$WindowStyle)
                $script:Launched += [pscustomobject]@{ File = $FilePath; Args = @($ArgumentList) } }
            [void](Start-ServiceRelaunch)
            Assert-That (($script:Launched[0].File -eq (Join-Path $tmp 'System32\wscript.exe')) -and ($script:Launched[0].Args[0] -match 'ProtonPortSync\.vbs')) 'with a launcher, the service starts through wscript.exe at its full path'
            Remove-Item -LiteralPath $vbsPath -Force
            [void](Start-ServiceRelaunch)
            Assert-That (($script:Launched[1].File -eq (Join-Path $tmp 'System32\WindowsPowerShell\v1.0\powershell.exe')) -and (@($script:Launched[1].Args) -contains '-File')) 'without a launcher, the service starts through powershell.exe at its full path'
            Remove-Item Function:\Start-Process
        }
        finally { $env:SystemRoot = $savedSystemRoot }

        Write-Host 'Restore failure keeps the marker'
        $script:Version = '9.30.0'
        $restoreBackup = Join-Path $tmp 'restore-backup'
        New-TestBackup -Path $restoreBackup -Complete
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.30.0'; PendingAttempts = 4; PendingBackup = $restoreBackup; PendingSince = [datetime]::UtcNow.ToString('o') }
        function Restore-UpdateBackup { param([string]$BackupDir) throw 'the disk is full' }
        $script:StartAttemptRegistered = $true   # this process has already counted its start
        $res = Resolve-PendingUpdate
        Remove-Item Function:\Restore-UpdateBackup
        . (Join-Path $repoRoot 'ProtonPortSync.Updater.ps1')
        $st = Get-UpdateState
        Assert-That (($res -eq 'none') -and ($st.PendingTo -eq '9.30.0') -and ($st.PendingBackup -eq $restoreBackup) -and $st.RestoreFailed) 'a failed restore keeps PendingTo and PendingBackup and sets RestoreFailed'
        Assert-That (-not (Reset-UpdateStartAttempts)) 'while a restore is outstanding the start count is not reset'
        $script:StartAttemptRegistered = $true
        $res2 = Resolve-PendingUpdate
        $st2 = Get-UpdateState
        Assert-That (($res2 -eq 'rollback') -and ($st2.PendingTo -eq '') -and (-not $st2.RestoreFailed)) 'the next start retries the restore and rolls back'

        Write-Host 'Probation counters'
        $script:Version = '9.40.0'
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.40.0'; PendingAttempts = 3; PendingSince = [datetime]::UtcNow.ToString('o') }
        Assert-That (Reset-UpdateStartAttempts) 'the engine can reset the start count of the version on probation'
        Assert-That ([int](Get-UpdateState).PendingAttempts -eq 1) 'the start count goes back to 1'
        $script:Version = '9.41.0'
        Assert-That (-not (Reset-UpdateStartAttempts)) 'a reset is refused when a different version is running'
        $script:Version = '9.40.0'
        Set-TestState @{ PendingFrom = '1.0.0'; PendingTo = '9.40.0'; PendingAttempts = 3; RestoreFailed = $true }
        Assert-That (-not (Reset-UpdateStartAttempts)) 'a reset is refused while a restore is outstanding'
        Set-TestState

        Write-Host 'Engine probation rules (checked in the engine source)'
        $engineText = [IO.File]::ReadAllText((Join-Path $repoRoot 'ProtonPortSync.ps1'))
        Assert-That ($engineText -match 'if \(\$script:Cycle\.State -eq ''in_sync''\) \{ \$script:SuccessfulCycles\+\+ \}') 'only cycles that ended in_sync count as successful'
        Assert-That ($engineText -match 'if \(\$script:Cycle\.State -ne ''error''\) \{ \$script:HealthyCycles\+\+ \}') 'only cycles without an error count as healthy'
        Assert-That ($engineText -match 'Reset-UpdateStartAttempts') 'the engine resets the start count after 10 minutes without an unhandled error'

        Write-Host 'Restart after a manual update'
        # Command lines use this test's real install folder. Only the background copy of THIS folder may be stopped.
        $ip = $script:InstallDir
        function Get-CimInstance { param($ClassName, $Filter) @(
            [pscustomobject]@{ ProcessId = 4101; CommandLine = "powershell.exe -NoProfile -File `"$ip\ProtonPortSync.ps1`"" },
            [pscustomobject]@{ ProcessId = 4102; CommandLine = "powershell.exe -File `"$ip\ProtonPortSync.ps1`" -SupportBundle" },
            [pscustomobject]@{ ProcessId = 4103; CommandLine = "powershell.exe -File `"$ip\ProtonPortSync.ps1`" -Update" },
            [pscustomobject]@{ ProcessId = 4104; CommandLine = "powershell.exe -File `"$ip\Uninstall-ProtonPortSync.ps1`"" },
            [pscustomobject]@{ ProcessId = 4105; CommandLine = "powershell.exe -File `"$ip-copy\ProtonPortSync.ps1`"" },
            [pscustomobject]@{ ProcessId = 4106; CommandLine = "powershell.exe -File `"$ip-old\ProtonPortSync.ps1`"" }) }
        function Stop-Process { [CmdletBinding()] param([int]$Id, [switch]$Force) $script:StoppedIds += $Id }
        function Start-Process { [CmdletBinding()] param([string]$FilePath, $ArgumentList, [string]$WorkingDirectory, [string]$WindowStyle)
            $script:Launched += [pscustomobject]@{ File = $FilePath; Args = @($ArgumentList) } }
        $script:StoppedIds = @()
        $script:Launched = @()
        $savedSystemRoot = $env:SystemRoot
        $env:SystemRoot = $tmp
        try {
            $restarted = Restart-RunningService
        }
        finally { $env:SystemRoot = $savedSystemRoot }
        Assert-That (($restarted -eq 1) -and (@($script:StoppedIds).Count -eq 1) -and ($script:StoppedIds[0] -eq 4101)) 'manual update stops only the background service (not -SupportBundle, -Update, the uninstaller or other copies)'
        Assert-That (-not ($script:StoppedIds -contains 4105) -and -not ($script:StoppedIds -contains 4106)) 'a copy in a similarly named folder (install-copy, install-old) is not stopped'
        Assert-That (@($script:Launched).Count -eq 1) 'the background service is started again once'
        Remove-Item Function:\Get-CimInstance, Function:\Stop-Process, Function:\Start-Process -ErrorAction SilentlyContinue

        Write-Host 'Superseding an unconfirmed update keeps the last confirmed rollback target'
        # Stand-ins with a version inside, so the files that run can be told apart.
        function Set-InstalledStub {
            param([string]$Version)
            Set-Content -LiteralPath (Join-Path $script:InstallDir 'ProtonPortSync.ps1') -Value "`$script:Version = '$Version'" -Encoding ASCII
            Set-Content -LiteralPath (Join-Path $script:InstallDir 'ProtonPortSync.Setup.ps1') -Value "# setup $Version" -Encoding ASCII
            $script:Version = $Version
        }
        function New-VersionedBackup {
            param([string]$Version, [string]$Path)
            New-Item -ItemType Directory -Path $Path -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $Path 'ProtonPortSync.ps1') -Value "`$script:Version = '$Version'" -Encoding ASCII
            Set-Content -LiteralPath (Join-Path $Path 'ProtonPortSync.Setup.ps1') -Value "# setup $Version" -Encoding ASCII
            Set-Content -LiteralPath (Join-Path $Path '.complete') -Value $Version -Encoding ASCII
        }
        function Set-PendingAge {
            param([double]$Hours)
            $st = Get-UpdateState
            $st.PendingSince = [datetime]::UtcNow.AddHours(-$Hours).ToString('o')
            Save-UpdateState $st
        }
        function Get-MainVersionLine { ([IO.File]::ReadAllText((Join-Path $script:InstallDir 'ProtonPortSync.ps1'))).Trim() }
        function Get-SetupLine { ([IO.File]::ReadAllText((Join-Path $script:InstallDir 'ProtonPortSync.Setup.ps1'))).Trim() }
        $supRoot = Join-Path $script:UpdateStateDir 'backup'
        $inflightDir = Get-InFlightBackupDir
        foreach ($t in @('v1.3.2', 'v1.3.3', 'v1.3.4')) { New-FakeRelease -Tag $t -VersionInside ($t.TrimStart('v')) }
        # Re-dot-sourcing the Updater (done below for the overrides) replaces the fake GitHub functions
        # with the real ones, so this section re-applies the fakes after every re-dot-source.
        $fakeGitHub = {
            function Get-UpdateWebText {
                param([string]$Uri)
                if ($Uri -like '*releases.atom') { return (Get-FeedText) }
                if ($Uri -like '*/releases/tags/*') { return ('{"tag_name":"' + (($Uri -split '/')[-1]) + '","draft":false,"prerelease":false}') }
                throw "unexpected URI $Uri"
            }
            function Save-UpdateFile {
                param([string]$Uri, [string]$OutFile)
                if ($Uri -notmatch '/archive/refs/tags/(v[0-9.]+)\.zip$') { throw "unexpected URI $Uri" }
                Copy-Item -LiteralPath (Join-Path $fixtures "$($Matches[1]).zip") -Destination $OutFile
            }
        }
        . $fakeGitHub

        Write-Host '  three-release chain: 1.3.1 confirmed, 1.3.2 and 1.3.3 superseded, 1.3.4 rolls back'
        Remove-Item -LiteralPath $supRoot -Recurse -Force -ErrorAction SilentlyContinue
        Set-TestState
        Set-InstalledStub '1.3.1'
        $script:FeedTags = @('v1.3.2')
        $r = Invoke-AutoUpdate -Config $null
        $confirmedBackup = (Get-UpdateState).PendingBackup
        Assert-That (($r.Result -eq 'updated') -and ((Get-UpdateState).PendingFrom -eq '1.3.1') -and (Test-BackupComplete -BackupDir $confirmedBackup)) '1.3.2 installed; 1.3.1 is the complete rollback target'
        Set-InstalledStub '1.3.2'
        Set-PendingAge 25
        $script:FeedTags = @('v1.3.3')
        $r = Invoke-AutoUpdate -Config $null
        $st = Get-UpdateState
        Assert-That (($r.Result -eq 'updated') -and ($st.PendingTo -eq '1.3.3') -and ($st.PendingFrom -eq '1.3.1') -and ($st.PendingBackup -eq $confirmedBackup)) '1.3.3 supersedes the unconfirmed 1.3.2; the target stays 1.3.1'
        Assert-That ((-not (Test-Path -LiteralPath (Join-Path $supRoot '1.3.2'))) -and (-not (Test-Path -LiteralPath $inflightDir))) 'no backup of the unconfirmed 1.3.2 is kept as a target, and the temporary copy is removed'
        Assert-That (([int]$st.PendingAttempts -eq 0) -and ((Get-PendingSince -State $st) -gt [datetime]::UtcNow.AddMinutes(-5))) 'attempts are reset and PendingSince is the new install time'
        Assert-That ($st.SkipVersions.Count -eq 0) 'the superseded 1.3.2 is not skip-listed'
        Set-InstalledStub '1.3.3'
        Set-PendingAge 25
        $script:FeedTags = @('v1.3.4')
        $r = Invoke-AutoUpdate -Config $null
        $st = Get-UpdateState
        Assert-That (($r.Result -eq 'updated') -and ($st.PendingTo -eq '1.3.4') -and ($st.PendingFrom -eq '1.3.1') -and ($st.PendingBackup -eq $confirmedBackup)) '1.3.4 supersedes 1.3.3 as well; the target is still 1.3.1'
        $script:Version = '1.3.4'
        $st.PendingAttempts = 3
        Save-UpdateState $st
        $script:StartAttemptRegistered = $false
        $res = Resolve-PendingUpdate
        Assert-That (($res -eq 'rollback') -and ((Get-MainVersionLine) -match "Version = '1\.3\.1'") -and ((Get-SetupLine) -eq '# setup 1.3.1')) 'the fourth start rolls back to the confirmed 1.3.1 files, not to 1.3.3'
        $st = Get-UpdateState
        Assert-That (($st.SkipVersions -contains 'v1.3.4') -and -not ($st.SkipVersions -contains 'v1.3.2') -and -not ($st.SkipVersions -contains 'v1.3.3') -and ($st.PendingTo -eq '')) 'only the failed 1.3.4 is skip-listed; the superseded versions are not'

        Write-Host '  copy failure while superseding'
        Remove-Item -LiteralPath $supRoot -Recurse -Force -ErrorAction SilentlyContinue
        New-VersionedBackup -Version '1.3.1' -Path (Join-Path $supRoot '1.3.1')
        $confirmedBackup = Join-Path $supRoot '1.3.1'
        function Set-Probation {
            Set-InstalledStub '1.3.2'
            Set-TestState @{ PendingFrom = '1.3.1'; PendingTo = '1.3.2'; PendingAttempts = 2; PendingBackup = $confirmedBackup
                             PendingSince = [datetime]::UtcNow.AddHours(-25).ToString('o') }
        }
        Set-Probation
        $sinceBefore = (Get-UpdateState).PendingSince
        $script:FeedTags = @('v1.3.3')
        function Copy-StagedFiles { param([string]$StageDir)
            # Half of the copy happens, then it fails.
            Set-Content -LiteralPath (Join-Path $script:InstallDir 'ProtonPortSync.Setup.ps1') -Value '# half copied 1.3.3' -Encoding ASCII
            throw 'disk full' }
        $r = Invoke-AutoUpdate -Config $null
        Remove-Item Function:\Copy-StagedFiles
        . (Join-Path $repoRoot 'ProtonPortSync.Updater.ps1')
        . $fakeGitHub
        $st = Get-UpdateState
        Assert-That (($r.Result -eq 'error') -and ($r.Message -match 'could not replace the files')) "the copy failure is reported ($($r.Message))"
        Assert-That (((Get-MainVersionLine) -match "Version = '1\.3\.2'") -and ((Get-SetupLine) -eq '# setup 1.3.2')) 'the running 1.3.2 files are restored, including the half-copied helper'
        Assert-That (($st.PendingFrom -eq '1.3.1') -and ($st.PendingTo -eq '1.3.2') -and ($st.PendingBackup -eq $confirmedBackup) -and ([int]$st.PendingAttempts -eq 2) -and ($st.PendingSince -eq $sinceBefore) -and (-not $st.RestoreFailed)) 'the marker goes back to the confirmed target, with its counters, and the running version is still on probation'
        Assert-That (-not (Test-Path -LiteralPath $inflightDir)) 'the temporary copy is removed after the restore'

        Write-Host '  copy failure and a failed restore of the running files'
        Set-Probation
        $script:FeedTags = @('v1.3.3')
        function Copy-StagedFiles { param([string]$StageDir) throw 'disk full' }
        function Restore-UpdateBackup { param([string]$BackupDir) throw 'the disk is full' }
        $r = Invoke-AutoUpdate -Config $null
        Remove-Item Function:\Copy-StagedFiles, Function:\Restore-UpdateBackup
        . (Join-Path $repoRoot 'ProtonPortSync.Updater.ps1')
        . $fakeGitHub
        $st = Get-UpdateState
        Assert-That (($st.PendingTo -eq '1.3.2') -and ($st.PendingBackup -eq $confirmedBackup) -and $st.RestoreFailed) 'a failed restore keeps the marker, its confirmed backup and RestoreFailed'
        $r = Invoke-AutoUpdate -Config $null
        Assert-That (($r.Result -eq 'error') -and ($r.Message -match 'rollback has not finished')) 'while RestoreFailed is set, no newer release is installed over the mixed files'
        Assert-That ((Get-MainVersionLine) -match "Version = '1\.3\.2'") 'nothing was written by the refused install'
        $script:Version = '1.3.2'
        Confirm-UpdateHealthy
        Assert-That ((Get-UpdateState).RestoreFailed -and ((Get-UpdateState).PendingTo -eq '1.3.2')) 'a healthy start does not confirm mixed files while the restore is outstanding'
        Set-TestState

        Write-Host '  missing confirmed backup falls back to the running version'
        Remove-Item -LiteralPath $supRoot -Recurse -Force -ErrorAction SilentlyContinue
        Set-Probation
        Remove-Item -LiteralPath $confirmedBackup -Recurse -Force -ErrorAction SilentlyContinue
        $script:FeedTags = @('v1.3.3')
        $script:LogLines = @()
        $r = Invoke-AutoUpdate -Config $null
        $st = Get-UpdateState
        Assert-That (($r.Result -eq 'updated') -and ($st.PendingFrom -eq '1.3.2') -and ($st.PendingBackup -eq (Join-Path $supRoot '1.3.2')) -and (Test-BackupComplete -BackupDir $st.PendingBackup)) 'with no complete backup of 1.3.1, the running 1.3.2 is backed up and becomes the rollback target'
        Assert-That (@($script:LogLines | Where-Object { $_ -match '^WARN .*missing or incomplete' }).Count -eq 1) 'the fallback is logged as a warning'

        Write-Host '  pruning keeps the confirmed backup while superseding'
        Remove-Item -LiteralPath $supRoot -Recurse -Force -ErrorAction SilentlyContinue
        New-VersionedBackup -Version '1.3.1' -Path (Join-Path $supRoot '1.3.1')
        (Get-Item -LiteralPath (Join-Path $supRoot '1.3.1')).LastWriteTime = (Get-Date).AddDays(-30)
        foreach ($n in 1..4) {
            $p = Join-Path $supRoot "1.2.$n"
            New-VersionedBackup -Version "1.2.$n" -Path $p
            (Get-Item -LiteralPath $p).LastWriteTime = (Get-Date).AddDays(-$n)
        }
        $confirmedBackup = Join-Path $supRoot '1.3.1'
        Set-Probation
        $script:FeedTags = @('v1.3.3')
        $r = Invoke-AutoUpdate -Config $null
        $left = @(Get-ChildItem -LiteralPath $supRoot -Directory | ForEach-Object { $_.Name } | Sort-Object)
        Assert-That (($r.Result -eq 'updated') -and ($left -contains '1.3.1')) "the oldest, confirmed backup survives pruning ($($left -join ', '))"
        Assert-That (($left -join ',') -eq '1.2.1,1.2.2,1.2.3,1.3.1') 'the three newest other backups are kept, and the confirmed one on top of them'
        Remove-Item -LiteralPath $supRoot -Recurse -Force -ErrorAction SilentlyContinue
        Set-TestState
    }
    else {
        Write-Host 'LIVE: real GitHub'
        # The Updater's own calls send no credentials. In CI, GITHUB_TOKEN is set and the REST and
        # feed calls send it (higher rate limit). The token is never printed.
        function Get-UpdateWebText {
            param([string]$Uri)
            Initialize-UpdateTls
            $headers = @{ 'User-Agent' = "ProtonPortSync/$script:Version" }
            if ($env:GITHUB_TOKEN -and (($Uri -like "$script:UpdateApiBase/*") -or ($Uri -like '*releases.atom'))) {
                $headers['Authorization'] = "Bearer $env:GITHUB_TOKEN"
            }
            $resp = Invoke-WebRequest -Uri $Uri -UseBasicParsing -TimeoutSec 20 -Headers $headers
            if ($resp.Content -is [byte[]]) { return [Text.Encoding]::UTF8.GetString($resp.Content) }
            return [string]$resp.Content
        }
        $script:Version = '0.0.1'
        $latest = Get-LatestRelease
        Assert-That ($null -ne $latest) 'a release is found on GitHub'
        Assert-That ($latest.Tag -match '^v\d+\.\d+\.\d+$') "latest tag looks right ($($latest.Tag))"
        Assert-That ($latest.Version -ge [version]'1.1.1') 'latest is at least 1.1.1'
        $feed = Select-LatestFromFeed -FeedText (Get-UpdateWebText -Uri "$script:UpdateWebBase/$script:UpdateRepo/releases.atom")
        Assert-That ($null -ne $feed) 'the Atom feed parses and yields a release'
        $api = Select-LatestFromApi -Json (Get-UpdateWebText -Uri "$script:UpdateApiBase/repos/$script:UpdateRepo/releases?per_page=30")
        Assert-That (($null -eq $api) -or ($api.Tag -eq $feed.Tag)) 'feed and API agree on the latest release'

        $work = Join-Path $tmp 'live'; $stage = Join-Path $work 'stage'
        New-Item -ItemType Directory -Path $stage -Force | Out-Null
        Save-UpdateFile -Uri "$script:UpdateWebBase/$script:UpdateRepo/archive/refs/tags/$($latest.Tag).zip" -OutFile (Join-Path $work 'r.zip')
        Expand-UpdateArchive -Zip (Join-Path $work 'r.zip') -StageDir $stage
        Assert-That ((Test-Path (Join-Path $stage 'ProtonPortSync.ps1'))) 'real archive extracts the main script'
        $problem = Test-StagedUpdate -StageDir $stage -ExpectedVersion $latest.Version
        Assert-That ($null -eq $problem) "real release passes validation ($problem)"
    }
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
Write-Host ("{0} passed, {1} failed" -f $script:pass, $script:fail)
if ($script:fail -gt 0) { exit 1 }
