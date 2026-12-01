"""Redis 结果存储（多机模式）：独立 key + TTL，与任务 hash 分离。"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from results.base import ResultStore


class RedisResultStore(ResultStore):
    def __init__(self, url: Optional[str] = None, ttl_seconds: int = 7 * 86400):
        import os
        import redis
        from config.settings import settings
        self.url = url or settings.redis_url or os.environ.get(
            "WALMART_REDIS_URL", "redis://127.0.0.1:6379/0")
        self.ttl = max(0, int(ttl_seconds))
        self._client = redis.Redis.from_url(
            self.url, decode_responses=True,
            socket_timeout=5, socket_connect_timeout=3,
        )

    @staticmethod
    def _key(task_id: int) -> str:
        return f"wmt:result:{int(task_id)}"

    def put(self, task_id: int, result: Dict[str, Any]) -> str:
        payload = json.dumps(result, ensure_ascii=False)
        if self.ttl > 0:
            self._client.set(self._key(task_id), payload, ex=self.ttl)
        else:
            self._client.set(self._key(task_id), payload)
        return f"redis:{int(task_id)}"

    def get(self, ref: str) -> Optional[Dict[str, Any]]:
        raw = self._client.get(self._key(int(ref.rsplit(":", 1)[-1])))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def delete(self, ref: str) -> None:
        try:
            self._client.delete(self._key(int(ref.rsplit(":", 1)[-1])))
        except Exception:
            pass
