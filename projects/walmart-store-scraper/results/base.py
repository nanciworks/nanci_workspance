"""结果存储协议：队列只存元数据 + result_ref，大结果外置（优化计划书 §3.4）。"""
from __future__ import annotations

from typing import Any, Dict, Optional, Protocol


class ResultStore(Protocol):
    def put(self, task_id: int, result: Dict[str, Any]) -> str: ...
    def get(self, ref: str) -> Optional[Dict[str, Any]]: ...
    def delete(self, ref: str) -> None: ...


def ref_task_id(ref: str) -> Optional[int]:
    """从 ref（file:123 / redis:123）解析任务 ID。"""
    if not ref or ":" not in ref:
        return None
    try:
        return int(ref.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        return None
