@echo off
rem ===================================================================
rem  MiniCPM-OCR + Jev  -  Stop / Clean / Uninstall
rem
rem  [1] stop services only      - keeps every file
rem  [2] clean runtime artifacts - logs / outputs / pid file
rem  [3] full uninstall          - deletes this whole folder
rem
rem  Everything this package writes lives inside this folder, including
rem  pip's wheel cache (.\_pipcache, removed after setup), so a full
rem  uninstall really is "delete the folder".
rem
rem  Safety: refuses to run outside an installed package (so it cannot hit
rem  the source repo or a random folder), and full uninstall requires the
rem  word DELETE to be typed.
rem ===================================================================
setlocal
chcp 65001 >nul
title MiniCPM-OCR - Stop / Clean / Uninstall
cd /d "%~dp0"

echo.
echo   ================================================================
echo     MiniCPM-OCR + Jev   Stop / Clean / Uninstall
echo   ================================================================
echo.
echo   Folder: %CD%
echo.

if not exist "launcher.py" goto notpkg
if not exist "app\server.py" goto notpkg
if not exist "runtime\python.exe" if not exist "models" if not exist "llamacpp" goto notpkg

rem extra guard: refuse to run at a drive root such as "E:\"
if /i "%~dp0"=="%~d0\" goto notpkg

echo   [1] Stop running services only   (keep all files)
echo   [2] Clean runtime artifacts      (logs / outputs / pids)
echo   [3] Full uninstall               (delete this whole folder)
echo   [0] Exit
echo.
set "CH="
set /p "CH=  Choose 0-3: "
if "%CH%"=="1" goto stop
if "%CH%"=="2" goto clean
if "%CH%"=="3" goto full
if "%CH%"=="0" exit /b 0
goto bad

rem ---------------------------------------------------------------- stop
:stop
echo.
call :graceful
call :killpids
echo.
echo   Services stopped.
echo.
echo   Note: Ctrl+C in the launcher window, or just closing that window,
echo   also stops everything - all child processes share one Job Object,
echo   so nothing keeps running in the background either way.
echo.
pause
exit /b 0

rem --------------------------------------------------------------- clean
:clean
echo.
if not exist "logs\pids.json" goto clean_files
echo   A running instance was found - stopping it first (logs are in use).
call :graceful
call :killpids
echo.
:clean_files
if exist "logs"      rd /s /q "logs"
if exist "outputs"   rd /s /q "outputs"
if exist "_pipcache" rd /s /q "_pipcache"
if exist "_python_embed.zip" del /q "_python_embed.zip" 2>nul
if exist "_llama.zip"        del /q "_llama.zip" 2>nul
if exist "_cudart.zip"       del /q "_cudart.zip" 2>nul
if exist "_get-pip.py"       del /q "_get-pip.py" 2>nul
if exist "app" for /d /r "%~dp0app" %%d in (__pycache__) do @if exist "%%d" rd /s /q "%%d" 2>nul
echo   Removed logs, outputs, pip cache and temporary download files.
echo   Models and engine are untouched.
echo.
pause
exit /b 0

rem ---------------------------------------------------------------- full
:full
echo.
echo   WARNING
echo   This deletes the WHOLE folder, including models and engine:
echo     %CD%
echo   Anything exported into outputs\ is deleted too, and it does NOT
echo   go to the Recycle Bin.
echo.
set "OK="
set /p "OK=  Type DELETE to confirm, anything else to cancel: "
if /i not "%OK%"=="DELETE" goto cancel
echo.
call :graceful
call :killpids

echo   Removing folder ...
rem  This .bat cannot delete the folder it is running from (cmd keeps the
rem  file open), so write a tiny deleter into %TEMP% and start it there:
rem  it waits for this window to close, then removes the folder.
set "DEL=%TEMP%\_minicpm_uninstall.bat"
> "%DEL%" echo @echo off
>>"%DEL%" echo cd /d "%%TEMP%%"
>>"%DEL%" echo ping -n 3 127.0.0.1 ^>nul 2^>nul
>>"%DEL%" echo rd /s /q "%~dp0."
>>"%DEL%" echo if exist "%~dp0." rd /s /q "%~dp0." ^>nul 2^>nul
>>"%DEL%" echo if exist "%~dp0." echo [WARN] something still holds a file there
>>"%DEL%" echo (goto^) 2^>nul ^& del /q "%%~f0" 2^>nul
start "" /min "%DEL%"

echo.
echo   Done. This window can be closed; the folder disappears in about
echo   two seconds (a minimized window finishes the job).
echo.
exit /b 0

rem ------------------------------------------------------------ handlers
:notpkg
echo   [ERROR] This folder does not look like an installed package.
echo           Expected launcher.py + app\server.py + (runtime or models
echo           or llamacpp). Nothing was changed.
echo.
pause
exit /b 1

:bad
echo   Invalid choice. Nothing was changed.
echo.
pause
exit /b 1

:cancel
echo   Cancelled. Nothing was changed.
echo.
pause
exit /b 0

rem ------------------------------------------------------- helper: stop
:graceful
echo   Asking the running instance to shut down ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "foreach($p in 18999..18993){ try{ $r=Invoke-RestMethod -Uri ('http://127.0.0.1:'+$p+'/shutdown') -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 2; if($r.ok){ Write-Host ('  stopped gracefully via control port '+$p); exit 0 } }catch{} }; exit 1" 2>nul
if errorlevel 1 echo   (no running instance answered - will use pids.json)
exit /b 0

:killpids
if not exist "logs\pids.json" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command "$j=Get-Content 'logs\pids.json' -Raw | ConvertFrom-Json; foreach($k in @('demo','jev','ocr','launcher')){ $i=$j.$k; if($i){ & taskkill /T /F /PID $i 2>$null | Out-Null } }" 2>nul
if exist "logs\pids.json" del /q "logs\pids.json" 2>nul
exit /b 0
