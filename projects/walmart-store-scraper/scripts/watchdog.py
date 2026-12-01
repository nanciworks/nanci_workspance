#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""后台守护：每 10 分钟自检一次 API / 导出服务 / 桥接 / frpc。

设计原则：
- 幂等：只补缺，不重复拉起；同一端口出现多个监听时收敛成一个
  （历史上 serve_exports 因 allow_reuse_address 叠过 13 个进程）。
- 探测带重试：偶发一次超时/500 不触发重启。
- 只写动作和异常，健康时不留日志噪音。
- 不碰正在跑任务的 API（/health/ready 正常就不动）。

由 Windows 计划任务 WalmartPoolWatchdog 每 10 分钟调用（pythonw，无窗口）。
日志：logs/watchdog.log
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "logs", "watchdog.log")
HEARTBEAT = os.path.join(ROOT, "logs", "xtable_bridge.heartbeat")
FRP_CFG = os.path.join(ROOT, "frp-tunnel", "frp", "frpc.toml")
CREATE_NO_WINDOW = 0x08000000
API_PORT = 8018
FILES_PORT = 8021
API_TASK = "WalmartPool-API"


# ---------------------------------------------------------------- 基础工具
def log(msg: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        if os.path.isfile(LOG) and os.path.getsize(LOG) > 5 * 1024 * 1024:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def http_get(url: str, timeout: float = 4.0) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(4096)
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read(4096)
        except Exception:
            return e.code, b""
    except Exception:
        return 0, b""


def http_ok(url: str, attempts: int = 3, timeout: float = 4.0) -> bool:
    for i in range(max(1, attempts)):
        code, _ = http_get(url, timeout)
        if 200 <= code < 500:
            return True
        if i + 1 < attempts:
            time.sleep(2)
    return False


def tcp_ok(host: str, port: int, timeout: float = 4.0) -> bool:
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def pids_on_port(port: int) -> list[int]:
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, timeout=15,
                             creationflags=CREATE_NO_WINDOW).stdout
        text = out.decode("ascii", "ignore")
    except Exception:
        return []
    pids: list[int] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or "LISTENING" not in parts:
            continue
        local = parts[1]
        if local.endswith(":%d" % port):
            try:
                pid = int(parts[-1])
            except ValueError:
                continue
            if pid and pid not in pids:
                pids.append(pid)
    return pids


def kill_pid(pid: int) -> None:
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
        log("killed pid=%d" % pid)
    except Exception as e:  # noqa: BLE001
        log("kill pid=%d failed: %s" % (pid, e))


def list_procs(match: str,
               where: str = "name='python.exe' or name='pythonw.exe'") -> list[dict]:
    """返回 command line 含 match 的进程（wmic 输出顺序即启动时间升序）。"""
    try:
        out = subprocess.run(
            ["wmic", "process", "where", where,
             "get", "ProcessId,ParentProcessId,CommandLine,CreationDate", "/format:csv"],
            capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW).stdout
        text = out.decode("utf-8", "ignore")
    except Exception:
        return []
    rows = []
    import csv as _csv
    # wmic /format:csv 列序：Node,CommandLine,CreationDate,ParentProcessId,ProcessId
    for rec in _csv.reader(text.splitlines()):
        if len(rec) < 5 or rec[0].strip().lower() == "node":
            continue
        cmd, created, ppid, pid = rec[1], rec[2], rec[3], rec[4]
        if match.lower() not in (cmd or "").lower():
            continue
        try:
            pid_i, ppid_i = int(pid), int(ppid)
        except ValueError:
            continue
        rows.append({"pid": pid_i, "ppid": ppid_i, "cmd": cmd, "created": created})
    rows.sort(key=lambda r: r["created"] or "")

    # venv 的 python.exe/pythonw.exe 是 trampoline：父进程与子进程命令行相同。
    # 只保留真正跑脚本的子进程，否则每个实例会被数成两个。
    parents = {r["ppid"] for r in rows}
    return [r for r in rows if r["pid"] not in parents]


def proc_age_seconds(pid: int) -> float:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Process -Id %d -ErrorAction SilentlyContinue).StartTime."
             "ToUniversalTime().Subtract([datetime]'1970-01-01').TotalSeconds" % pid],
            capture_output=True, timeout=15,
            creationflags=CREATE_NO_WINDOW).stdout
        return time.time() - float(out.decode("ascii", "ignore").strip())
    except Exception:
        return 10_000.0


def run_bat(name: str) -> None:
    log("start " + name)
    try:
        subprocess.Popen(["cmd", "/c", name], cwd=ROOT,
                         creationflags=CREATE_NO_WINDOW)
    except Exception as e:  # noqa: BLE001
        log("start %s failed: %s" % (name, e))


def schtasks_run(name: str) -> None:
    log("schtasks /run " + name)
    try:
        subprocess.run(["schtasks", "/run", "/tn", name],
                       capture_output=True, timeout=20,
                       creationflags=CREATE_NO_WINDOW)
    except Exception as e:  # noqa: BLE001
        log("schtasks run %s failed: %s" % (name, e))


