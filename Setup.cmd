@echo off
title ProtonPortSync setup
echo.
echo  ProtonPortSync - one-time setup
echo  ================================
echo  You will be asked for your qBittorrent WebUI password.
echo  It is stored encrypted (Windows DPAPI, this user account only).
echo.
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0ProtonPortSync.Setup.ps1" -RegisterStartup
echo.
pause
