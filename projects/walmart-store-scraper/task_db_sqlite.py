"""collect_tasks 表：店铺采集任务队列 + 状态机（SQLite 后端）。

调度模型（优化计划书 §3.1）：
    pending ──claim──▶ running ──finish──▶ success / failed / cancelled / dead
       ▲                  │
       └── requeue(延迟) ──┘
    running ──租约过期(reaper)──▶ pending（attempts 超限则 dead）

关键保证：
- 认领用 BEGIN IMMEDIATE 事务：跨进程安全（serve + worker 双进程也不会双认领）；
- 每个 running 任务持有 lease_id（fencing token）+ lease_expires_at（UTC epoch）；
- 心跳续租；终态写入必须带 lease_id —— 防僵尸 worker 覆盖结果；
- 时间比较一律 epoch 秒（见 core.timeutil）；ISO 列仅展示；
- 结果大字段外置 ResultStore，队列行只留 result_ref。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.walmart_config import TASK_DB_FILE
from core.keys import natural_key as make_natural_key
from config.settings import settings
from core.timeutil import to_iso, to_ts
from utils.logger import get_logger

logger = get_logger("task_db")

VALID_STATUSES = ("pending", "running", "success", "failed", "cancelled", "dead")
_TERMINAL = ("success", "failed", "cancelled", "dead")

_lock = threading.RLock()
_local = threading.local()
_init_done = False

# 可写入列白名单（防拼接注入）
_FINISH_FIELDS = {
    "product_count", "result", "result_ref", "error_msg", "error_code",
    "partial", "missing_pages", "empty_store", "callback_status", "attempts",
}

_LIST_COLUMNS = (
    "id, store_input, seller_id, site, natural_key, status, params, product_count, "
    "result_ref, error_msg, error_code, retry_count, attempts, priority, "
    "not_before_ts, callback_status, cancel_requested, partial, missing_pages, "
    "empty_store, worker_id, claimed_at, finished_ts, created_at, created_ts, "
    "updated_at, updated_ts, batch_id"
)


# ── 连接 ────────────────────────────────────────────────────────────────
def _db_path() -> Path:
    return Path(TASK_DB_FILE)


def _conn() -> sqlite3.Connection:
    """每线程一个连接（WAL 下读写并发互不阻塞；写锁由 SQLite 处理）。"""
    c = getattr(_local, "conn", None)
    path = str(_db_path())
    if c is not None and getattr(_local, "path", None) == path:
        return c
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(
        path, timeout=30,
        check_same_thread=False,
        isolation_level=None,   # 手动事务（BEGIN IMMEDIATE）
    )
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA synchronous=NORMAL")
    _local.conn = c
    _local.path = path
    return c


def _close_thread_conn() -> None:
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.close()
        except Exception:
            pass
    _local.conn = None
    _local.path = None


def _iso_now() -> str:
    return to_iso()


def _row_to_dict(row: sqlite3.Row, with_result: bool = False) -> dict:
    d = dict(row)
    if not with_result:
        d.pop("result", None)
    return d


# ── 初始化 / 迁移 ───────────────────────────────────────────────────────
_COLUMNS = [
    ("site", "TEXT NOT NULL DEFAULT 'walmart'"),
    ("natural_key", "TEXT"),
    ("params_digest", "TEXT"),
    ("result_ref", "TEXT"),
    ("error_code", "TEXT"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("not_before_ts", "REAL"),
    ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
    ("partial", "INTEGER NOT NULL DEFAULT 0"),
    ("missing_pages", "TEXT"),
    ("empty_store", "INTEGER NOT NULL DEFAULT 0"),
    ("lease_id", "TEXT"),
    ("lease_expires_at", "REAL"),
    ("worker_id", "TEXT"),
    ("claimed_ts", "REAL"),
    ("finished_ts", "REAL"),
    ("created_ts", "REAL NOT NULL DEFAULT 0"),
    ("updated_ts", "REAL NOT NULL DEFAULT 0"),
    ("batch_id", "INTEGER"),
]


def init_table() -> None:
    global _init_done
    with _lock:
        if _init_done:
            return
        conn = _conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS collect_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    store_input   TEXT NOT NULL,
                    seller_id     TEXT,
                    status        TEXT NOT NULL DEFAULT 'pending',
                    params        TEXT,
                    product_count INTEGER,
                    result        TEXT,
                    error_msg     TEXT,
                    retry_count   INTEGER NOT NULL DEFAULT 0,
                    priority      INTEGER NOT NULL DEFAULT 0,
                    not_before    TEXT,
                    callback_status TEXT,
                    claimed_at    TEXT,
                    created_at    TEXT NOT NULL,
                    updated_at    TEXT NOT NULL
                )
            """)
            cols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(collect_tasks)").fetchall()}
            for name, ddl in _COLUMNS:
                if name not in cols:
                    try:
                        conn.execute(f"ALTER TABLE collect_tasks ADD COLUMN {name} {ddl}")
                        logger.info(f"[TaskDB] 迁移：新增列 {name}")
                    except sqlite3.OperationalError as e:
                        logger.debug(f"[TaskDB] 列 {name} 迁移跳过: {e}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collect_status_id "
                "ON collect_tasks(status, id)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collect_sort "
                "ON collect_tasks(status, priority DESC, id)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collect_lease "
                "ON collect_tasks(status, lease_expires_at)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collect_natural "
                "ON collect_tasks(natural_key, status)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS callback_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    event TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_ts REAL NOT NULL,
                    last_error TEXT,
                    created_ts REAL NOT NULL,
                    updated_ts REAL NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_due "
                "ON callback_outbox(status, next_attempt_ts)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS worker_heartbeats (
                    worker_id TEXT PRIMARY KEY,
                    ts REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_ts REAL NOT NULL,
                    defaults TEXT,
                    callback_url TEXT,
                    total INTEGER NOT NULL DEFAULT 0
                )
            """)
            bcols = {r["name"] for r in conn.execute(
                "PRAGMA table_info(batches)").fetchall()}
            if "completed_emitted" not in bcols:
                try:
                    conn.execute("ALTER TABLE batches ADD COLUMN "
                                 "completed_emitted INTEGER NOT NULL DEFAULT 0")
                    logger.info("[TaskDB] 迁移：batches 新增 completed_emitted")
                except sqlite3.OperationalError:
                    pass
            # 批次提交台账：一条提交一行；task_id 为空 = 被拒；同一 task 可挂多个批次
            conn.execute("""
                CREATE TABLE IF NOT EXISTS batch_items (
                    batch_id INTEGER NOT NULL,
                    seq INTEGER NOT NULL,
                    task_id INTEGER,
                    store_input TEXT,
                    reused INTEGER NOT NULL DEFAULT 0,
                    cached INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    callback_url TEXT,
                    created_ts REAL NOT NULL,
                    PRIMARY KEY (batch_id, seq)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_items_task "
                         "ON batch_items(task_id)")
            _backfill_batch_ledger(conn)
            _backfill(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        _init_done = True


def _backfill(conn: sqlite3.Connection) -> None:
    """旧库补齐 epoch 字段 / natural_key / params_digest（幂等，仅跑缺失行）。"""
    from core.keys import params_digest as compute_digest, natural_key as compute_key

    rows = conn.execute(
        "SELECT id, store_input, seller_id, params, not_before, created_at, "
        "updated_at, created_ts, updated_ts FROM collect_tasks "
        "WHERE created_ts IS NULL OR created_ts=0 OR updated_ts IS NULL OR updated_ts=0 "
        "OR natural_key IS NULL"
    ).fetchall()
    if not rows:
        return
    filled = 0
    for r in rows:
        created_ts = r["created_ts"] or to_ts(r["created_at"]) or 0.0
        updated_ts = r["updated_ts"] or to_ts(r["updated_at"]) or created_ts
        try:
            params = json.loads(r["params"] or "{}")
        except Exception:
            params = {}
        seller = r["seller_id"] or ""
        if not seller:
            import re
            m = re.search(r"seller/(\d+)", r["store_input"] or "")
            seller = m.group(1) if m else (r["store_input"] or "")
        digest = compute_digest(params)
        nkey = compute_key("walmart", seller, digest)
        conn.execute(
            "UPDATE collect_tasks SET created_ts=?, updated_ts=?, params_digest=?, "
            "natural_key=?, site=COALESCE(NULLIF(site,''), 'walmart') WHERE id=?",
            (created_ts, updated_ts, digest, nkey, r["id"]),
        )
        filled += 1
    # 旧 ISO not_before → epoch
    conn.execute(
        "UPDATE collect_tasks SET not_before_ts = "
        "CAST(strftime('%s', replace(substr(not_before,1,19),'T',' ')) AS REAL) "
        "WHERE (not_before_ts IS NULL OR not_before_ts=0) "
        "AND not_before IS NOT NULL AND not_before <> ''"
    )
    # 旧 retry_count → attempts（近似迁移，后续以 attempts 为准）
    conn.execute(
        "UPDATE collect_tasks SET attempts=retry_count "
        "WHERE attempts=0 AND retry_count>0"
    )
    if filled:
        logger.info(f"[TaskDB] 迁移：回填 {filled} 条历史任务的 epoch/键字段")


def _backfill_batch_ledger(conn: sqlite3.Connection) -> None:
    """旧库迁移：把 collect_tasks.batch_id 的关系回填进 batch_items 台账（幂等）。"""
    conn.execute(
        "INSERT INTO batch_items (batch_id, seq, task_id, store_input, "
        "reused, cached, created_ts) "
        "WITH ranked AS ("
        "  SELECT batch_id, id, store_input, "
        "         ROW_NUMBER() OVER (PARTITION BY batch_id ORDER BY id) AS rn "
        "  FROM collect_tasks "
        "  WHERE batch_id IS NOT NULL "
        "    AND batch_id NOT IN (SELECT DISTINCT batch_id FROM batch_items)"
        ") SELECT batch_id, rn, id, store_input, 0, 0, 0 FROM ranked"
    )


# ── 创建 / 认领 ─────────────────────────────────────────────────────────
def create_task(store_input: str, params: Optional[dict] = None,
                seller_id: Optional[str] = None, priority: int = 0,
                not_before: Optional[str] = None, natural_key: Optional[str] = None,
                params_digest: Optional[str] = None, site: str = "walmart",
                batch_id: Optional[int] = None) -> int:
    conn = _conn()
    now = time.time()
    iso = to_iso(now)
    nb_ts = to_ts(not_before) if not_before else None
    if natural_key is None and seller_id:
        if params_digest is None:
            from core.keys import params_digest as compute_digest
            params_digest = compute_digest(params)
        natural_key = make_natural_key(site, seller_id, params_digest)
    cur = conn.execute(
        "INSERT INTO collect_tasks (store_input, seller_id, site, natural_key, "
        "params_digest, params, status, priority, not_before, not_before_ts, "
        "created_at, created_ts, updated_at, updated_ts, batch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)",
        (store_input, seller_id, site, natural_key, params_digest,
         json.dumps(params or {}, ensure_ascii=False), int(priority),
         not_before, nb_ts, iso, now, iso, now, int(batch_id) if batch_id else None),
    )
    task_id = int(cur.lastrowid)
    if batch_id:
        _ledger_insert(conn, int(batch_id), task_id, store_input,
                       reused=False, cached=False)
    return task_id


def claim_next_pending(worker_id: str = "worker", lease_ttl: Optional[float] = None,
                       max_attempts: Optional[int] = None,
                       engine_pref: Optional[str] = None) -> Optional[dict]:
    """原子认领最高优先级 pending 任务（跨进程安全）。

    engine_pref: http=跳过 engine=browser 的任务；browser=只认领 engine=browser。
    """
    ttl = float(lease_ttl if lease_ttl is not None else settings.lease_ttl_seconds)
    max_attempts = int(max_attempts if max_attempts is not None
                       else settings.max_attempts)
    if engine_pref == "http":
        pref_sql = " AND COALESCE(json_extract(params,'$.engine'),'') != 'browser'"
    elif engine_pref == "browser":
        pref_sql = " AND json_extract(params,'$.engine') = 'browser'"
    else:
        pref_sql = ""
    conn = _conn()
    now = time.time()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        return None  # 另一个进程正持有写锁
    try:
        for _ in range(20):
            row = conn.execute(
                "SELECT * FROM collect_tasks WHERE status='pending' "
                "AND (not_before_ts IS NULL OR not_before_ts<=?)" + pref_sql +
                " ORDER BY priority DESC, id ASC LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            attempts = int(row["attempts"] or 0)
            if attempts >= max_attempts:
                conn.execute(
                    "UPDATE collect_tasks SET status='dead', error_code='MAX_ATTEMPTS', "
                    "error_msg='max attempts exceeded', lease_id=NULL, "
                    "lease_expires_at=NULL, finished_ts=?, updated_ts=?, updated_at=? "
                    "WHERE id=? AND status='pending'",
                    (now, now, to_iso(now), row["id"]),
                )
                continue
            lease_id = uuid.uuid4().hex
            cur = conn.execute(
                "UPDATE collect_tasks SET status='running', claimed_at=?, claimed_ts=?, "
                "lease_id=?, lease_expires_at=?, attempts=attempts+1, worker_id=?, "
                "cancel_requested=0, error_code=NULL, updated_at=?, updated_ts=? "
                "WHERE id=? AND status='pending'",
                (to_iso(now), now, lease_id, now + ttl, worker_id,
                 to_iso(now), now, row["id"]),
            )
            if cur.rowcount != 1:
                continue
            conn.execute("COMMIT")
            task = dict(row)
            task.update({
                "status": "running", "lease_id": lease_id,
                "lease_expires_at": now + ttl, "attempts": attempts + 1,
                "worker_id": worker_id, "claimed_ts": now,
            })
            return task
        conn.execute("COMMIT")
        return None
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def heartbeat(task_id: int, lease_id: str, lease_ttl: Optional[float] = None) -> bool:
    ttl = float(lease_ttl if lease_ttl is not None else settings.lease_ttl_seconds)
    now = time.time()
    cur = _conn().execute(
        "UPDATE collect_tasks SET lease_expires_at=?, updated_ts=?, updated_at=? "
        "WHERE id=? AND lease_id=? AND status='running'",
        (now + ttl, now, to_iso(now), task_id, lease_id),
    )
    return cur.rowcount == 1


def is_cancel_requested(task_id: int) -> bool:
    row = _conn().execute(
        "SELECT cancel_requested FROM collect_tasks WHERE id=?", (task_id,)
    ).fetchone()
    return bool(row and row["cancel_requested"])


# ── 终态 ────────────────────────────────────────────────────────────────
def _verify_lease(conn, task_id: int, lease_id: Optional[str]) -> bool:
    row = conn.execute(
        "SELECT status, lease_id FROM collect_tasks WHERE id=?", (task_id,)
    ).fetchone()
    if row is None or row["status"] != "running":
        return False
    if lease_id and row["lease_id"] and row["lease_id"] != lease_id:
        return False
    return True


def _enqueue_callback(conn, task_id: int, url: str, event: str, now: float) -> None:
    conn.execute(
        "INSERT INTO callback_outbox (task_id, url, event, status, attempts, "
        "next_attempt_ts, created_ts, updated_ts) VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)",
        (task_id, url, event, now, now, now),
    )


def _finish(task_id: int, status: str, fields: Dict[str, Any],
            lease_id: Optional[str] = None, callback_url: str = "",
            callback_event: str = "") -> bool:
    conn = _conn()
    now = time.time()
    fields = {k: v for k, v in (fields or {}).items() if k in _FINISH_FIELDS}
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not _verify_lease(conn, task_id, lease_id):
            conn.execute("ROLLBACK")
            return False
        sets = ["status=?", "lease_id=NULL", "lease_expires_at=NULL",
                "cancel_requested=0", "finished_ts=?", "updated_ts=?", "updated_at=?"]
        params: List[Any] = [status, now, now, to_iso(now)]
        for k, v in fields.items():
            sets.append(f"{k}=?")
            params.append(v)
        params.append(task_id)
        conn.execute(
            f"UPDATE collect_tasks SET {', '.join(sets)} WHERE id=?", params)
        if callback_url:
            _enqueue_callback(conn, task_id, callback_url, callback_event, now)
        conn.execute("COMMIT")
        return True
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def _normalize_summary(result_summary: Optional[dict], result_ref: Optional[str],
                       task_id: Optional[int] = None) -> dict:
    """兼容旧调用：result_summary 里若带 products 且未给 result_ref，自动外置大结果。"""
    summary = dict(result_summary or {})
    if result_ref is None and summary.get("products") is not None and task_id:
        try:
            from results import get_result_store
            result_ref = get_result_store().put(int(task_id), summary)
        except Exception:
            result_ref = None
    out = {
        "product_count": int(summary.get("product_count", 0) or 0),
        "result": None,
        "result_ref": result_ref or "",
        "error_msg": None,
        "error_code": None,
        "partial": 1 if summary.get("partial") else 0,
        "missing_pages": json.dumps(summary.get("missing_pages") or []),
        "empty_store": 1 if summary.get("empty_store") else 0,
    }
    return out


def mark_success(task_id: int, result_summary: Optional[dict] = None,
                 lease_id: Optional[str] = None, result_ref: Optional[str] = None,
                 callback_url: str = "") -> bool:
    fields = _normalize_summary(result_summary, result_ref, task_id)
    if callback_url:
        fields["callback_status"] = "pending"
    return _finish(task_id, "success", fields, lease_id, callback_url, "task.success")


def mark_failed(task_id: int, error: str, error_code: str = "INTERNAL",
                lease_id: Optional[str] = None, callback_url: str = "",
                dead: bool = False, result_summary: Optional[dict] = None,
                result_ref: Optional[str] = None) -> bool:
    fields = _normalize_summary(result_summary, result_ref, task_id)
    fields.update({
        "error_msg": (error or "")[:2000],
        "error_code": error_code or "INTERNAL",
    })
    if callback_url:
        fields["callback_status"] = "pending"
    status = "dead" if dead else "failed"
    return _finish(task_id, status, fields, lease_id, callback_url, "task.failed")


def mark_cancelled(task_id: int, result_summary: Optional[dict] = None,
                   result_ref: Optional[str] = None,
                   lease_id: Optional[str] = None) -> str:
    """取消任务。返回 cancelled（pending 直接取消）/ cancelling（running 置标志）/ 空串。"""
    conn = _conn()
    now = time.time()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, cancel_requested FROM collect_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return ""
        if row["status"] == "pending":
            fields = _normalize_summary(result_summary, result_ref, task_id)
            fields.update({"error_msg": "cancelled by user", "error_code": "CANCELLED"})
            sets = ["status='cancelled'", "lease_id=NULL", "lease_expires_at=NULL",
                    "finished_ts=?", "updated_ts=?", "updated_at=?"]
            params: List[Any] = [now, now, to_iso(now)]
            for k, v in fields.items():
                if k in _FINISH_FIELDS:
                    sets.append(f"{k}=?")
                    params.append(v)
            params.append(task_id)
            conn.execute(
                f"UPDATE collect_tasks SET {', '.join(sets)} WHERE id=?", params)
            conn.execute("COMMIT")
            return "cancelled"
        if row["status"] == "running":
            if not row["cancel_requested"]:
                conn.execute(
                    "UPDATE collect_tasks SET cancel_requested=1, updated_ts=?, "
                    "updated_at=? WHERE id=?", (now, to_iso(now), task_id))
            conn.execute("COMMIT")
            return "cancelling"
        conn.execute("COMMIT")
        return ""
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def complete_cancelled(task_id: int, lease_id: str,
                       result_summary: Optional[dict] = None,
                       result_ref: Optional[str] = None) -> bool:
    fields = _normalize_summary(result_summary, result_ref, task_id)
    fields.update({"error_msg": "cancelled by user", "error_code": "CANCELLED"})
    return _finish(task_id, "cancelled", fields, lease_id)


def requeue_task(task_id: int, error: str = "", wait_seconds: float = 0.0,
                 error_code: str = "", lease_id: Optional[str] = None) -> bool:
    conn = _conn()
    now = time.time()
    nb_ts = now + float(wait_seconds) if wait_seconds and wait_seconds > 0 else None
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not _verify_lease(conn, task_id, lease_id):
            conn.execute("ROLLBACK")
            return False
        cur = conn.execute(
            "UPDATE collect_tasks SET status='pending', lease_id=NULL, "
            "lease_expires_at=NULL, claimed_at=NULL, claimed_ts=NULL, worker_id=NULL, "
            "retry_count=retry_count+1, not_before_ts=?, not_before=?, error_msg=?, "
            "error_code=?, updated_ts=?, updated_at=? "
            "WHERE id=? AND status='running'"
            + (" AND lease_id=?" if lease_id else ""),
            (nb_ts, to_iso(nb_ts) if nb_ts else None, (error or "")[:2000],
             error_code or "", now, to_iso(now), task_id,
             *([lease_id] if lease_id else [])),
        )
        conn.execute("COMMIT")
        return cur.rowcount == 1
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def update_callback_status(task_id: int, status: str) -> None:
    now = time.time()
    _conn().execute(
        "UPDATE collect_tasks SET callback_status=?, updated_ts=?, updated_at=? WHERE id=?",
        ((status or "")[:200], now, to_iso(now), task_id),
    )


# ── 查询 ────────────────────────────────────────────────────────────────
def get_task(task_id: int) -> Optional[dict]:
    row = _conn().execute(
        "SELECT * FROM collect_tasks WHERE id=?", (task_id,)
    ).fetchone()
    return _row_to_dict(row, with_result=True) if row else None


def list_tasks(status: Optional[str] = None, limit: int = 50,
               offset: int = 0) -> list:
    sql = f"SELECT {_LIST_COLUMNS} FROM collect_tasks"
    params: List[Any] = []
    if status:
        sql += " WHERE status=?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params += [int(limit), int(offset)]
    return [dict(r) for r in _conn().execute(sql, params).fetchall()]


def count_tasks(status: Optional[str] = None) -> int:
    if status:
        row = _conn().execute(
            "SELECT COUNT(*) FROM collect_tasks WHERE status=?", (status,)
        ).fetchone()
    else:
        row = _conn().execute("SELECT COUNT(*) FROM collect_tasks").fetchone()
    return int(row[0])


def count_by_status() -> Dict[str, int]:
    rows = _conn().execute(
        "SELECT status, COUNT(*) AS n FROM collect_tasks GROUP BY status"
    ).fetchall()
    counts = {s: 0 for s in VALID_STATUSES}
    for r in rows:
        counts[r["status"]] = int(r["n"])
    return counts


def find_active_task(natural_key: str) -> Optional[dict]:
    if not natural_key:
        return None
    row = _conn().execute(
        f"SELECT {_LIST_COLUMNS} FROM collect_tasks WHERE natural_key=? "
        "AND status IN ('pending','running') ORDER BY id DESC LIMIT 1",
        (natural_key,),
    ).fetchone()
    return dict(row) if row else None


def find_recent_success(natural_key: str, mode: Optional[str] = None,
                        within_seconds: int = 0) -> Optional[dict]:
    """近期成功结果复用（natural_key 已包含 mode 等参数，mode 参数仅为兼容）。"""
    if not natural_key or within_seconds <= 0:
        return None
    threshold = time.time() - float(within_seconds)
    row = _conn().execute(
        f"SELECT {_LIST_COLUMNS} FROM collect_tasks WHERE natural_key=? "
        "AND status='success' AND finished_ts IS NOT NULL AND finished_ts>=? "
        "ORDER BY id DESC LIMIT 1",
        (natural_key, threshold),
    ).fetchone()
    return dict(row) if row else None


# ── 清理 / 自愈 ─────────────────────────────────────────────────────────
def delete_tasks(keep_last: int = 0, statuses: Optional[list] = None) -> int:
    conn = _conn()
    where, params = [], []
    if statuses:
        where.append("status IN (%s)" % ",".join("?" * len(statuses)))
        params.extend(statuses)
    if keep_last > 0:
        row = conn.execute(
            "SELECT id FROM collect_tasks ORDER BY id DESC LIMIT 1 OFFSET ?",
            (keep_last,),
        ).fetchone()
        if not row:
            return 0
        where.append("id <= ?")
        params.append(row["id"])
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, result_ref FROM collect_tasks" + sql_where, params
        ).fetchall()
        ids = [r["id"] for r in rows]
        refs = [r["result_ref"] for r in rows if r["result_ref"]]
        if ids:
            conn.execute(
                "DELETE FROM collect_tasks WHERE id IN (%s)" % ",".join("?" * len(ids)),
                ids,
            )
            conn.execute(
                "DELETE FROM callback_outbox WHERE task_id IN (%s)"
                % ",".join("?" * len(ids)),
                ids,
            )
            conn.execute(
                "DELETE FROM batch_items WHERE task_id IN (%s)"
                % ",".join("?" * len(ids)),
                ids,
            )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    if refs:
        try:
            from results import get_result_store
            store = get_result_store()
            for ref in refs:
                store.delete(ref)
        except Exception as e:
            logger.debug(f"[TaskDB] 清理结果文件失败（忽略）: {e}")
    return len(ids)


def reset_expired_leases(max_attempts: Optional[int] = None,
                         stale_timeout_minutes: Optional[int] = None) -> int:
    """回收租约过期的 running 任务（reaper）。返回处理条数。

    兼容迁移期：lease_expires_at 为空且 claimed_ts/updated_ts 早于
    stale_timeout_minutes 的历史 running 行也视为过期。
    """
    max_attempts = int(max_attempts if max_attempts is not None
                       else settings.max_attempts)
    stale = float(stale_timeout_minutes if stale_timeout_minutes is not None
                  else settings.stale_timeout_minutes) * 60.0
    conn = _conn()
    now = time.time()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, attempts, lease_expires_at, claimed_ts, updated_ts "
            "FROM collect_tasks WHERE status='running'"
        ).fetchall()
        expired = []
        for r in rows:
            lease = r["lease_expires_at"]
            if lease is not None and lease > 0:
                if lease < now:
                    expired.append(r)
            else:
                age_base = r["claimed_ts"] or r["updated_ts"] or 0
                if age_base and (now - age_base) > stale:
                    expired.append(r)
        for r in expired:
            if int(r["attempts"] or 0) >= max_attempts:
                conn.execute(
                    "UPDATE collect_tasks SET status='dead', error_code='LEASE_EXPIRED', "
                    "error_msg='lease expired, max attempts reached', lease_id=NULL, "
                    "lease_expires_at=NULL, finished_ts=?, updated_ts=?, updated_at=? "
                    "WHERE id=?", (now, now, to_iso(now), r["id"]),
                )
            else:
                conn.execute(
                    "UPDATE collect_tasks SET status='pending', lease_id=NULL, "
                    "lease_expires_at=NULL, claimed_at=NULL, claimed_ts=NULL, "
                    "worker_id=NULL, error_code='LEASE_EXPIRED', "
                    "error_msg='lease expired, requeued', not_before_ts=NULL, "
                    "updated_ts=?, updated_at=? WHERE id=?",
                    (now, to_iso(now), r["id"]),
                )
        conn.execute("COMMIT")
        return len(expired)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def reset_stale_running(timeout_minutes: int = 60) -> int:
    """兼容旧接口：按 lease 过期回收（timeout_minutes 仅用于遗留行判定）。"""
    return reset_expired_leases(stale_timeout_minutes=timeout_minutes)


