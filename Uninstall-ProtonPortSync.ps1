#Requires -Version 5.1
<#
.SYNOPSIS
    Stops ProtonPortSync and removes its logon task and launcher.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'SilentlyContinue'

Unregister-ScheduledTask -TaskName 'ProtonPortSync' -Confirm:$false
Write-Host 'Removed scheduled task (if it existed).'

# Kill any running background instance started from this folder.
$root = $PSScriptRoot
# The folder followed by a separator, so D:\Apps\PPS does not match D:\Apps\PPS-old\...
$rootPrefix = if ($root) { $root.TrimEnd('\') + '\' } else { '' }
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object {
        $cl = [string]$_.CommandLine
        $rootPrefix -and $cl.IndexOf($rootPrefix, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $cl.IndexOf('ProtonPortSync.ps1', [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $cl.IndexOf('Uninstall-ProtonPortSync', [StringComparison]::OrdinalIgnoreCase) -lt 0 -and
            $cl.IndexOf('ProtonPortSync.Setup', [StringComparison]::OrdinalIgnoreCase) -lt 0
    } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force
        Write-Host "Stopped PID $($_.ProcessId)"
    }

$launcher = Join-Path $PSScriptRoot 'ProtonPortSync.vbs'
if (Test-Path -LiteralPath $launcher) { Remove-Item -LiteralPath $launcher -Force }

Write-Host 'Done. Configuration in %LOCALAPPDATA%\ProtonPortSync was left untouched.'
