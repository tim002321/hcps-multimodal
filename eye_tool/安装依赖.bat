@echo off
rem One-click install: create .venv and pip install requirements.
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [X] Python not found in PATH.
  echo     Install Python 3.10 or 3.11 ^(64-bit^) first, tick "Add python.exe to PATH".
  echo     https://www.python.org/downloads/windows/
  pause
  exit /b 1
)
echo [1/3] Creating .venv ...
python -m venv .venv
if errorlevel 1 ( echo [X] venv creation failed. & pause & exit /b 1 )
echo [2/3] Upgrading pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
echo [3/3] Installing dependencies (several minutes) ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 ( echo [X] pip install failed. Check network / proxy. & pause & exit /b 1 )
echo.
echo Done. Now double-click the launcher (start-eye-tool / the .bat next to this file).
pause