# ── webhook 发件箱 ──────────────────────────────────────────────────────
def claim_due_callbacks(limit: int = 20) -> list:
    """认领到期的回调投递（sending 超 5 分钟视为投递进程崩溃，可重领）。"""
    conn = _conn()
    now = time.time()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM callback_outbox WHERE next_attempt_ts<=? AND "
            "(status='pending' OR (status='sending' AND updated_ts<?)) "
            "ORDER BY next_attempt_ts LIMIT ?",
            (now, now - 300, int(limit)),
        ).fetchall()
        for r in rows:
            conn.execute(
                "UPDATE callback_outbox SET status='sending', attempts=attempts+1, "
                "updated_ts=? WHERE id=?", (now, r["id"]),
            )
        conn.execute("COMMIT")
        out = []
        for r in rows:
            d = dict(r)
            d["attempts"] = int(d.get("attempts") or 0) + 1
            out.append(d)
        return out
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def enqueue_callback(task_id: int, url: str, event: str = "task.success",
                     delay_seconds: float = 0.0) -> None:
    """外部（复用/缓存路径）补发回调投递；delay>0 表示等任务终态后再投。"""
    if not url:
        return
    now = time.time() + max(0.0, float(delay_seconds))
    _enqueue_callback(_conn(), int(task_id), url, event or "task.success", now)


