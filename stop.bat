@echo off
setlocal
chcp 65001 >nul
title Vibe-Trading Stopper

echo [Vibe-Trading] Stopping frontend and backend background services...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\dev.ps1" stop
if errorlevel 1 (
    echo.
    echo [WARN] Stop command reported an error.
    pause
    exit /b 1
)

echo.
echo [OK] All Vibe-Trading local services stopped. Closing in 2 seconds...
timeout /t 2 >nul
exit /b 0
