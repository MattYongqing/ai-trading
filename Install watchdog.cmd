@echo off
REM Install the watchdog now (it also installs itself on the next update).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-watchdog.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0watchdog.ps1"
echo Watchdog checked. Log: state\watchdog.log
pause
