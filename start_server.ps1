# Запуск сервера через PowerShell
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "       Strategic Council - FastAPI Server" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "Starting server on http://127.0.0.1:8000 ..." -ForegroundColor Green
Write-Host "Press Ctrl + C to stop the server." -ForegroundColor Yellow
Write-Host ""

& ".\.venv\Scripts\python.exe" -m uvicorn backend.app:app --host 127.0.0.1 --port 8000 --reload
