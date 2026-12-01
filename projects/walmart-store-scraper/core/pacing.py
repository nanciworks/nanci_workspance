"""自适应翻页节奏（仅 HTTP 引擎默认启用；浏览器引擎保持固定风控节奏）。

- 干净连击：逐步降间隔（不低于 floor）
- 软信号（加载慢 / px challenge / 空响应）：升间隔（不高于 cap）
- 硬失败：回到 base 的 1.5 倍
- 间隔形状：对数正态（CV>=0.5 才有人味；uniform ±10% 的 CV 只有 ~0.06，
  固定间隔是风控画像可识别特征）。期望保持为 current：
  w = current * exp(N(0,sigma) - sigma^2/2)，sigma=0.55 时 CV≈0.59。
"""
from __future__ import annotations

import math
import random
from typing import Optional


class Pacer:
    def __init__(self, base: Optional[float] = None, floor: float = 5.0,
                 cap: float = 180.0, jitter: float = 0.1, adaptive: bool = True,
                 sigma: Optional[float] = None):
        from config.settings import settings
        self.base = float(base if base is not None else settings.http_page_wait)
        self.floor = float(floor if floor is not None else settings.page_wait_floor)
        self.cap = float(cap if cap is not None else settings.page_wait_cap)
        self.jitter = jitter
        self.adaptive = adaptive
        if sigma is None:
            try:
                sigma = float(settings.pacing_sigma)
            except Exception:
                sigma = 0.55
        # jitter==0 是单测/确定性模式：强制 sigma=0，保持旧行为可断言
        if jitter == 0:
            sigma = 0.0
        self.sigma = float(sigma or 0.0)
        self.current = self.base
        self.clean_streak = 0

    def next_wait(self) -> float:
        if self.sigma > 0:
            w = self.current * math.exp(random.gauss(0, self.sigma)
                                        - self.sigma * self.sigma / 2.0)
        else:
            w = self.current * (1.0 + random.uniform(-self.jitter, self.jitter))
        return max(0.0, min(self.cap, w))

    def slow_down(self, factor: float = 1.6) -> float:
        """L0 阶梯：不换 IP，只把节奏降下来。返回新的当前间隔。"""
        self.current = min(self.cap, max(self.floor, self.current * float(factor)))
        self.clean_streak = 0
        return self.current

    def observe(self, ok: bool = True, soft: bool = False) -> None:
        if not self.adaptive:
            return
        if not ok:
            self.current = min(self.cap, self.base * 1.5)
            self.clean_streak = 0
            return
        if soft:
            self.current = min(self.cap, self.current * 1.25)
            self.clean_streak = 0
            return
        self.clean_streak += 1
        if self.clean_streak >= 3:
            self.current = max(self.floor, self.current * 0.9)
