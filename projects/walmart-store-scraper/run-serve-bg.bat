@echo off
REM Walmart collect API - background start (no window)
cd /d %~dp0
start "" /b .venv\Scripts\pythonw.exe -X utf8 main.py serve
echo serve started
