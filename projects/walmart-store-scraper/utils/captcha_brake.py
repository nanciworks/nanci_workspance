"""全局验证码率熔断：滚动窗口 captcha 率超阈值 → worker 认领前降速。

已有的三层防护：
  1) 单 IP 验证码 → 冷却 2h（零尝试，不求解）
  2) 段级滑动窗口：同段 15min 内 ≥4 次 → 整段隔离 30min
  3) 段连续失败 ≥5 次 → 段熔断 10min

本模块补第四层：全局速率。样本 = 最近窗口内完成的尝试数，
分子 = 同窗口内验证码封禁数。超阈值时只做"认领前延迟"，不改变冷却与隔离逻辑，
避免激进停摆；速率回落后自动逐级恢复。

级别：
  L0 正常      rate < warn_rate 或样本不足 min_samples
  L1 降速      rate >= warn_rate      → 认领前等待 warn_delay
  L2 强降速    rate >= critical_rate  → 认领前等待 critical_delay
恢复：rate 回落到 warn_rate 以下并持续 recover_seconds，逐级回落。
"""
from __future__ import annotations

import random
import threading
import time
from collections import deque
from typing import Callable, Deque, Optional, Tuple


class CaptchaBrake:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._events: Deque[Tuple[float, str]] = deque()   # (ts, "task"|"captcha")
        self._level = 0
        self._level_since = clock()

    # ------------------------------------------------------------------ 记录
    def _prune(self, now: float) -> None:
        from config.settings import settings
        window = float(getattr(settings, "captcha_brake_window_seconds", 600.0))
        while self._events and now - self._events[0][0] > window:
            self._events.popleft()

    def record_task(self) -> None:
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._events.append((now, "task"))

    def record_captcha(self) -> None:
        now = self._clock()
        with self._lock:
            self._prune(now)
            self._events.append((now, "captcha"))

    # ------------------------------------------------------------------ 计算
    def _stats(self) -> Tuple[int, int, float]:
        now = self._clock()
        with self._lock:
            self._prune(now)
            tasks = sum(1 for _, k in self._events if k == "task")
            captchas = sum(1 for _, k in self._events if k == "captcha")
        rate = captchas / tasks if tasks else 0.0
        return tasks, captchas, rate

    def _refresh(self) -> int:
        from config.settings import settings
        if not bool(getattr(settings, "captcha_brake_enabled", True)):
            return 0
        tasks, _captchas, rate = self._stats()
        if tasks < int(getattr(settings, "captcha_brake_min_samples", 20)):
            target = 0
        elif rate >= float(getattr(settings, "captcha_brake_critical_rate", 0.10)):
            target = 2
        elif rate >= float(getattr(settings, "captcha_brake_warn_rate", 0.05)):
            target = 1
        else:
            target = 0
        now = self._clock()
        with self._lock:
            if target > self._level:
                self._level = target
                self._level_since = now
            elif target < self._level:
                recover = float(getattr(settings, "captcha_brake_recover_seconds", 300.0))
                if now - self._level_since >= recover:
                    self._level = target
                    self._level_since = now
            return self._level

    def claim_delay(self) -> float:
        """worker 认领前应等待的秒数（带 ±20% 抖动）。"""
        level = self._refresh()
        if level <= 0:
            return 0.0
        from config.settings import settings
        base = (float(getattr(settings, "captcha_brake_warn_delay", 1.5))
                if level == 1 else
                float(getattr(settings, "captcha_brake_critical_delay", 5.0)))
        return base * random.uniform(0.8, 1.2)

    def snapshot(self) -> dict:
        tasks, captchas, rate = self._stats()
        from config.settings import settings
        return {
            "enabled": bool(getattr(settings, "captcha_brake_enabled", True)),
            "level": self._refresh(),
            "window_seconds": float(getattr(settings, "captcha_brake_window_seconds", 600.0)),
            "samples": tasks,
            "captchas": captchas,
            "rate": round(rate, 4),
            "warn_rate": float(getattr(settings, "captcha_brake_warn_rate", 0.05)),
            "critical_rate": float(getattr(settings, "captcha_brake_critical_rate", 0.10)),
        }


_brake: Optional[CaptchaBrake] = None
_lock = threading.Lock()


def get_brake() -> CaptchaBrake:
    global _brake
    with _lock:
        if _brake is None:
            _brake = CaptchaBrake()
        return _brake
