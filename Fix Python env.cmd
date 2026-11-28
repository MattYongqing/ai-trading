@echo off
REM Double-click to rebuild the bot's Python environment (.venv) from scratch.
REM Safe to run anytime. The bots running in Docker are not affected.
cd /d "%~dp0"
echo Removing the old .venv...
if exist .venv rmdir /s /q .venv
where uv >nul 2>nul
if %errorlevel%==0 (
  echo Building .venv with uv ^(downloads Python 3.11 if needed^)...
  uv venv .venv --python 3.11 --seed || goto :fail
  uv pip install --python .venv\Scripts\python.exe -r requirements.txt || goto :fail
  goto :ok
)
echo uv not found; trying the Windows Python launcher...
where py >nul 2>nul
if %errorlevel%==0 (
  py -3.11 -m venv .venv || py -3 -m venv .venv
) else (
  python -m venv .venv
)
if not exist .venv\Scripts\python.exe goto :nopython
.venv\Scripts\python.exe -m pip --version >nul 2>nul || .venv\Scripts\python.exe -m ensurepip --upgrade >nul
.venv\Scripts\python.exe -m pip install -q --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.txt || goto :fail
:ok
echo.
.venv\Scripts\python.exe -c "import sys, pandas, alpaca, fastapi; print('Python environment OK - Python', sys.version.split()[0])" || goto :fail
echo To use it in PowerShell:  .\.venv\Scripts\Activate.ps1
pause
exit /b 0
:nopython
echo.
echo No working Python found. Install it with:   winget install Python.Python.3.11
echo then close this window and double-click this file again.
pause
exit /b 1
:fail
echo.
echo Something failed above. Copy the message and send it to Claude.
pause
exit /b 1
