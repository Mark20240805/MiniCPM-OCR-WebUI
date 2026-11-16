@echo off
setlocal
chcp 65001 >nul
title MiniCPM-OCR - Installer
cd /d "%~dp0"

echo.
echo   ==================================================
echo     MiniCPM-OCR + Jev  -  Installer
echo.
echo     No Python needed. This will:
echo       1) download portable Python 3.12.10
echo       2) install required Python packages
echo       3) download models + llama.cpp engine
echo.
echo     Disk space needed: about 8 GB (10 GB for F16 preset).
echo     Internet: required for this one-time setup.
echo   ==================================================
echo.

set "PYVER=3.12.10"
set "ZIP=_python_embed.zip"
set "SHA=4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3"
set "RT=runtime"

if exist "%RT%\python.exe" goto havepy

echo   [1/3] Downloading portable Python %PYVER% ...
set "U1=https://mirrors.huaweicloud.com/python/%PYVER%/python-%PYVER%-embed-amd64.zip"
set "U2=https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-embed-amd64.zip"

where curl >nul 2>&1
if errorlevel 1 goto psdownload

curl -L --fail --retry 3 --connect-timeout 20 -o "%ZIP%" "%U1%"
if not errorlevel 1 goto checkzip
if exist "%ZIP%" del /q "%ZIP%"
echo   Mirror failed, trying python.org ...
curl -L --fail --retry 3 --connect-timeout 20 -o "%ZIP%" "%U2%"
if errorlevel 1 goto dlfail
goto checkzip

:psdownload
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri '%U1%' -OutFile '%ZIP%' } catch { Invoke-WebRequest -Uri '%U2%' -OutFile '%ZIP%' }"

:checkzip
if not exist "%ZIP%" goto dlfail

echo   Verifying SHA256 ...
set "ACT="
for /f "usebackq delims=" %%H in (`powershell -NoProfile -Command "(Get-FileHash -LiteralPath '%ZIP%' -Algorithm SHA256).Hash" 2^>nul`) do set "ACT=%%H"
if /i not "%ACT%"=="%SHA%" goto badhash

echo   Extracting ...
powershell -NoProfile -Command "Expand-Archive -LiteralPath '%ZIP%' -DestinationPath '%RT%' -Force"
if not exist "%RT%\python.exe" goto exfail
del /q "%ZIP%" 2>nul
echo   Portable Python ready.

:havepy
echo.
echo   [2/3] Installing packages and downloading components ...
echo         Models are large - this can take 10-40 minutes.
echo.
"%RT%\python.exe" setup_download.py %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto setupfail

echo.
echo   [3/3] All done.
echo.
echo   Now double-click the launcher .bat in this folder
echo   (the other .bat file, whose name is in Chinese).
echo   A browser window will open automatically.
echo.
pause
exit /b 0

:dlfail
echo.
echo   [ERROR] Could not download portable Python.
echo   Check your network or proxy, then run this file again.
echo.
pause
exit /b 1

:badhash
echo.
echo   [ERROR] SHA256 mismatch: the downloaded file is corrupted or tampered.
echo   Delete _python_embed.zip and run this file again.
echo.
pause
exit /b 1

:exfail
echo.
echo   [ERROR] Could not extract portable Python.
echo   Delete the runtime folder and run this file again.
echo.
pause
exit /b 1

:setupfail
echo.
echo   [ERROR] Setup did not finish (exit code %RC%).
echo   Just run this file again - finished steps are kept.
echo.
pause
exit /b 1
