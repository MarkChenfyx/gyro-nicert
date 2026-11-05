@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\dev.py --no-reload %*
) else (
    python scripts\dev.py --no-reload %*
)
if errorlevel 1 pause
