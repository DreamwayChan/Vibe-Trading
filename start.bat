@echo off
setlocal
chcp 65001 >nul
title Vibe-Trading Launcher

echo [Vibe-Trading] Starting backend (127.0.0.1:8899) and frontend (127.0.0.1:5899)...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\dev.ps1" up -OpenBrowser
if errorlevel 1 (
    echo.
    echo [ERROR] Startup failed. Check .vibe-dev\logs\backend.log and frontend.log.
    pause
    exit /b 1
)

echo.
echo [OK] Services are running in the background. This window will close in 3 seconds...
timeout /t 3 >nul
exit /b 0
