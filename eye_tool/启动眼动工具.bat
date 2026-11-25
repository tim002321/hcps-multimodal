@echo off
rem Eye analysis tool launcher.
rem Priority: .venv (portable install) > project venv > python on PATH.
cd /d "%~dp0"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0..\shifeiyuantwo\Scripts\python.exe" set "PY=%~dp0..\shifeiyuantwo\Scripts\python.exe"
if not defined PY set "PY=python"
echo [eye_tool] python: %PY%
"%PY%" run_gui.py %*
if errorlevel 1 pause
