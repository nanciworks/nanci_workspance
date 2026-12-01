"""事件落库：把任务/代理生命周期事件存到 SQLite（环形保留最近 N 条）。

用途：
- 面板刷新 / SSE 断线（Last-Event-ID）后能回放最近事件；
- 多机部署时每台机器保留自己的事件日志，便于排查；
- 不参与任务队列读写，独立库文件，避免写竞争。

表结构：
    events(id INTEGER PK AUTOINCREMENT, ts TEXT, event TEXT, payload TEXT)
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import List, Optional

from config.walmart_config import DATA_DIR

EVENTS_DB: Path = Path(os.environ.get("WALMART_EVENTS_DB",
                                      str(DATA_DIR / "events.db")))
MAX_EVENTS = 5000
_PRUNE_EVERY = 200

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None
_inserts = 0
_stream_client = None


def set_stream_client(client) -> None:
    """测试注入（fakeredis）；生产环境走 settings.redis_url。"""
    global _stream_client
    _stream_client = client


def _redis_mode() -> bool:
    try:
        from config.settings import settings
        return settings.queue_backend == "redis"
    except Exception:
        return False


def _since_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _get_conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            EVENTS_DB.parent.mkdir(parents=True, exist_ok=True)
            _conn = sqlite3.connect(str(EVENTS_DB), check_same_thread=False, timeout=10)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA busy_timeout=10000")
            _conn.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "  ts TEXT NOT NULL,"
                "  event TEXT NOT NULL,"
                "  payload TEXT NOT NULL"
                ")"
            )
            _conn.commit()
        return _conn


def record(event: dict) -> Optional[int]:
    """写入一条事件，返回自增 ID（失败返回 None，绝不抛异常影响主流程）。

    redis 队列模式下事件由 Redis Streams 承载（全局 ID），本函数不落 SQLite。
    """
    if _redis_mode():
        return None
    global _inserts
    try:
        ts = event.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%S")
        name = str(event.get("event") or "")
        if not name:
            return None
        payload = json.dumps(event, ensure_ascii=False)
        with _lock:
            conn = _get_conn()
            cur = conn.execute(
                "INSERT INTO events (ts, event, payload) VALUES (?, ?, ?)",
                (ts, name, payload),
            )
            conn.commit()
            _inserts += 1
            if _inserts % _PRUNE_EVERY == 0:
                conn.execute(
                    "DELETE FROM events WHERE id <= "
                    "(SELECT MAX(id) FROM events) - ?",
                    (MAX_EVENTS,),
                )
                conn.commit()
            return int(cur.lastrowid)
    except Exception:
        return None


def _list_stream(limit: int, since_id, prefix: str) -> List[dict]:
    try:
        import redis
        from config.settings import settings
        r = _stream_client or redis.Redis.from_url(
            settings.redis_url, decode_responses=True,
            socket_timeout=5, socket_connect_timeout=3)
        out: List[dict] = []
        if since_id:
            entries = r.xrange("wmt:events", min=f"({since_id}", max="+",
                               count=limit)
        else:
            entries = list(reversed(
                r.xrevrange("wmt:events", "+", "-", count=limit)))
        for eid, fields in entries:
            try:
                item = json.loads((fields or {}).get("payload") or "{}")
            except Exception:
                continue
            if prefix and not str(item.get("event") or "").startswith(
                    prefix.replace("%", "")):
                continue
            item["id"] = eid
            out.append(item)
        return out
    except Exception:
        return []


def list_events(limit: int = 100, since_id=0,
                prefix: str = "") -> List[dict]:
    """按时间正序返回最近事件（最多 limit 条；since_id 之后；可按事件名前缀过滤）。

    SQLite 模式 since_id 为自增整数；Redis 模式为 Stream ID 字符串（如 1700-0）。
    """
    limit = max(1, min(int(limit or 100), 1000))
    if _redis_mode():
        return _list_stream(limit, since_id, prefix)
    try:
        with _lock:
            conn = _get_conn()
            sql = "SELECT * FROM events WHERE id > ?"
            params: list = [_since_int(since_id)]
            if prefix:
                sql += " AND event LIKE ?"
                params.append(prefix.replace("%", "") + "%")
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in reversed(rows):
            try:
                item = json.loads(r["payload"])
            except Exception:
                item = {"event": r["event"], "ts": r["ts"]}
            item["id"] = r["id"]
            out.append(item)
        return out
    except Exception:
        return []
