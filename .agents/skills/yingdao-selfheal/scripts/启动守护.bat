@echo off
setlocal
chcp 65001 >nul
title ShadowBot RPA Guard - DO NOT CLOSE THIS WINDOW

rem Use the batch file's own directory, never a hard-coded user path.
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PY=python"
where python >nul 2>&1
if errorlevel 1 (
    echo Python 3.11 was not found in PATH. Install Python and retry.
    pause
    exit /b 1
)

color 0A
cls

%PY% banner.py start

netstat -ano | findstr ":8793" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    %PY% banner.py busy
    pause
    exit /b
)

echo --- live log below ---
echo.
%PY% keepalive.py

%PY% banner.py exit
pause
