@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\serve.py %*
) else (
    python scripts\serve.py %*
)
if errorlevel 1 pause
