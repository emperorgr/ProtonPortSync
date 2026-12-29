@echo off
title ProtonPortSync status
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0ProtonPortSync.ps1" -Status
echo.
pause
