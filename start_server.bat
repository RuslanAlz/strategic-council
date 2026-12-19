@echo off
setlocal
cd /d "%~dp0"
title Strategic Council Server

echo ========================================================
echo        Strategic Council - FastAPI Server
echo ========================================================
echo.
echo Checking port 8000 ...
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :8000 ^| findstr LISTENING') do (
    echo [Port 8000] Terminating previous process PID %%a...
    taskkill /F /PID %%a >nul 2>&1
)

echo Starting server on http://127.0.0.1:8000 ...
echo Press Ctrl + C to stop the server.
echo.

".venv\Scripts\python.exe" -m uvicorn backend.app:app --host 127.0.0.1 --port 8000 --reload

echo.
echo Server stopped.
pause
