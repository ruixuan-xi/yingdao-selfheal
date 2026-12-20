@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Test-LockState.ps1" %*
set "RC=%ERRORLEVEL%"
if "%~1"=="" (
  echo.
  pause
)
exit /b %RC%