def defer_callback(outbox_id: int, delay_seconds: float = 15.0) -> None:
    """任务尚未终态：延迟重投且不消耗重试次数（撤销 claim 时的 attempts+1）。"""
    conn = _conn()
    now = time.time()
    conn.execute(
        "UPDATE callback_outbox SET status='pending', next_attempt_ts=?, "
        "attempts=MAX(0, attempts-1), updated_ts=? WHERE id=?",
        (now + max(1.0, float(delay_seconds)), now, int(outbox_id)))


def complete_callback(outbox_id: int) -> None:
    _conn().execute(
        "UPDATE callback_outbox SET status='success', updated_ts=?, last_error=NULL "
        "WHERE id=?", (time.time(), outbox_id))


def retry_callback(outbox_id: int, error: str, retries: int, base: float) -> str:
    conn = _conn()
    now = time.time()
    row = conn.execute(
        "SELECT attempts FROM callback_outbox WHERE id=?", (outbox_id,)
    ).fetchone()
    attempts = int(row["attempts"] or 1) if row else 1
    if attempts >= max(1, retries):
        conn.execute(
            "UPDATE callback_outbox SET status='dead', last_error=?, updated_ts=? "
            "WHERE id=?", ((error or "")[:500], now, outbox_id))
        return "dead"
    delay = float(base) * (2 ** max(0, attempts - 1))
    conn.execute(
        "UPDATE callback_outbox SET status='pending', next_attempt_ts=?, "
        "last_error=?, updated_ts=? WHERE id=?",
        (now + delay, (error or "")[:500], now, outbox_id))
    return "retry"


