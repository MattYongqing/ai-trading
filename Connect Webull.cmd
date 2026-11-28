@echo off
REM Double-click to connect Webull (VIEW-ONLY) so your Webull holdings show on the dashboard.
REM For the Webull bot's test-money sandbox, use "Connect Webull sandbox.cmd" instead.
REM First put WEBULL_APP_KEY and WEBULL_APP_SECRET in .env (see README, "All accounts tab").
REM The bot loads only Webull's account tools and never places Webull orders.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Creating Python environment...
  python -m venv .venv
)
echo Installing/updating packages...
.venv\Scripts\python.exe -m pip --version >nul 2>nul || .venv\Scripts\python.exe -m ensurepip --upgrade >nul
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
echo.
echo Connecting to Webull. If 2FA is on, approve the request in the Webull app on your phone...
.venv\Scripts\python.exe -m trader webull login
if errorlevel 1 goto :fail
echo.
.venv\Scripts\python.exe -m trader webull check
echo.
echo Done. Open the dashboard's "All accounts" tab (http://localhost:8088 or :8089) and press Refresh.
pause
exit /b 0
:fail
echo.
echo Webull connection did not complete. Check the message above and try again.
pause
exit /b 1
