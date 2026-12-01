@echo off
REM Start all background services (idempotent; single-instance locks guard duplicates)
cd /d %~dp0

call :start_if "8018" run-serve-bg.bat
call :start_if "8021" run-exports-server.bat

call run-xtable-bridge.bat

tasklist | findstr /i "frpc.exe" >nul
if errorlevel 1 (
  start "" /b "%~dp0frp-tunnel\frp\frpc.exe" -c "%~dp0frp-tunnel\frp\frpc.toml"
)
exit /b 0

:start_if
netstat -ano | findstr ":%1 " | findstr LISTENING >nul
if errorlevel 1 (
  call %2
)
exit /b 0