def outbox_counts() -> Dict[str, int]:
    rows = _conn().execute(
        "SELECT status, COUNT(*) AS n FROM callback_outbox GROUP BY status"
    ).fetchall()
    return {r["status"]: int(r["n"]) for r in rows}


# ── 批量（batch） ───────────────────────────────────────────────────────
def create_batch(defaults: Optional[dict] = None, callback_url: str = "",
                 total: int = 0) -> int:
    now = time.time()
    cur = _conn().execute(
        "INSERT INTO batches (created_ts, defaults, callback_url, total) "
        "VALUES (?, ?, ?, ?)",
        (now, json.dumps(defaults or {}, ensure_ascii=False),
         callback_url or "", int(total or 0)),
    )
    return int(cur.lastrowid)


def get_batch(batch_id: int) -> Optional[dict]:
    row = _conn().execute("SELECT * FROM batches WHERE id=?", (int(batch_id),)).fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["defaults"] = json.loads(d.get("defaults") or "{}")
    except Exception:
        d["defaults"] = {}
    return d


def _ledger_next_seq(conn, batch_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM batch_items WHERE batch_id=?",
        (int(batch_id),)).fetchone()
    return int(row[0])


def _ledger_insert(conn, batch_id: int, task_id: Optional[int],
                   store_input: str = "", reused: bool = False,
                   cached: bool = False, error: str = "",
                   callback_url: str = "") -> int:
    seq = _ledger_next_seq(conn, batch_id)
    conn.execute(
        "INSERT INTO batch_items (batch_id, seq, task_id, store_input, reused, "
        "cached, error, callback_url, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (int(batch_id), seq,
         int(task_id) if task_id is not None else None,
         store_input or "", 1 if reused else 0, 1 if cached else 0,
         error or "", callback_url or "", time.time()),
    )
    return seq


