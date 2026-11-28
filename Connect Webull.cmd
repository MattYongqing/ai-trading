@echo off
REM Double-click to connect Webull (VIEW-ONLY) so your Webull holdings show on the dashboard.
REM On Webull's authorization page, tick your account and the read-only capabilities.
REM You don't need to grant trading: the bot never places Webull orders.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Creating Python environment...
  python -m venv .venv
)
echo Installing/updating packages...
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
echo.
echo Signing in to Webull in your browser...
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
echo Webull sign-in did not complete. Check the message above and try again.
pause
exit /b 1
