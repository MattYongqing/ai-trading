@echo off
REM Double-click to connect the Webull SANDBOX (test money) for the Webull bot.
REM First put WEBULL_SANDBOX_APP_KEY and WEBULL_SANDBOX_APP_SECRET in .env (see README, "Webull bot").
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Creating Python environment...
  python -m venv .venv
)
echo Installing/updating packages...
.venv\Scripts\python.exe -m pip --version >nul 2>nul || .venv\Scripts\python.exe -m ensurepip --upgrade >nul
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
echo.
echo Connecting to the Webull sandbox...
.venv\Scripts\python.exe -m trader webull login --sandbox
if errorlevel 1 goto :fail
echo.
if not exist config.webull.yaml copy config.webull.example.yaml config.webull.yaml >nul
.venv\Scripts\python.exe -m trader --config config.webull.yaml webull bot
echo.
echo Done. Run "Update now.cmd" to start the Webull bot; its dashboard is http://localhost:8090
pause
exit /b 0
:fail
echo.
echo Webull connection did not complete. Check the message above and try again.
pause
exit /b 1