def attach_batch_item(batch_id: int, task_id: int, reused: bool = False,
                      cached: bool = False, callback_url: str = "",
                      store_input: str = "") -> int:
    """提交台账关联。规则（submitted=提交条数）：

    - 新建任务（reused/cached 均 False）：create_task 已插入该行 → 只更新标记；
    - 复用/缓存命中：追加一行（同批内重复提交同一任务也各占一行）；
    - 跨批次复用：本批次无该任务行 → 插入。
    """
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT seq, reused, cached FROM batch_items "
            "WHERE batch_id=? AND task_id=? ORDER BY seq LIMIT 1",
            (int(batch_id), int(task_id))).fetchone()
        if row and not (reused or cached):
            conn.execute(
                "UPDATE batch_items SET callback_url=COALESCE(NULLIF(?, ''), callback_url) "
                "WHERE batch_id=? AND seq=?",
                (callback_url or "", int(batch_id), row["seq"]))
            conn.execute("COMMIT")
            return int(row["seq"])
        seq = _ledger_insert(conn, batch_id, task_id, store_input,
                             reused, cached, "", callback_url)
        conn.execute("COMMIT")
        return seq
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def record_batch_rejection(batch_id: int, store_input: str, error: str,
                           callback_url: str = "") -> int:
    """被拒条目也留痕（task_id=NULL）。"""
    conn = _conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        seq = _ledger_insert(conn, batch_id, None, store_input,
                             False, False, (error or "")[:500], callback_url)
        conn.execute("COMMIT")
        return seq
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def list_batch_tasks(batch_id: int, limit: int = 500, offset: int = 0) -> list:
    rows = _conn().execute(
        f"SELECT {_LIST_COLUMNS} FROM collect_tasks t "
        "JOIN (SELECT task_id, MIN(seq) AS mseq FROM batch_items "
        "      WHERE batch_id=? AND task_id IS NOT NULL GROUP BY task_id) b "
        "ON t.id=b.task_id ORDER BY b.mseq LIMIT ? OFFSET ?",
        (int(batch_id), int(limit), int(offset)),
    ).fetchall()
    return [dict(r) for r in rows]


