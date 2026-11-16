@echo off
chcp 65001 >nul
title MiniCPM-OCR + Jev All-in-One
cd /d "%~dp0"
set PYTHONUNBUFFERED=1
echo.
echo   ==============================================
echo     MiniCPM-OCR + Jev  One-Click Launcher
echo     First start: loading models, wait 20-60s
echo     Keep this window OPEN - closing it stops all services
echo   ==============================================
echo.
if not exist "runtime\python.exe" goto nosetup
if not exist "llamacpp\llama-server.exe" goto nosetup
if not exist "models\*.gguf" goto nosetup
runtime\python.exe launcher.py
echo.
echo Exited.
pause
exit /b 0

:nosetup
echo   [ERROR] Package is not set up yet.
echo.
echo   Missing components: runtime / engine / models
echo.
echo   Run the one-time setup first: double-click install.bat
echo   (no Python needed - it downloads a portable one).
echo.
echo   When it finishes, double-click this file again.
echo.
pause
exit /b 1
