@echo off
REM Register autostart tasks for the walmart pool stack
set ROOT=%~dp0
schtasks /Create /TN "WalmartPoolBoot" /TR "'%ROOT%run-all.bat'" /SC ONLOGON /F
schtasks /Create /TN "WalmartPoolWatchdog" /TR "'%ROOT%.venv\Scripts\pythonw.exe' '%ROOT%scripts\watchdog.py'" /SC MINUTE /MO 10 /F
