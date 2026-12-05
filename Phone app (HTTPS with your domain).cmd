@echo off
REM Private HTTPS for the dashboards on your own domain (https://paper.home.hoodinstall.com etc.).
REM Caddy + Pi-hole + Tailscale: nothing is opened to the internet. Replaces "Phone app (Tailscale HTTPS).cmd".
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0https-setup.ps1"
echo.
pause
