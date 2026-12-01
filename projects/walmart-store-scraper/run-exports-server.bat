@echo off
REM Serve exported xlsx files (public via frp files.hitb.pro)
cd /d %~dp0
if exist .venv\Scripts\pythonw.exe (
  start "" /b .venv\Scripts\pythonw.exe -X utf8 scripts\serve_exports.py
) else (
  start "" /b pythonw -X utf8 scripts\serve_exports.py
)
echo exports server started (port 8021)
