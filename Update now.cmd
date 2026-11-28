@echo off
REM Rebuild and restart the bot + dashboards now (pulls latest code from GitHub first).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" -Force
echo.
echo Done. Open http://localhost:8088 (paper) or http://localhost:8089 (Robinhood) - All accounts tab.
pause