def batch_summary(batch_id: int) -> dict:
    """批次计数（台账口径，submitted = accepted + deduped + rejected）：

    submitted : 提交条数
    accepted  : 去重后受理的任务数（完成分母，total 别名）
    deduped   : 被幂等键合并的重复提交数
    rejected  : 被拒条数（入参错误等，留痕可查）
    done      : accepted 中已到终态的任务数
    finished  : accepted>0 ? done>=accepted : submitted>0（全拒即空跑完成）
    """
    batch = get_batch(batch_id) or {"id": int(batch_id), "total": 0}
    conn = _conn()
    agg = conn.execute(
        "SELECT COUNT(*) AS submitted, COUNT(task_id) AS accepted_rows, "
        "COUNT(DISTINCT task_id) AS distinct_tasks "
        "FROM batch_items WHERE batch_id=?", (int(batch_id),)).fetchone()
    submitted = int(agg["submitted"] or 0)
    accepted_rows = int(agg["accepted_rows"] or 0)
    accepted = int(agg["distinct_tasks"] or 0)
    rejected = submitted - accepted_rows
    deduped = accepted_rows - accepted
    rows = conn.execute(
        "SELECT t.status AS status, COUNT(DISTINCT b.task_id) AS n "
        "FROM batch_items b JOIN collect_tasks t ON t.id=b.task_id "
        "WHERE b.batch_id=? AND b.task_id IS NOT NULL GROUP BY t.status",
        (int(batch_id),),
    ).fetchall()
    counts = {s: 0 for s in VALID_STATUSES}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + int(r["n"])
    deduped_task_count = sum(counts.values())
    done = sum(counts[s] for s in _TERMINAL)
    # 任务被删导致台账多余行时，以现存任务为准兜底
    accepted = min(accepted, deduped_task_count) if deduped_task_count else accepted
    rejected = max(0, submitted - accepted_rows)
    if accepted > 0:
        finished = done >= accepted
    else:
        finished = submitted > 0
    return {
        "batch_id": int(batch_id),
        "submitted": submitted,
        "accepted": accepted,
        "deduped": max(0, deduped),
        "rejected": rejected,
        "total": accepted,
        "done": done,
        "running": counts["running"],
        "pending": counts["pending"],
        "counts": counts,
        "finished": bool(finished),
        "created_ts": batch.get("created_ts"),
        "callback_url": batch.get("callback_url") or "",
    }


