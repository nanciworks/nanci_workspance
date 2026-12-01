"""worker 进程监督（WALMART_WORKER_MODE=process）。

- 每个浏览器实例一个子进程（Chrome/Playwright 崩溃只影响该实例）
- 子进程退出按退避重启（5s → 10s → … → 60s）
- 本机只运行一个回调投递器（supervisor 内）
- API 进程不直接 import playwright/Chrome
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

from config.settings import settings
from config.walmart_config import WALMART_INSTANCES
from scheduling.outbox import CallbackDispatcher
from utils.logger import get_logger

logger = get_logger("supervisor")

_supervisor: "WorkerSupervisor | None" = None


class WorkerSupervisor(threading.Thread):
    def __init__(self, instance_ids=None):
        super().__init__(daemon=True, name="worker-supervisor")
        self.cfgs = [c for c in WALMART_INSTANCES
                     if not instance_ids or c["instance_id"] in instance_ids]
        self.children: dict = {}
        self.backoff: dict = {}
        self._stop = threading.Event()
        self._dispatcher = None

    def run(self) -> None:
        self._dispatcher = CallbackDispatcher(self._stop)
        self._dispatcher.start()
        logger.info(f"[Supervisor] 启动，实例={[c['instance_id'] for c in self.cfgs]}")
        while not self._stop.is_set():
            for cfg in self.cfgs:
                iid = cfg["instance_id"]
                proc = self.children.get(iid)
                if proc is not None and proc.poll() is None:
                    continue
                if proc is not None:
                    wait = min(60, max(5, self.backoff.get(iid, 5) * 2))
                    self.backoff[iid] = wait
                    logger.warning(f"[Supervisor] {iid} 退出 code={proc.returncode}，"
                                   f"{wait}s 后重启")
                    if self._stop.wait(wait):
                        break
                self._spawn(iid)
            self._stop.wait(3)
        self._terminate_all()
        if self._dispatcher is not None:
            self._dispatcher.join(timeout=5)
        logger.info("[Supervisor] 已停止")

    def _spawn(self, iid: str) -> None:
        root = Path(__file__).resolve().parent
        cmd = [sys.executable, str(root / "main.py"), "worker",
               "--instance", iid, "--no-dispatcher"]
        logger.info(f"[Supervisor] 启动子进程 {iid}")
        self.children[iid] = subprocess.Popen(cmd, cwd=str(root))

    def _terminate_all(self) -> None:
        for p in self.children.values():
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        deadline = time.time() + max(10.0, settings.drain_timeout_seconds)
        for iid, p in self.children.items():
            try:
                p.wait(timeout=max(1.0, deadline - time.time()))
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()


def start_supervisor(instance_ids=None) -> "WorkerSupervisor":
    global _supervisor
    if _supervisor is not None and _supervisor.is_alive():
        return _supervisor
    _supervisor = WorkerSupervisor(instance_ids)
    _supervisor.start()
    return _supervisor


def stop_supervisor() -> None:
    global _supervisor
    if _supervisor is not None:
        _supervisor.stop()
        _supervisor.join(timeout=30)
        _supervisor = None
