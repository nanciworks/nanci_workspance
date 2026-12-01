"""Redis 任务队列后端（多机共享）。

数据结构（前缀 wmt:）：
    wmt:seq                 自增任务 ID
    wmt:task:{id}           hash：任务全部字段（同 SQLite 列）
    wmt:all                 zset id→created_ts（全局列表/分页）
    wmt:queue               zset id→score（score = -priority*1e17 + created_ts*1000，
                            分数小者先出队：高优先级在前，同优先级 FIFO）
    wmt:delayed             zset id→not_before_ts（延迟回队；到期由认领/回收促醒）
    wmt:running             zset id→lease_expires_at（租约回收）
    wmt:status:{status}     zset id→updated_ts（按状态分页/计数）
    wmt:active:{nkey}       set  该自然键未完成任务 ID（提交去重）
    wmt:recent:{nkey}       zset id→finished_ts（结果缓存）
    wmt:cbq / wmt:cb:{id}   webhook 发件箱（zset 到期时间 + hash）
    wmt:workers             zset worker_id→ts（worker 心跳）

并发安全：认领用 WATCH/MULTI 乐观锁——候选任务 hash 一旦被其他 worker 改动，
本次事务必然失败重试；**不再先 LPOP 再中途认领**（旧实现崩溃会丢任务）。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

import redis

from config.settings import settings
from core.timeutil import to_iso, to_ts
from utils.logger import get_logger

logger = get_logger("redis_task_db")

VALID_STATUSES = ("pending", "running", "success", "failed", "cancelled", "dead")

REDIS_URL = settings.redis_url or os.environ.get(
    "WALMART_REDIS_URL", "redis://127.0.0.1:6379/0")
PREFIX = "wmt"
_client: Optional[redis.Redis] = None

_INT_FIELDS = ("id", "product_count", "retry_count", "attempts", "priority",
               "cancel_requested", "partial", "empty_store", "batch_id")
_FLOAT_FIELDS = ("not_before_ts", "created_ts", "updated_ts", "claimed_ts",
                 "finished_ts", "lease_expires_at")
_LIST_COLUMNS = [
    "id", "store_input", "seller_id", "site", "natural_key", "status", "params",
    "product_count", "result_ref", "error_msg", "error_code", "retry_count",
    "attempts", "priority", "not_before_ts", "callback_status",
    "cancel_requested", "partial", "missing_pages", "empty_store", "worker_id",
    "claimed_at", "finished_ts", "created_at", "created_ts", "updated_at",
    "updated_ts", "batch_id",
]


def _r() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            REDIS_URL, decode_responses=True,
            socket_timeout=5, socket_connect_timeout=3, health_check_interval=30,
        )
    return _client


def set_client(client) -> None:
    """测试注入（fakeredis）。"""
    global _client
    _client = client


def _key(*parts: str) -> str:
    return ":".join((PREFIX,) + parts)


def _task_key(task_id: int) -> str:
    return _key("task", str(task_id))


def _score(priority: int, created_ts: float) -> float:
    return -int(priority or 0) * 1e17 + float(created_ts or 0) * 1000.0


def _to_dict(raw: dict) -> dict:
    out: Dict[str, Any] = {}
    for k, v in (raw or {}).items():
        if k in _INT_FIELDS:
            try:
                out[k] = int(v) if v not in (None, "") else 0
            except (TypeError, ValueError):
                out[k] = v
        elif k in _FLOAT_FIELDS:
            try:
                out[k] = float(v) if v not in (None, "") else 0.0
            except (TypeError, ValueError):
                out[k] = v
        else:
            out[k] = v
    return out


def init_table() -> None:
    _r().ping()


def create_task(store_input: str, params: Optional[dict] = None,
                seller_id: Optional[str] = None, priority: int = 0,
                not_before: Optional[str] = None,
                natural_key: Optional[str] = None,
                params_digest: Optional[str] = None, site: str = "walmart",
                batch_id: Optional[int] = None) -> int:
    from core.keys import params_digest as compute_digest, natural_key as compute_key
    r = _r()
    now = time.time()
    iso = to_iso(now)
    task_id = int(r.incr(_key("seq")))
    if natural_key is None and seller_id:
        if params_digest is None:
            params_digest = compute_digest(params)
        natural_key = compute_key(site, seller_id, params_digest)
    nb_ts = to_ts(not_before) if not_before else 0.0
    mapping = {
        "id": task_id,
        "store_input": store_input,
        "seller_id": seller_id or "",
        "site": site or "walmart",
        "natural_key": natural_key or "",
        "params_digest": params_digest or "",
        "status": "pending",
        "params": json.dumps(params or {}, ensure_ascii=False),
        "product_count": "",
        "result": "",
        "result_ref": "",
        "error_msg": "",
        "error_code": "",
        "retry_count": 0,
        "attempts": 0,
        "priority": int(priority or 0),
        "not_before": not_before or "",
        "not_before_ts": nb_ts or "",
        "callback_status": "",
        "cancel_requested": 0,
        "partial": 0,
        "missing_pages": "[]",
        "empty_store": 0,
        "lease_id": "",
        "lease_expires_at": "",
        "worker_id": "",
        "claimed_at": "",
        "claimed_ts": "",
        "finished_ts": "",
        "created_at": iso,
        "created_ts": now,
        "updated_at": iso,
        "updated_ts": now,
        "batch_id": int(batch_id) if batch_id else "",
    }
    pipe = r.pipeline()
    pipe.hset(_task_key(task_id), mapping=mapping)
    pipe.zadd(_key("all"), {str(task_id): now})
    pipe.zadd(_key("status", "pending"), {str(task_id): now})
    if batch_id:
        pipe.zadd(_key("batch", str(batch_id), "tasks"), {str(task_id): now})
    if natural_key:
        pipe.sadd(_key("active", natural_key), task_id)
    if nb_ts:
        pipe.zadd(_key("delayed"), {str(task_id): nb_ts})
    else:
        pipe.zadd(_key("queue"), {str(task_id): _score(priority, now)})
    pipe.execute()
    if batch_id:
        _ledger_insert(r, int(batch_id), task_id, store_input=store_input)
    return task_id


# ── 延迟任务促醒 ────────────────────────────────────────────────────────
def _promote_delayed(now: float, limit: int = 100) -> int:
    r = _r()
    due = r.zrangebyscore(_key("delayed"), "-inf", now, start=0, num=limit)
    promoted = 0
    for raw_id in due:
        tid = int(raw_id)
        key = _task_key(tid)
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if not raw:
                    pipe.multi()
                    pipe.zrem(_key("delayed"), raw_id)
                    pipe.execute()
                    continue
                nb_ts = raw.get("not_before_ts") or ""
                if not nb_ts and raw.get("not_before"):
                    nb_ts = to_ts(raw.get("not_before")) or 0
                if nb_ts and float(nb_ts) > now:
                    pipe.unwatch()
                    continue
                if raw.get("status") != "pending":
                    pipe.multi()
                    pipe.zrem(_key("delayed"), raw_id)
                    pipe.execute()
                    continue
                created = float(raw.get("created_ts") or now)
                prio = int(raw.get("priority") or 0)
                pipe.multi()
                pipe.zrem(_key("delayed"), raw_id)
                pipe.zadd(_key("queue"), {raw_id: _score(prio, created)})
                pipe.execute()
                promoted += 1
            except redis.WatchError:
                continue
    return promoted


# ── 认领 / 心跳 ─────────────────────────────────────────────────────────
def claim_next_pending(worker_id: str = "worker", lease_ttl: Optional[float] = None,
                       max_attempts: Optional[int] = None,
                       engine_pref: Optional[str] = None) -> Optional[dict]:
    """认领任务。engine_pref: http=跳过 browser 任务；browser=只认领 browser 任务。"""
    ttl = float(lease_ttl if lease_ttl is not None else settings.lease_ttl_seconds)
    max_attempts = int(max_attempts if max_attempts is not None
                       else settings.max_attempts)
    r = _r()
    now = time.time()
    _promote_delayed(now)

    def _engine_of(raw: dict) -> str:
        try:
            return str((json.loads(raw.get("params") or "{}").get("engine") or "")).lower()
        except Exception:
            return ""

    for _ in range(12):
        candidates = r.zrange(_key("queue"), 0, 199)
        if not candidates:
            return None
        raw_id = None
        for cand in candidates:
            raw = r.hgetall(_task_key(int(cand)))
            if not raw or raw.get("status") != "pending":
                r.zrem(_key("queue"), cand)
                continue
            eng = _engine_of(raw)
            if engine_pref == "http" and eng == "browser":
                continue
            if engine_pref == "browser" and eng != "browser":
                continue
            raw_id = cand
            break
        if raw_id is None:
            return None
        tid = int(raw_id)
        key = _task_key(tid)
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if not raw or raw.get("status") != "pending":
                    pipe.multi()
                    pipe.zrem(_key("queue"), raw_id)
                    pipe.execute()
                    continue
                attempts = int(raw.get("attempts") or 0)
                if attempts >= max_attempts:
                    pipe.multi()
                    pipe.zrem(_key("queue"), raw_id)
                    pipe.hset(key, mapping={
                        "status": "dead", "error_code": "MAX_ATTEMPTS",
                        "error_msg": "max attempts exceeded",
                        "lease_id": "", "lease_expires_at": "",
                        "finished_ts": now, "updated_ts": now, "updated_at": to_iso(now),
                    })
                    pipe.zrem(_key("status", "pending"), raw_id)
                    pipe.zadd(_key("status", "dead"), {raw_id: now})
                    pipe.execute()
                    continue
                lease_id = uuid.uuid4().hex
                pipe.multi()
                pipe.zrem(_key("queue"), raw_id)
                pipe.hset(key, mapping={
                    "status": "running", "lease_id": lease_id,
                    "lease_expires_at": now + ttl, "attempts": attempts + 1,
                    "worker_id": worker_id, "claimed_ts": now,
                    "claimed_at": to_iso(now), "cancel_requested": 0,
                    "error_code": "", "updated_ts": now, "updated_at": to_iso(now),
                })
                pipe.zadd(_key("running"), {raw_id: now + ttl})
                pipe.zrem(_key("status", "pending"), raw_id)
                pipe.zadd(_key("status", "running"), {raw_id: now})
                pipe.execute()
                task = _to_dict(raw)
                task.update({
                    "status": "running", "lease_id": lease_id,
                    "lease_expires_at": now + ttl, "attempts": attempts + 1,
                    "worker_id": worker_id, "claimed_ts": now,
                })
                return task
            except redis.WatchError:
                continue
    return None


def heartbeat(task_id: int, lease_id: str, lease_ttl: Optional[float] = None) -> bool:
    ttl = float(lease_ttl if lease_ttl is not None else settings.lease_ttl_seconds)
    r = _r()
    key = _task_key(task_id)
    now = time.time()
    for _ in range(3):
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if (not raw or raw.get("status") != "running"
                        or raw.get("lease_id") != lease_id):
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.hset(key, mapping={
                    "lease_expires_at": now + ttl,
                    "updated_ts": now, "updated_at": to_iso(now),
                })
                pipe.zadd(_key("running"), {str(task_id): now + ttl})
                pipe.execute()
                return True
            except redis.WatchError:
                continue
    return False


def is_cancel_requested(task_id: int) -> bool:
    return bool(int(_r().hget(_task_key(task_id), "cancel_requested") or 0))


# ── 终态 ────────────────────────────────────────────────────────────────
def _enqueue_callback(r: redis.Redis, task_id: int, url: str, event: str,
                      now: float) -> None:
    cb_id = int(r.incr(_key("cbseq")))
    r.hset(_key("cb", str(cb_id)), mapping={
        "id": cb_id, "task_id": task_id, "url": url, "event": event,
        "status": "pending", "attempts": 0, "next_attempt_ts": now,
        "last_error": "", "created_ts": now, "updated_ts": now,
    })
    r.zadd(_key("cbq"), {str(cb_id): now})


def _finish(task_id: int, status: str, fields: Dict[str, Any],
            lease_id: Optional[str] = None, callback_url: str = "",
            callback_event: str = "") -> bool:
    r = _r()
    key = _task_key(task_id)
    now = time.time()
    mapping = {k: ("" if v is None else v) for k, v in (fields or {}).items()}
    mapping.update({
        "status": status, "lease_id": "", "lease_expires_at": "",
        "cancel_requested": 0, "finished_ts": now,
        "updated_ts": now, "updated_at": to_iso(now),
    })
    cb_id = None
    if callback_url:
        cb_id = int(r.incr(_key("cbseq")))
        mapping["callback_status"] = "pending"
    for _ in range(3):
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if (not raw or raw.get("status") != "running"
                        or (lease_id and raw.get("lease_id")
                            and raw.get("lease_id") != lease_id)):
                    pipe.unwatch()
                    return False
                pipe.multi()
                pipe.hset(key, mapping=mapping)
                pipe.zrem(_key("running"), str(task_id))
                pipe.zrem(_key("status", "running"), str(task_id))
                pipe.zadd(_key("status", status), {str(task_id): now})
                nkey = raw.get("natural_key") or ""
                if nkey:
                    pipe.srem(_key("active", nkey), task_id)
                    if status == "success":
                        pipe.zadd(_key("recent", nkey), {str(task_id): now})
                if cb_id is not None:
                    pipe.hset(_key("cb", str(cb_id)), mapping={
                        "id": cb_id, "task_id": task_id, "url": callback_url,
                        "event": callback_event, "status": "pending",
                        "attempts": 0, "next_attempt_ts": now, "last_error": "",
                        "created_ts": now, "updated_ts": now,
                    })
                    pipe.zadd(_key("cbq"), {str(cb_id): now})
                pipe.execute()
                return True
            except redis.WatchError:
                continue
    return False


def _summary_fields(result_summary: Optional[dict],
                    result_ref: Optional[str]) -> Dict[str, Any]:
    s = result_summary or {}
    return {
        "product_count": int(s.get("product_count", 0) or 0),
        "result": "",
        "result_ref": result_ref or "",
        "partial": 1 if s.get("partial") else 0,
        "missing_pages": json.dumps(s.get("missing_pages") or []),
        "empty_store": 1 if s.get("empty_store") else 0,
    }


def mark_success(task_id: int, result_summary: Optional[dict] = None,
                 lease_id: Optional[str] = None, result_ref: Optional[str] = None,
                 callback_url: str = "") -> bool:
    fields = _summary_fields(result_summary, result_ref)
    fields.update({"error_msg": "", "error_code": ""})
    return _finish(task_id, "success", fields, lease_id, callback_url, "task.success")


def mark_failed(task_id: int, error: str, error_code: str = "INTERNAL",
                lease_id: Optional[str] = None, callback_url: str = "",
                dead: bool = False, result_summary: Optional[dict] = None,
                result_ref: Optional[str] = None) -> bool:
    fields = _summary_fields(result_summary, result_ref)
    fields.update({
        "error_msg": (error or "")[:2000],
        "error_code": error_code or "INTERNAL",
    })
    return _finish(task_id, "dead" if dead else "failed", fields, lease_id,
                   callback_url, "task.failed")


def mark_cancelled(task_id: int, result_summary: Optional[dict] = None,
                   result_ref: Optional[str] = None,
                   lease_id: Optional[str] = None) -> str:
    r = _r()
    key = _task_key(task_id)
    now = time.time()
    with r.pipeline() as pipe:
        try:
            pipe.watch(key)
            raw = pipe.hgetall(key)
            if not raw:
                pipe.unwatch()
                return ""
            if raw.get("status") == "pending":
                fields = _summary_fields(result_summary, result_ref)
                fields.update({"status": "cancelled", "error_msg": "cancelled by user",
                               "error_code": "CANCELLED", "lease_id": "",
                               "lease_expires_at": "", "finished_ts": now,
                               "updated_ts": now, "updated_at": to_iso(now)})
                nkey = raw.get("natural_key") or ""
                pipe.multi()
                pipe.hset(key, mapping=fields)
                pipe.zrem(_key("queue"), str(task_id))
                pipe.zrem(_key("delayed"), str(task_id))
                pipe.zrem(_key("status", "pending"), str(task_id))
                pipe.zadd(_key("status", "cancelled"), {str(task_id): now})
                if nkey:
                    pipe.srem(_key("active", nkey), task_id)
                pipe.execute()
                return "cancelled"
            if raw.get("status") == "running":
                pipe.multi()
                pipe.hset(key, mapping={"cancel_requested": 1, "updated_ts": now,
                                        "updated_at": to_iso(now)})
                pipe.execute()
                return "cancelling"
            pipe.unwatch()
            return ""
        except redis.WatchError:
            return ""


def complete_cancelled(task_id: int, lease_id: str,
                       result_summary: Optional[dict] = None,
                       result_ref: Optional[str] = None) -> bool:
    fields = _summary_fields(result_summary, result_ref)
    fields.update({"error_msg": "cancelled by user", "error_code": "CANCELLED"})
    return _finish(task_id, "cancelled", fields, lease_id)


def requeue_task(task_id: int, error: str = "", wait_seconds: float = 0.0,
                 error_code: str = "", lease_id: Optional[str] = None) -> bool:
    r = _r()
    key = _task_key(task_id)
    now = time.time()
    nb_ts = now + float(wait_seconds) if wait_seconds and wait_seconds > 0 else 0.0
    for _ in range(3):
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if (not raw or raw.get("status") != "running"
                        or (lease_id and raw.get("lease_id")
                            and raw.get("lease_id") != lease_id)):
                    pipe.unwatch()
                    return False
                retry_count = int(raw.get("retry_count") or 0) + 1
                pipe.multi()
                pipe.hset(key, mapping={
                    "status": "pending", "lease_id": "", "lease_expires_at": "",
                    "claimed_at": "", "claimed_ts": "", "worker_id": "",
                    "retry_count": retry_count, "not_before_ts": nb_ts or "",
                    "not_before": to_iso(nb_ts) if nb_ts else "",
                    "error_msg": (error or "")[:2000], "error_code": error_code or "",
                    "updated_ts": now, "updated_at": to_iso(now),
                })
                pipe.zrem(_key("running"), str(task_id))
                pipe.zrem(_key("status", "running"), str(task_id))
                pipe.zadd(_key("status", "pending"), {str(task_id): now})
                if nb_ts:
                    pipe.zadd(_key("delayed"), {str(task_id): nb_ts})
                else:
                    prio = int(raw.get("priority") or 0)
                    created = float(raw.get("created_ts") or now)
                    pipe.zadd(_key("queue"), {str(task_id): _score(prio, created)})
                pipe.execute()
                return True
            except redis.WatchError:
                continue
    return False


def update_callback_status(task_id: int, status: str) -> None:
    _r().hset(_task_key(task_id), mapping={
        "callback_status": (status or "")[:200], "updated_ts": time.time()})


# ── 查询 ────────────────────────────────────────────────────────────────
def get_task(task_id: int) -> Optional[dict]:
    raw = _r().hgetall(_task_key(task_id))
    return _to_dict(raw) if raw else None


def list_tasks(status: Optional[str] = None, limit: int = 50,
               offset: int = 0) -> list:
    r = _r()
    zkey = _key("status", status) if status else _key("all")
    ids = r.zrevrange(zkey, int(offset), int(offset) + int(limit) - 1)
    if not ids:
        return []
    pipe = r.pipeline()
    for raw_id in ids:
        pipe.hmget(_task_key(int(raw_id)), _LIST_COLUMNS)
    rows = pipe.execute()
    out = []
    for vals in rows:
        if not vals or all(v is None for v in vals):
            continue
        out.append(_to_dict(dict(zip(_LIST_COLUMNS, vals))))
    return out


def count_tasks(status: Optional[str] = None) -> int:
    zkey = _key("status", status) if status else _key("all")
    return int(_r().zcard(zkey))


def count_by_status() -> Dict[str, int]:
    r = _r()
    pipe = r.pipeline()
    for s in VALID_STATUSES:
        pipe.zcard(_key("status", s))
    vals = pipe.execute()
    return {s: int(n) for s, n in zip(VALID_STATUSES, vals)}


def find_active_task(natural_key: str) -> Optional[dict]:
    if not natural_key:
        return None
    r = _r()
    ids = r.smembers(_key("active", natural_key)) or set()
    best = None
    for raw_id in ids:
        raw = r.hgetall(_task_key(int(raw_id)))
        if raw and raw.get("status") in ("pending", "running"):
            if best is None or int(raw.get("id") or 0) > int(best.get("id") or 0):
                best = _to_dict(raw)
    return best


def find_recent_success(natural_key: str, mode: Optional[str] = None,
                        within_seconds: int = 0) -> Optional[dict]:
    if not natural_key or within_seconds <= 0:
        return None
    r = _r()
    now = time.time()
    ids = r.zrangebyscore(_key("recent", natural_key),
                          now - float(within_seconds), now)
    for raw_id in reversed(ids):
        raw = r.hgetall(_task_key(int(raw_id)))
        if raw and raw.get("status") == "success":
            return _to_dict(raw)
    return None


# ── 清理 / 自愈 ─────────────────────────────────────────────────────────
def delete_tasks(keep_last: int = 0, statuses: Optional[list] = None) -> int:
    r = _r()
    all_ids = [int(x) for x in r.zrevrange(_key("all"), 0, -1)]
    keep = set(all_ids[:keep_last]) if keep_last > 0 else set()
    deleted = 0
    refs: List[str] = []
    for tid in all_ids:
        if tid in keep:
            continue
        key = _task_key(tid)
        raw = r.hgetall(key)
        if not raw:
            continue
        if statuses and raw.get("status") not in statuses:
            continue
        st = raw.get("status", "pending")
        nkey = raw.get("natural_key") or ""
        ref = raw.get("result_ref") or ""
        if ref:
            refs.append(ref)
        pipe = r.pipeline()
        pipe.delete(key)
        pipe.zrem(_key("all"), str(tid))
        pipe.zrem(_key("status", st), str(tid))
        pipe.zrem(_key("queue"), str(tid))
        pipe.zrem(_key("delayed"), str(tid))
        pipe.zrem(_key("running"), str(tid))
        if nkey:
            pipe.srem(_key("active", nkey), tid)
            pipe.zrem(_key("recent", nkey), str(tid))
        pipe.execute()
        deleted += 1
    if refs:
        try:
            from results import get_result_store
            store = get_result_store()
            for ref in refs:
                store.delete(ref)
        except Exception:
            pass
    return deleted


def reset_expired_leases(max_attempts: Optional[int] = None,
                         stale_timeout_minutes: Optional[int] = None) -> int:
    max_attempts = int(max_attempts if max_attempts is not None
                       else settings.max_attempts)
    stale = float(stale_timeout_minutes if stale_timeout_minutes is not None
                  else settings.stale_timeout_minutes) * 60.0
    r = _r()
    now = time.time()
    expired = [int(x) for x in
               r.zrangebyscore(_key("running"), "-inf", now)]
    # 兼容旧数据：running zset 里 score 缺失/为 0 的行按 claimed_ts 判定
    for raw_id in r.zrange(_key("running"), 0, -1):
        tid = int(raw_id)
        score = r.zscore(_key("running"), raw_id) or 0
        if score and score > 0:
            continue
        raw = r.hgetall(_task_key(tid))
        base = float(raw.get("claimed_ts") or raw.get("updated_ts") or 0)
        if base and (now - base) > stale:
            expired.append(tid)
    handled = 0
    for tid in set(expired):
        key = _task_key(tid)
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if not raw or raw.get("status") != "running":
                    pipe.unwatch()
                    continue
                attempts = int(raw.get("attempts") or 0)
                nkey = raw.get("natural_key") or ""
                pipe.multi()
                pipe.zrem(_key("running"), str(tid))
                pipe.zrem(_key("status", "running"), str(tid))
                if attempts >= max_attempts:
                    pipe.hset(key, mapping={
                        "status": "dead", "error_code": "LEASE_EXPIRED",
                        "error_msg": "lease expired, max attempts reached",
                        "lease_id": "", "lease_expires_at": "", "finished_ts": now,
                        "updated_ts": now, "updated_at": to_iso(now),
                    })
                    pipe.zadd(_key("status", "dead"), {str(tid): now})
                    if nkey:
                        pipe.srem(_key("active", nkey), tid)
                else:
                    pipe.hset(key, mapping={
                        "status": "pending", "lease_id": "", "lease_expires_at": "",
                        "claimed_at": "", "claimed_ts": "", "worker_id": "",
                        "error_code": "LEASE_EXPIRED",
                        "error_msg": "lease expired, requeued",
                        "updated_ts": now, "updated_at": to_iso(now),
                    })
                    pipe.zadd(_key("status", "pending"), {str(tid): now})
                    prio = int(raw.get("priority") or 0)
                    created = float(raw.get("created_ts") or now)
                    pipe.zadd(_key("queue"), {str(tid): _score(prio, created)})
                pipe.execute()
                handled += 1
            except redis.WatchError:
                continue
    return handled


def reset_stale_running(timeout_minutes: int = 60) -> int:
    return reset_expired_leases(stale_timeout_minutes=timeout_minutes)


# ── webhook 发件箱 ──────────────────────────────────────────────────────
def claim_due_callbacks(limit: int = 20) -> list:
    r = _r()
    now = time.time()
    ids = r.zrangebyscore(_key("cbq"), "-inf", now, start=0, num=int(limit))
    out = []
    for raw_id in ids:
        key = _key("cb", raw_id)
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if not raw or raw.get("status") not in ("pending", "sending"):
                    pipe.multi()
                    pipe.zrem(_key("cbq"), raw_id)
                    pipe.execute()
                    continue
                if raw.get("status") == "sending" and \
                        now - float(raw.get("updated_ts") or 0) < 300:
                    pipe.unwatch()
                    continue
                attempts = int(raw.get("attempts") or 0) + 1
                pipe.multi()
                pipe.hset(key, mapping={"status": "sending", "attempts": attempts,
                                        "updated_ts": now})
                pipe.execute()
                d = _to_dict(raw)
                d["attempts"] = attempts
                try:
                    d["id"] = int(d.get("id") or raw_id)
                    d["task_id"] = int(d.get("task_id") or 0)
                except (TypeError, ValueError):
                    pass
                out.append(d)
            except redis.WatchError:
                continue
    return out


def enqueue_callback(task_id: int, url: str, event: str = "task.success",
                     delay_seconds: float = 0.0) -> None:
    """外部（复用/缓存路径）补发回调投递；delay>0 表示等任务终态后再投。"""
    if not url:
        return
    _enqueue_callback(_r(), int(task_id), url, event or "task.success",
                      time.time() + max(0.0, float(delay_seconds)))


def defer_callback(outbox_id: int, delay_seconds: float = 15.0) -> None:
    """任务尚未终态：延迟重投且不消耗重试次数（撤销 claim 时的 attempts+1）。"""
    r = _r()
    key = _key("cb", str(outbox_id))
    raw = r.hgetall(key) or {}
    attempts = max(0, int(raw.get("attempts") or 1) - 1)
    now = time.time()
    when = now + max(1.0, float(delay_seconds))
    r.hset(key, mapping={"status": "pending", "attempts": attempts,
                         "next_attempt_ts": when, "updated_ts": now})
    r.zadd(_key("cbq"), {str(outbox_id): when})


def complete_callback(outbox_id: int) -> None:
    # 保留在 cbq 中以便统计；下一次 claim 扫描会清理已终态条目
    r = _r()
    now = time.time()
    r.hset(_key("cb", str(outbox_id)), mapping={
        "status": "success", "updated_ts": now, "last_error": ""})


def retry_callback(outbox_id: int, error: str, retries: int, base: float) -> str:
    r = _r()
    now = time.time()
    key = _key("cb", str(outbox_id))
    raw = r.hgetall(key) or {}
    attempts = int(raw.get("attempts") or 1)
    if attempts >= max(1, retries):
        r.hset(key, mapping={"status": "dead", "last_error": (error or "")[:500],
                             "updated_ts": now})
        return "dead"
    delay = float(base) * (2 ** max(0, attempts - 1))
    r.hset(key, mapping={"status": "pending", "next_attempt_ts": now + delay,
                         "last_error": (error or "")[:500], "updated_ts": now})
    r.zadd(_key("cbq"), {str(outbox_id): now + delay})
    return "retry"


def outbox_counts() -> Dict[str, int]:
    r = _r()
    counts: Dict[str, int] = {}
    for raw_id in r.zrange(_key("cbq"), 0, -1):
        raw = r.hgetall(_key("cb", raw_id))
        st = raw.get("status") or "unknown"
        counts[st] = counts.get(st, 0) + 1
    return counts


# ── 批量（batch） ───────────────────────────────────────────────────────
def _batch_hash(batch_id) -> str:
    return _key("batch", str(int(batch_id)))


def _ledger_hash(batch_id) -> str:
    return _key("batch", str(int(batch_id)), "items")


def _ledger_parse(raw: Optional[str]) -> dict:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _ledger_insert(r: redis.Redis, batch_id: int, task_id: Optional[int],
                   store_input: str = "", reused: bool = False,
                   cached: bool = False, error: str = "",
                   callback_url: str = "") -> int:
    seq = int(r.hincrby(_batch_hash(batch_id), "ledger_seq", 1))
    r.hset(_ledger_hash(batch_id), str(seq), json.dumps({
        "task_id": int(task_id) if task_id is not None else None,
        "store_input": store_input or "", "reused": bool(reused),
        "cached": bool(cached), "error": error or "",
        "callback_url": callback_url or "", "ts": time.time(),
    }, ensure_ascii=False))
    if task_id is not None:
        r.sadd(_key("tb", str(int(task_id))), int(batch_id))
    return seq


def _ledger_rows(r: redis.Redis, batch_id: int) -> List[tuple]:
    """[(seq, item_dict)]，按 seq 升序。"""
    raw = r.hgetall(_ledger_hash(batch_id)) or {}
    out = []
    for f, v in raw.items():
        try:
            out.append((int(f), _ledger_parse(v)))
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda x: x[0])
    return out


def _ledger_find_task(r: redis.Redis, batch_id: int, task_id: int):
    for seq, d in _ledger_rows(r, batch_id):
        if d.get("task_id") == int(task_id):
            return seq, d
    return None, None


def _ensure_batch_ledger(r: redis.Redis, batch_id: int) -> None:
    """旧数据兼容：zset 里有成员但台账为空 → 按 zset 回填台账。"""
    if r.hlen(_ledger_hash(batch_id)):
        return
    ids = r.zrange(_key("batch", str(int(batch_id)), "tasks"), 0, -1)
    if not ids:
        return
    for raw_id in ids:
        try:
            _ledger_insert(r, batch_id, int(raw_id))
        except (TypeError, ValueError):
            continue


def create_batch(defaults: Optional[dict] = None, callback_url: str = "",
                 total: int = 0) -> int:
    r = _r()
    bid = int(r.incr(_key("batchseq")))
    r.hset(_key("batch", str(bid)), mapping={
        "id": bid, "created_ts": time.time(),
        "defaults": json.dumps(defaults or {}, ensure_ascii=False),
        "callback_url": callback_url or "", "total": int(total or 0),
    })
    return bid


def get_batch(batch_id: int) -> Optional[dict]:
    raw = _r().hgetall(_batch_hash(batch_id))
    if not raw:
        return None
    d = _to_dict(raw)
    try:
        d["defaults"] = json.loads(d.get("defaults") or "{}")
    except Exception:
        d["defaults"] = {}
    return d


def attach_batch_item(batch_id: int, task_id: int, reused: bool = False,
                      cached: bool = False, callback_url: str = "",
                      store_input: str = "") -> int:
    """提交台账关联（redis 版）：新建只更新既有行，复用/缓存追加一行。"""
    r = _r()
    seq, d = _ledger_find_task(r, batch_id, task_id)
    if seq is not None and not (reused or cached):
        if callback_url and not d.get("callback_url"):
            d["callback_url"] = callback_url
            r.hset(_ledger_hash(batch_id), str(seq),
                   json.dumps(d, ensure_ascii=False))
        return int(seq)
    seq = _ledger_insert(r, int(batch_id), task_id, store_input,
                         reused, cached, "", callback_url)
    r.zadd(_key("batch", str(int(batch_id)), "tasks"), {str(task_id): time.time()})
    return seq


def record_batch_rejection(batch_id: int, store_input: str, error: str,
                           callback_url: str = "") -> int:
    return _ledger_insert(_r(), int(batch_id), None, store_input,
                          False, False, (error or "")[:500], callback_url)


def list_batch_tasks(batch_id: int, limit: int = 500, offset: int = 0) -> list:
    r = _r()
    _ensure_batch_ledger(r, batch_id)
    seen, ordered = set(), []
    for _, d in _ledger_rows(r, batch_id):
        tid = d.get("task_id")
        if tid is not None and tid not in seen:
            seen.add(tid)
            ordered.append(int(tid))
    ordered = ordered[int(offset):int(offset) + int(limit)]
    if not ordered:
        return []
    pipe = r.pipeline()
    for tid in ordered:
        pipe.hmget(_task_key(tid), _LIST_COLUMNS)
    rows = pipe.execute()
    return [_to_dict(dict(zip(_LIST_COLUMNS, vals)))
            for vals in rows if vals and not all(v is None for v in vals)]


def batch_summary(batch_id: int) -> dict:
    """台账口径：submitted = accepted + deduped + rejected，total=accepted。

    accepted : 去重后任务数（完成分母）
    deduped  : 被幂等键合并的提交数
    rejected : 被拒条数
    finished : accepted>0 ? done>=accepted : submitted>0
    """
    r = _r()
    _ensure_batch_ledger(r, batch_id)
    rows = _ledger_rows(r, batch_id)
    submitted = len(rows)
    accepted_rows = sum(1 for _, d in rows if d.get("task_id") is not None)
    accepted = len({d.get("task_id") for _, d in rows
                    if d.get("task_id") is not None})
    rejected = submitted - accepted_rows
    deduped = accepted_rows - accepted
    counts = {s: 0 for s in VALID_STATUSES}
    seen = set()
    for _, d in rows:
        tid = d.get("task_id")
        if tid is None or tid in seen:  # 同一任务可有多条提交行，状态只计一次
            continue
        seen.add(tid)
        st = r.hget(_task_key(int(tid)), "status")
        if st in counts:
            counts[st] += 1
    deduped_task_count = sum(counts.values())
    accepted = min(accepted, deduped_task_count) if deduped_task_count else accepted
    done = sum(counts[s] for s in ("success", "failed", "cancelled", "dead"))
    if accepted > 0:
        finished = done >= accepted
    else:
        finished = submitted > 0
    batch = get_batch(batch_id) or {"created_ts": None, "callback_url": ""}
    return {
        "batch_id": int(batch_id),
        "submitted": submitted, "accepted": accepted, "deduped": deduped,
        "rejected": rejected, "total": accepted,
        "done": done, "running": counts["running"], "pending": counts["pending"],
        "counts": counts, "finished": bool(finished),
        "created_ts": batch.get("created_ts"),
        "callback_url": batch.get("callback_url") or "",
    }


def pending_finished_batches(limit: int = 100) -> List[int]:
    r = _r()
    ids = set()
    for key in r.scan_iter(_key("batch", "*"), count=500):
        parts = str(key).split(":")
        if len(parts) == 3:
            try:
                ids.add(int(parts[2]))
            except ValueError:
                pass
    out: List[int] = []
    for bid in sorted(ids, reverse=True)[: max(int(limit), 10) * 5]:
        if str(r.hget(_batch_hash(bid), "completed_emitted") or "") == "1":
            continue
        try:
            s = batch_summary(bid)
        except Exception:
            continue
        if s.get("finished") and (s.get("accepted", 0) + s.get("rejected", 0)) > 0:
            out.append(bid)
        if len(out) >= int(limit):
            break
    return out


def claim_batch_completion(batch_id: int) -> bool:
    r = _r()
    key = _batch_hash(batch_id)
    if not r.exists(key):
        return False
    return bool(r.hsetnx(key, "completed_emitted", "1"))


def find_batches_for_task(task_id: int) -> List[int]:
    members = _r().smembers(_key("tb", str(int(task_id)))) or set()
    out = []
    for m in members:
        try:
            out.append(int(m))
        except (TypeError, ValueError):
            continue
    return out


def batch_rejections(batch_id: int) -> list:
    rows = _ledger_rows(_r(), int(batch_id))
    out = []
    for seq, d in rows:
        if d.get("task_id") is None:
            out.append({"seq": seq, "store_input": d.get("store_input") or "",
                        "error": d.get("error") or "",
                        "callback_url": d.get("callback_url") or "",
                        "created_ts": d.get("ts")})
    return out


# ── worker 心跳 ─────────────────────────────────────────────────────────
def touch_worker(worker_id: str) -> None:
    try:
        r = _r()
        now = time.time()
        r.zadd(_key("workers"), {worker_id: now})
        r.zremrangebyscore(_key("workers"), "-inf", now - 3600)
    except Exception:
        pass


def alive_workers(ttl_seconds: Optional[float] = None) -> List[str]:
    ttl = float(ttl_seconds if ttl_seconds is not None
                else settings.worker_heartbeat_ttl_seconds)
    try:
        r = _r()
        return list(r.zrangebyscore(_key("workers"), time.time() - ttl, "+inf"))
    except Exception:
        return []


def prune_worker_heartbeats(ttl_seconds: Optional[float] = None) -> None:
    try:
        _r().zremrangebyscore(_key("workers"), "-inf", time.time() - 3600)
    except Exception:
        pass


def ping() -> bool:
    try:
        return bool(_r().ping())
    except Exception:
        return False


def replay_task(task_id: int) -> bool:
    """把 dead/failed/cancelled 任务重置为 pending（人工重放）。"""
    r = _r()
    key = _task_key(int(task_id))
    now = time.time()
    for _ in range(3):
        with r.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.hgetall(key)
                if not raw or raw.get("status") not in ("dead", "failed", "cancelled"):
                    pipe.unwatch()
                    return False
                nkey = raw.get("natural_key") or ""
                prio = int(raw.get("priority") or 0)
                created = float(raw.get("created_ts") or now)
                pipe.multi()
                pipe.hset(key, mapping={
                    "status": "pending", "attempts": 0, "retry_count": 0,
                    "lease_id": "", "lease_expires_at": "", "claimed_at": "",
                    "claimed_ts": "", "worker_id": "", "error_msg": "",
                    "error_code": "", "finished_ts": "", "cancel_requested": 0,
                    "not_before_ts": "", "not_before": "", "updated_ts": now,
                    "updated_at": to_iso(now),
                })
                pipe.zrem(_key("status", raw.get("status")), str(task_id))
                pipe.zrem(_key("running"), str(task_id))
                pipe.zrem(_key("queue"), str(task_id))
                pipe.zrem(_key("delayed"), str(task_id))
                pipe.zadd(_key("status", "pending"), {str(task_id): now})
                pipe.zadd(_key("queue"), {str(task_id): _score(prio, created)})
                if nkey:
                    pipe.sadd(_key("active", nkey), task_id)
                pipe.execute()
                return True
            except redis.WatchError:
                continue
    return False
