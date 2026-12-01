"""任务事件总线（in-process + Redis Streams 多机）。

- 单机（默认）：SQLite 事件库分配自增 ID，进程内队列分发给 SSE 订阅者；
- 多机（WALMART_QUEUE_BACKEND=redis）：事件写入 Redis Stream（XADD，
  MAXLEN≈5000），各机器通过 XREAD 消费并分发——全局单调 ID、离线可回放，
  取代 Pub/Sub 的「离线即丢 + 各机 ID 不一致」。
- 慢消费者：本机队列满时丢最旧，避免拖垮内存。
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from typing import List, Optional

from utils.logger import get_logger

logger = get_logger("event_bus")

STREAM_KEY = "wmt:events"
STREAM_MAXLEN = 5000
_subscribers: List[queue.Queue] = []
_lock = threading.Lock()
_redis_client = None
_bridge_started = False


def _redis_enabled() -> bool:
    return os.environ.get("WALMART_QUEUE_BACKEND", "sqlite").strip().lower() == "redis"


def _get_redis():
    """懒加载 Redis 客户端（仅 redis 队列模式使用）。"""
    global _redis_client
    if _redis_client is not None:
        return _redis_client or None
    url = os.environ.get("WALMART_REDIS_URL", "redis://127.0.0.1:6379/0")
    try:
        import redis  # type: ignore
        _redis_client = redis.Redis.from_url(
            url, decode_responses=True,
            socket_timeout=5, socket_connect_timeout=3, health_check_interval=30,
        )
        _redis_client.ping()
        logger.info(f"[Event] Redis Streams 事件通道已连接: {url}")
        return _redis_client
    except Exception as e:
        logger.warning(f"[Event] Redis 不可用，退化为本机事件: {e}")
        _redis_client = False
        return None


def _local_emit(event: dict, record: bool = True) -> None:
    if record:
        try:
            from utils import event_store
            eid = event_store.record(event)
            if eid:
                event = dict(event)
                event["id"] = eid
        except Exception:
            pass
    with _lock:
        subs = list(_subscribers)
    dead = []
    for q in subs:
        try:
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            q.put_nowait(event)
        except Exception:
            dead.append(q)
    if dead:
        with _lock:
            for q in dead:
                if q in _subscribers:
                    _subscribers.remove(q)


def emit(event: dict) -> None:
    """发布事件（线程安全）。"""
    event = dict(event)
    event.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
    if _redis_enabled():
        r = _get_redis()
        if r is not None:
            try:
                r.xadd(STREAM_KEY, {"payload": json.dumps(event, ensure_ascii=False)},
                       maxlen=STREAM_MAXLEN, approximate=True)
                return
            except Exception as e:
                logger.debug(f"[Event] Redis XADD 失败，回退本机: {e}")
    _local_emit(event, record=True)


def subscribe() -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=200)
    with _lock:
        _subscribers.append(q)
    _ensure_bridge()
    return q


def unsubscribe(q: queue.Queue) -> None:
    with _lock:
        if q in _subscribers:
            _subscribers.remove(q)


def _ensure_bridge() -> None:
    """redis 模式启动 Streams 订阅桥（把远端事件分发到本机订阅者）。"""
    global _bridge_started
    if _bridge_started or not _redis_enabled():
        return
    _bridge_started = True
    threading.Thread(target=_bridge_loop, daemon=True, name="event-bridge").start()
    logger.info("[Event] Redis Streams 订阅桥已启动")


def _initial_last_id(r) -> str:
    try:
        rows = r.xrevrange(STREAM_KEY, "+", "-", count=1)
        if rows:
            return rows[0][0]
    except Exception:
        pass
    return "0-0"


def _bridge_loop() -> None:
    last_id = "0-0"
    initialized = False
    while True:
        r = _get_redis()
        if r is None:
            time.sleep(10)
            continue
        if not initialized:
            last_id = _initial_last_id(r)
            initialized = True
        try:
            resp = r.xread({STREAM_KEY: last_id}, block=5000, count=100)
            if not resp:
                continue
            for _stream, entries in resp:
                for eid, fields in entries:
                    last_id = eid
                    try:
                        event = json.loads((fields or {}).get("payload") or "{}")
                    except Exception:
                        continue
                    event = dict(event)
                    event["id"] = eid
                    _local_emit(event, record=False)
        except Exception as e:
            logger.warning(f"[Event] Streams 订阅中断，5s 后重连: {e}")
            initialized = False
            time.sleep(5)
