"""核心数据模型：采集结果集 / 任务状态常量。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from core.errors import ErrorCode

# 任务状态（含死信）
TASK_STATUSES = ("pending", "running", "success", "failed", "cancelled", "dead")
TERMINAL_STATUSES = ("success", "failed", "cancelled", "dead")


@dataclass
class CollectOutcome:
    """采集核心的统一返回（worker / CLI 共用）。

    ok=True 且 empty_store=True：店铺确实无商品（合法空结果）；
    ok=False：失败，error_code 决定重试策略；
    cancelled=True：用户取消，products 为已采部分。
    """

    products: List[Dict[str, Any]] = field(default_factory=list)
    ok: bool = False
    reason: str = ""
    error_code: ErrorCode = ErrorCode.INTERNAL
    partial: bool = False
    missing_pages: List[int] = field(default_factory=list)
    empty_store: bool = False
    cancelled: bool = False
    cost_seconds: float = 0.0
    pages_done: int = 0
    total_pages_hint: Optional[int] = None
    # 非 store 模式（product/search/category/suggest/related/lookup）的结构化载荷
    data: Optional[Dict[str, Any]] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "error_code": self.error_code.value,
            "partial": self.partial,
            "missing_pages": list(self.missing_pages),
            "empty_store": self.empty_store,
            "cancelled": self.cancelled,
            "product_count": len(self.products),
            "cost_seconds": self.cost_seconds,
        }
