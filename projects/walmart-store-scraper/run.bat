@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM ============================================================
REM  沃尔玛店铺商品采集服务 — 统一启动入口
REM  运行环境优先级: .venv > py -3.13 > python
REM ============================================================

set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY (
    where py >nul 2>nul
    if not errorlevel 1 set "PY=py -3.13"
)
if not defined PY set "PY=python"

REM 无参数 = 启动 API 服务
if "%~1"=="" (
    echo ============================================================
    echo   启动沃尔玛采集 API 服务（%PY% main.py serve）
    echo   接口文档: http://127.0.0.1:8018/docs
    echo   本地面板: http://127.0.0.1:8018/admin
    echo   退出: Ctrl+C
    echo ============================================================
    %PY% main.py serve
) else (
    %PY% main.py %*
)
set MAIN_RC=%ERRORLEVEL%
echo.
echo   main.py 已退出 (exit code=%MAIN_RC%)
echo   日志: logs\walmart_store.log
pause
exit /b %MAIN_RC%