def _frp_target() -> tuple[str, int]:
    try:
        with open(FRP_CFG, encoding="utf-8") as f:
            text = f.read()
        host = re.search(r'serverAddr\s*=\s*"([^"]+)"', text).group(1)
        port = int(re.search(r"serverPort\s*=\s*(\d+)", text).group(1))
        return host, port
    except Exception:
        return "183.61.54.106", 20007


def _workers_expected() -> bool:
    """本机是否应该跑 worker（WALMART_SERVE_WORKER，默认 1）。"""
    val = os.environ.get("WALMART_SERVE_WORKER")
    if val is None:
        try:
            with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
                m = re.search(r"^\s*WALMART_SERVE_WORKER\s*=\s*(\S+)", f.read(), re.M)
            val = m.group(1) if m else "1"
        except OSError:
            val = "1"
    return str(val).strip().lower() not in ("0", "false", "no", "off")


def _api_healthy(code: int, body: bytes) -> bool:
    if code != 200 or b'"ok":true' not in body:
        return False
    try:
        checks = (json.loads(body.decode("utf-8")) or {}).get("checks") or {}
    except Exception:
        return True
    if _workers_expected() and int(checks.get("workers_alive") or 0) <= 0:
        return False  # worker 全死了：API 活着但不再干活
    return True


# ---------------------------------------------------------------- 各项检查
def check_api() -> None:
    code, body = http_get("http://127.0.0.1:%d/health/ready" % API_PORT)
    healthy = _api_healthy(code, body)
    if not healthy:
        for _ in range(2):
            time.sleep(2)
            code, body = http_get("http://127.0.0.1:%d/health/ready" % API_PORT)
            if _api_healthy(code, body):
                healthy = True
                break
    if healthy:
        return

    pids = pids_on_port(API_PORT)
    # 刚启动不到 2 分钟的实例给足初始化时间
    pids = [p for p in pids if proc_age_seconds(p) > 120]
    log("api unhealthy code=%s pids=%s" % (code, pids))
    for p in pids:
        kill_pid(p)
    if not pids:
        # 端口没进程：由自愈脚本（WalmartPool-API）拉起
        schtasks_run(API_TASK)


def check_exports() -> None:
    pids = pids_on_port(FILES_PORT)
    if len(pids) > 1:
        # 保留最新启动的那个（代码最新），其余收敛掉
        newest = min(pids, key=proc_age_seconds)
        for p in pids:
            if p != newest:
                kill_pid(p)
        pids = [newest]
    if not pids:
        run_bat("run-exports-server.bat")
        return
    if not http_ok("http://127.0.0.1:%d/api/rows?page=1&size=1" % FILES_PORT):
        log("exports unhealthy, restart pid=%s" % pids)
        for p in pids:
            kill_pid(p)
        run_bat("run-exports-server.bat")


def check_bridge() -> None:
    procs = list_procs("main.py xtable-bridge")
    if len(procs) > 1:
        # 多实例会重复认领同一行（历史上出现过一店三联），全杀掉重拉一个
        log("bridge duplicates: %s, restart single" % [p["pid"] for p in procs])
        for p in procs:
            kill_pid(p["pid"])
        time.sleep(1)
        run_bat("run-xtable-bridge.bat")
        return
    stale = True
    if os.path.exists(HEARTBEAT):
        stale = (time.time() - os.path.getmtime(HEARTBEAT)) > 120
    if not procs or stale:
        if stale:
            log("bridge heartbeat stale or missing")
        run_bat("run-xtable-bridge.bat")


def check_frp() -> None:
    if not list_procs("frpc.exe", where="name='frpc.exe'"):
        log("frpc not running")
        start = os.path.join(ROOT, "frp-tunnel", "frp", "frpc.exe")
        try:
            subprocess.Popen([start, "-c", FRP_CFG],
                             cwd=os.path.dirname(FRP_CFG),
                             creationflags=CREATE_NO_WINDOW)
        except Exception as e:  # noqa: BLE001
            log("start frpc failed: %s" % e)
        return
    host, port = _frp_target()
    if not tcp_ok(host, port, 5):
        log("frp server %s:%d unreachable, restart frpc" % (host, port))
        for p in list_procs("frpc.exe", where="name='frpc.exe'"):
            if FRP_CFG.lower() in (p["cmd"] or "").lower():
                kill_pid(p["pid"])
        try:
            subprocess.Popen([os.path.join(ROOT, "frp-tunnel", "frp", "frpc.exe"),
                              "-c", FRP_CFG], cwd=os.path.dirname(FRP_CFG),
                             creationflags=CREATE_NO_WINDOW)
        except Exception as e:  # noqa: BLE001
            log("start frpc failed: %s" % e)


def main() -> int:
    for fn in (check_api, check_exports, check_bridge, check_frp):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - 单项失败不影响其它检查
            log("%s failed: %s" % (fn.__name__, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
