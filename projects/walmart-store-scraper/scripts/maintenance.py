#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""每周维护（默认周日 04:00，由计划任务 WalmartPoolMaintenance 调用）。

做的事：
1. 队列空闲时重启 API 进程：清空 stdout/stderr 重定向日志、回收长跑内存；
   autostart_api.ps1 会在 60 秒内拉起来。队列忙（pending/running）就跳过。
2. 两个 SQLite 库做 wal_checkpoint(TRUNCATE)，避免 -wal 文件长期停在 4MB。
3. 清理 data/exports 下的 *.tmp 残留（上次保存中断留下的）。

日志：logs/maintenance.log
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "logs", "maintenance.log")
API = "http://127.0.0.1:8018"
API_PORT = 8018
DBS = [os.path.join(ROOT, "data", "collect_tasks.db"),
       os.path.join(ROOT, "data", "events.db")]

sys.path.insert(0, os.path.join(ROOT, "scripts"))
import watchdog as w  # noqa: E402


def log(msg: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        if os.path.isfile(LOG) and os.path.getsize(LOG) > 2 * 1024 * 1024:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def api_busy():
    """True=有任务；False=空闲；None=API 不可达。"""
    try:
        with urllib.request.urlopen(API + "/api/walmart/tasks?limit=20", timeout=6) as r:
            data = json.load(r)
    except Exception:
        return None
    for t in data.get("items") or []:
        if t.get("status") in ("pending", "running"):
            return True
    return False


def checkpoint() -> None:
    for path in DBS:
        if not os.path.isfile(path):
            continue
        try:
            with sqlite3.connect(path, timeout=10) as conn:
                busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                log("checkpoint %s busy=%s" % (os.path.basename(path), busy))
        except Exception as e:  # noqa: BLE001
            log("checkpoint %s failed: %s" % (os.path.basename(path), e))


def clean_tmp() -> None:
    folder = os.path.join(ROOT, "data", "exports")
    if not os.path.isdir(folder):
        return
    now = time.time()
    for name in os.listdir(folder):
        if not name.endswith(".tmp"):
            continue
        path = os.path.join(folder, name)
        try:
            if now - os.path.getmtime(path) > 3600:
                os.remove(path)
                log("removed stale tmp %s" % name)
        except OSError:
            pass


def main() -> int:
    busy = api_busy()
    if busy is True:
        log("api busy (pending/running), skip restart this week")
    elif busy is None:
        log("api unreachable; only checkpoint")
    else:
        pids = w.pids_on_port(API_PORT)
        log("api idle, restart pids=%s" % pids)
        for pid in pids:
            w.kill_pid(pid)
        # 等 autostart_api.ps1 拉起（最多 90s）
        for _ in range(45):
            time.sleep(2)
            if w.http_ok(API + "/health/ready", attempts=1):
                log("api back up")
                break
        else:
            log("api did not come back in 90s")
            w.schtasks_run("WalmartPool-API")
    checkpoint()
    clean_tmp()
    return 0


if __name__ == "__main__":
    sys.exit(main())
