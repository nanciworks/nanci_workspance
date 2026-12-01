@echo off
REM Walmart store image pool - bridge daemon (no window)
REM log: logs\xtable_bridge.log
cd /d %~dp0

REM single store page cap: 5 pages ~ 200 items (system env wins if defined)
if not defined XTABLE_MAX_PAGES set XTABLE_MAX_PAGES=5
REM retry engine: keep auto on RDP / software-render hosts
if not defined XTABLE_RETRY_ENGINE set XTABLE_RETRY_ENGINE=auto

if exist .venv\Scripts\pythonw.exe (
  start "" /b .venv\Scripts\pythonw.exe -X utf8 main.py xtable-bridge
) else (
  start "" /b pythonw -X utf8 main.py xtable-bridge
)
echo xtable-bridge started (log: logs\xtable_bridge.log)