def pending_finished_batches(limit: int = 100) -> List[int]:
    """尚未发过完成事件的批次中，已达完成判据的批次 ID（供投递器发 batch.completed）。"""
    rows = _conn().execute(
        "SELECT id FROM batches WHERE COALESCE(completed_emitted,0)=0 "
        "ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    out = []
    for r in rows:
        try:
            s = batch_summary(int(r["id"]))
        except Exception:
            continue
        if s.get("finished") and (s.get("accepted", 0) + s.get("rejected", 0)) > 0:
            out.append(int(r["id"]))
    return out


def claim_batch_completion(batch_id: int) -> bool:
    """原子抢占批次完成事件发送权（跨进程只发一次）。"""
    cur = _conn().execute(
        "UPDATE batches SET completed_emitted=1 "
        "WHERE id=? AND COALESCE(completed_emitted,0)=0", (int(batch_id),))
    return cur.rowcount == 1


def find_batches_for_task(task_id: int) -> List[int]:
    rows = _conn().execute(
        "SELECT DISTINCT batch_id FROM batch_items WHERE task_id=?",
        (int(task_id),)).fetchall()
    return [int(r["batch_id"]) for r in rows]


def batch_rejections(batch_id: int) -> list:
    rows = _conn().execute(
        "SELECT seq, store_input, error, callback_url, created_ts FROM batch_items "
        "WHERE batch_id=? AND task_id IS NULL ORDER BY seq",
        (int(batch_id),)).fetchall()
    return [dict(r) for r in rows]


# ── worker 心跳（供 /health/ready 判定） ────────────────────────────────
def touch_worker(worker_id: str) -> None:
    try:
        _conn().execute(
            "INSERT INTO worker_heartbeats (worker_id, ts) VALUES (?, ?) "
            "ON CONFLICT(worker_id) DO UPDATE SET ts=excluded.ts",
            (worker_id, time.time()),
        )
    except Exception:
        pass


def alive_workers(ttl_seconds: Optional[float] = None) -> List[str]:
    ttl = float(ttl_seconds if ttl_seconds is not None else settings.worker_heartbeat_ttl_seconds)
    threshold = time.time() - ttl
    try:
        rows = _conn().execute(
            "SELECT worker_id FROM worker_heartbeats WHERE ts>=?", (threshold,)
        ).fetchall()
        return [r["worker_id"] for r in rows]
    except Exception:
        return []


def prune_worker_heartbeats(ttl_seconds: Optional[float] = None) -> None:
    ttl = float(ttl_seconds if ttl_seconds is not None else settings.worker_heartbeat_ttl_seconds)
    try:
        _conn().execute("DELETE FROM worker_heartbeats WHERE ts<?", (time.time() - ttl * 10,))
    except Exception:
        pass


def ping() -> bool:
    try:
        _conn().execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


def replay_task(task_id: int) -> bool:
    """把 dead/failed/cancelled 任务重置为 pending（人工重放）。"""
    now = time.time()
    cur = _conn().execute(
        "UPDATE collect_tasks SET status='pending', attempts=0, retry_count=0, "
        "lease_id=NULL, lease_expires_at=NULL, claimed_at=NULL, claimed_ts=NULL, "
        "worker_id=NULL, error_msg=NULL, error_code=NULL, finished_ts=NULL, "
        "cancel_requested=0, not_before_ts=NULL, not_before=NULL, updated_at=?, "
        "updated_ts=? WHERE id=? AND status IN ('dead','failed','cancelled')",
        (to_iso(now), now, int(task_id)),
    )
    return cur.rowcount == 1


def _reset_state_for_tests() -> None:
    """测试用：关闭当前线程连接并允许对新 DB 文件重新 init。"""
    global _init_done
    _close_thread_conn()
    _init_done = False
