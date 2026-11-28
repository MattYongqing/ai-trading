@echo off
REM Double-click to turn on automatic updates (and rebuild the bot now).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-autoupdate.ps1"
echo.
pause
