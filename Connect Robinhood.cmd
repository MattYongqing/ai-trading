@echo off
REM Double-click to connect your Robinhood Agentic account (opens a browser sign-in).
REM The bot starts in SHADOW mode: it plans trades and has Robinhood simulate them, but places nothing.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Creating Python environment...
  python -m venv .venv
)
echo Installing/updating packages...
.venv\Scripts\python.exe -m pip --version >nul 2>nul || .venv\Scripts\python.exe -m ensurepip --upgrade >nul
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if not exist config.robinhood.yaml copy config.robinhood.example.yaml config.robinhood.yaml >nul
echo.
echo Signing in to Robinhood in your browser...
.venv\Scripts\python.exe -m trader --config config.robinhood.yaml robinhood login
if errorlevel 1 goto :fail
echo.
.venv\Scripts\python.exe -m trader --config config.robinhood.yaml robinhood check
echo.
echo Starting the Robinhood bot and dashboard (shadow mode)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" -Force
echo.
echo Done. Robinhood dashboard: http://localhost:8089
pause
exit /b 0
:fail
echo.
echo Robinhood sign-in did not complete. Check the message above and try again.
pause
exit /b 1
