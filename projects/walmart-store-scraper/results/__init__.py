"""结果存储工厂：按 WALMART_RESULT_BACKEND 选择后端（auto=跟随队列后端）。"""
from __future__ import annotations

from typing import Optional

from config.settings import settings
from results.base import ResultStore, ref_task_id
from results.file_store import FileResultStore

_store: Optional[ResultStore] = None


def get_result_store() -> ResultStore:
    global _store
    if _store is not None:
        return _store
    backend = (settings.result_backend or "auto").lower()
    if backend == "auto":
        backend = "redis" if settings.queue_backend == "redis" else "file"
    if backend == "redis":
        from results.redis_store import RedisResultStore
        _store = RedisResultStore(ttl_seconds=int(settings.result_ttl_days) * 86400)
    else:
        _store = FileResultStore()
    return _store


def reset_result_store() -> None:
    """测试用：清空单例。"""
    global _store
    _store = None


__all__ = ["get_result_store", "reset_result_store", "ref_task_id", "ResultStore"]
