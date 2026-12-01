"""会话形状：单会话时长/动作预算 + 目标时区白天窗口。

humanize 只管输入物理，不管会话形状。真人的一次浏览会话：
- 时长 2-15 分钟（不是无限翻页）；
- 动作 15-120 次（翻页/滚动/点击/停留）；
- 活跃时段对齐目标时区白天（美区 IP 凌晨三点连续翻页是机器特征）。

用法：
    b = SessionBudget.new(persona_tz="America/Los_Angeles")
    while not b.exhausted():
        ...b.tick()...
    # 超预算 → 优雅收尾（保留已采部分），由调度换会话/换 persona
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

# 目标时区白天窗口（小时，含头不含尾）
DAY_START = 8
DAY_END = 23


def _zone(tz_name: Optional[str]):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name or "America/Los_Angeles")
    except Exception:
        return timezone.utc


def local_hour(tz_name: Optional[str]) -> int:
    return datetime.now(_zone(tz_name)).hour


def is_active_window(tz_name: Optional[str], start: int = DAY_START,
                     end: int = DAY_END) -> bool:
    """当前是否在目标时区白天窗口内。"""
    h = local_hour(tz_name)
    if start <= end:
        return start <= h < end
    return h >= start or h < end


def seconds_until_window(tz_name: Optional[str], start: int = DAY_START) -> float:
    """距窗口开启的秒数（已在窗口内返回 0）。"""
    if is_active_window(tz_name, start):
        return 0.0
    now = datetime.now(_zone(tz_name))
    target = now.replace(hour=start, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


class SessionBudget:
    """一次浏览会话的时长 + 动作预算。"""

    def __init__(self, max_seconds: float, max_actions: int):
        self.max_seconds = float(max_seconds)
        self.max_actions = int(max_actions)
        self.started = time.time()
        self.actions = 0
        self.last_tick = self.started

    @classmethod
    def new(cls, min_seconds: float = 120.0, max_seconds: float = 900.0,
            min_actions: int = 15, max_actions: int = 120) -> "SessionBudget":
        """每次会话在真人区间内随机取一组预算（2-15 分钟 / 15-120 动作）。"""
        secs = random.uniform(min_seconds, max_seconds)
        acts = random.randint(min_actions, max_actions)
        return cls(secs, acts)

    # ------------------------------------------------------------------ 状态
    def elapsed(self) -> float:
        return time.time() - self.started

    def tick(self, n: int = 1) -> None:
        self.actions += int(n)
        self.last_tick = time.time()

    def exhausted(self) -> bool:
        return self.elapsed() >= self.max_seconds or self.actions >= self.max_actions

    def remaining_actions(self) -> int:
        return max(0, self.max_actions - self.actions)

    def reason(self) -> str:
        if self.elapsed() >= self.max_seconds:
            return "session_time_budget"
        if self.actions >= self.max_actions:
            return "session_action_budget"
        return ""

    def summary(self) -> dict:
        return {
            "seconds": round(self.elapsed(), 1),
            "max_seconds": round(self.max_seconds, 1),
            "actions": self.actions,
            "max_actions": self.max_actions,
            "reason": self.reason(),
        }
