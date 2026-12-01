"""统一时间工具。

规则（见优化计划书 §3.6）：
- 存储与比较一律 UTC epoch 秒（float）——跨进程/跨机器不受时区与时钟显示影响；
- ISO 字符串只用于展示（本地时区），保持面板与既有接口的阅读习惯；
- 旧数据是本地 naive ISO（datetime.now().isoformat()），提供迁移解析函数。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Optional


def now_ts() -> float:
    """当前时间（UTC epoch 秒）。"""
    return time.time()


def to_iso(ts: Optional[float] = None) -> str:
    """epoch → 本地时区 ISO 字符串（展示用，带秒）。"""
    t = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(t).isoformat(timespec="seconds")


def to_ts(value: Optional[object]) -> Optional[float]:
    """把历史 ISO 字符串 / 数字 / None 统一转成 epoch 秒。

    - None / 空串 → None
    - int / float → float(value)
    - ISO 字符串：优先按本地 naive 解析（历史数据由 datetime.now() 写入）
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None
