@echo off
REM Gives the dashboards a private HTTPS address on your Tailscale network, so they can be
REM installed as apps on your phone. Only devices signed in to YOUR Tailscale can reach it.
REM Needs: Tailscale installed and signed in on this PC, and "HTTPS Certificates" turned on in
REM the Tailscale admin console (DNS page). Run once; it stays on after reboots.
where tailscale >nul 2>nul || (echo Tailscale isn't installed on this PC: https://tailscale.com/download/windows & pause & exit /b 1)
tailscale serve --bg --https=443 http://127.0.0.1:8088
tailscale serve --bg --https=8443 http://127.0.0.1:8089
tailscale serve --bg --https=10000 http://127.0.0.1:8090
echo.
tailscale serve status
echo.
echo On your phone (with Tailscale on), open the https://....ts.net address above in Chrome,
echo sign in, then tap "Install app" (or Chrome menu ^> Add to Home screen ^> Install).
echo   Paper = https://NAME.ts.net   Robinhood = :8443   Webull = :10000
pause
