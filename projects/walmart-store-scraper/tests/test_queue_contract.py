"""队列后端契约测试：同一套用例跑 SQLite 与 fakeredis。

覆盖：优先级/FIFO、租约心跳、fencing、租约回收、延迟回队、取消、
幂等查询、计数、发件箱。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(params=["sqlite", "redis"])
def backend(request, tmp_path, monkeypatch):
    if request.param == "sqlite":
        import task_db_sqlite as db
        monkeypatch.setattr(db, "TASK_DB_FILE", tmp_path / "tasks.db")
        db._reset_state_for_tests()
        db.init_table()
        yield db, "sqlite"
        db._reset_state_for_tests()
    else:
        import fakeredis
        import redis_task_db as db
        client = fakeredis.FakeRedis(decode_responses=True)
        db.set_client(client)
        db.init_table()
        yield db, "redis"
        client.flushall()
        db.set_client(None)


def _expire_lease(db, name: str, task_id: int) -> None:
    past = time.time() - 5
    if name == "sqlite":
        conn = db._conn()
        conn.execute("UPDATE collect_tasks SET lease_expires_at=? WHERE id=?",
                     (past, task_id))
    else:
        db._r().hset(db._task_key(task_id), mapping={"lease_expires_at": past})
        db._r().zadd(db._key("running"), {str(task_id): past})


def test_priority_and_fifo(backend):
    db, name = backend
    low = db.create_task("100", {"mode": "all"}, "100", priority=0)
    high = db.create_task("200", {"mode": "all"}, "200", priority=100)
    mid = db.create_task("300", {"mode": "all"}, "300", priority=50)
    t1 = db.claim_next_pending("w1", 120, 3)
    t2 = db.claim_next_pending("w2", 120, 3)
    t3 = db.claim_next_pending("w3", 120, 3)
    assert [t1["id"], t2["id"], t3["id"]] == [high, mid, low]
    assert t1["lease_id"] and t1["lease_expires_at"] > time.time()


def test_heartbeat_and_fencing(backend):
    db, name = backend
    tid = db.create_task("100", {}, "100")
    task = db.claim_next_pending("w1", 120, 3)
    assert db.heartbeat(tid, task["lease_id"], 120) is True
    assert db.heartbeat(tid, "wrong-lease", 120) is False
    assert db.mark_success(tid, {"product_count": 1}, "wrong-lease",
                           "file:1") is False
    assert db.mark_success(tid, {"product_count": 1}, task["lease_id"],
                           "file:1") is True
    row = db.get_task(tid)
    assert row["status"] == "success"
    assert row["result_ref"] == "file:1"


def test_lease_expiry_requeues_and_recovers(backend):
    db, name = backend
    tid = db.create_task("100", {}, "100")
    task = db.claim_next_pending("w1", 120, 3)
    _expire_lease(db, name, tid)
    handled = db.reset_expired_leases(max_attempts=3)
    assert handled == 1
    row = db.get_task(tid)
    assert row["status"] == "pending"
    assert row["error_code"] == "LEASE_EXPIRED"
    # 旧 worker 的写回被 fencing 拒绝
    assert db.mark_failed(tid, "late", "INTERNAL", task["lease_id"]) is False
    again = db.claim_next_pending("w2", 120, 3)
    assert again and again["id"] == tid and again["attempts"] == 2


def test_max_attempts_to_dead(backend):
    db, name = backend
    tid = db.create_task("100", {}, "100")
    first = db.claim_next_pending("w1", 120, 1)
    assert first["id"] == tid
    db.requeue_task(tid, "retry", 0, "INTERNAL", first["lease_id"])
    assert db.claim_next_pending("w2", 120, 1) is None
    row = db.get_task(tid)
    assert row["status"] == "dead"
    assert row["error_code"] == "MAX_ATTEMPTS"


def test_delayed_requeue_not_claimable_until_due(backend):
    db, name = backend
    tid = db.create_task("100", {}, "100")
    task = db.claim_next_pending("w1", 120, 3)
    assert db.requeue_task(tid, "pool empty", 120, "POOL_EXHAUSTED",
                           task["lease_id"]) is True
    assert db.claim_next_pending("w2", 120, 3) is None
    # 直接把到期时间改到过去，验证促醒后可认领
    if name == "sqlite":
        conn = db._conn()
        conn.execute("UPDATE collect_tasks SET not_before_ts=? WHERE id=?",
                     (time.time() - 1, tid))
    else:
        db._r().hset(db._task_key(tid), mapping={"not_before_ts": time.time() - 1})
        db._r().zadd(db._key("delayed"), {str(tid): time.time() - 1})
    got = db.claim_next_pending("w3", 120, 3)
    assert got and got["id"] == tid


def test_cancel_pending_and_running(backend):
    db, name = backend
    pending_id = db.create_task("100", {}, "100")
    assert db.mark_cancelled(pending_id) == "cancelled"
    assert db.get_task(pending_id)["status"] == "cancelled"
    assert db.claim_next_pending("w1", 120, 3) is None

    running_id = db.create_task("200", {}, "200")
    task = db.claim_next_pending("w1", 120, 3)
    assert db.mark_cancelled(task["id"]) == "cancelling"
    assert db.is_cancel_requested(task["id"]) is True
    assert db.complete_cancelled(task["id"], task["lease_id"],
                                 {"product_count": 2}, "file:9") is True
    row = db.get_task(task["id"])
    assert row["status"] == "cancelled"
    assert row["product_count"] == 2


def test_idempotency_queries(backend):
    db, name = backend
    nkey = "n" * 64
    tid = db.create_task("100", {"mode": "all"}, "100",
                         natural_key=nkey, params_digest="d" * 64)
    assert db.find_active_task(nkey)["id"] == tid
    task = db.claim_next_pending("w1", 120, 3)
    db.mark_success(tid, {"product_count": 3}, task["lease_id"], "file:1")
    assert db.find_active_task(nkey) is None
    cached = db.find_recent_success(nkey, within_seconds=3600)
    assert cached and cached["id"] == tid
    assert db.find_recent_success(nkey, within_seconds=0) is None


def test_counts_and_listing(backend):
    db, name = backend
    db.create_task("100", {}, "100")
    db.create_task("200", {}, "200")
    task = db.claim_next_pending("w1", 120, 3)
    db.mark_success(task["id"], {"product_count": 1}, task["lease_id"], "file:1")
    counts = db.count_by_status()
    assert counts["pending"] == 1 and counts["success"] == 1
    items = db.list_tasks(limit=10)
    assert len(items) == 2
    assert "result" not in items[0]


def test_callback_outbox(backend):
    db, name = backend
    tid = db.create_task("100", {}, "100")
    task = db.claim_next_pending("w1", 120, 3)
    assert db.mark_success(tid, {"product_count": 1}, task["lease_id"], "file:1",
                           callback_url="http://example.com/hook") is True
    rows = db.claim_due_callbacks(limit=10)
    assert len(rows) == 1 and rows[0]["task_id"] == tid
    db.retry_callback(rows[0]["id"], "boom", retries=3, base=10)
    counts = db.outbox_counts()
    assert counts.get("pending") == 1
    rows2 = db.claim_due_callbacks(limit=10)
    # next_attempt 在未来，不应立即再次领取
    assert rows2 == []
    db.complete_callback(rows[0]["id"])
    assert db.outbox_counts().get("success") == 1


def test_delete_tasks(backend):
    db, name = backend
    ids = [db.create_task(str(i), {}, str(i)) for i in range(5)]
    deleted = db.delete_tasks(keep_last=2)
    assert deleted == 3
    assert db.count_tasks() == 2
    remaining = {t["id"] for t in db.list_tasks(limit=10)}
    assert remaining == set(ids[-2:])


def test_batch_flow(backend):
    db, name = backend
    bid = db.create_batch({"max_pages": 1}, "", 2)
    tid1 = db.create_task("111", {}, "111", batch_id=bid)
    tid2 = db.create_task("222", {}, "222", batch_id=bid)
    summary = db.batch_summary(bid)
    assert summary["total"] == 2 and summary["pending"] == 2
    tasks = db.list_batch_tasks(bid)
    assert [t["id"] for t in tasks] == [tid1, tid2]
    task = db.claim_next_pending("w", 120, 3)
    db.mark_success(task["id"], {"product_count": 1}, task["lease_id"], "file:1")
    summary = db.batch_summary(bid)
    assert summary["done"] == 1 and summary["pending"] == 1


def test_batch_reuse_ledger_and_completion(backend):
    """复用提交各占一行台账；accepted=去重任务数；完成事件跨进程只 claim 一次。"""
    db, name = backend
    bid = db.create_batch({}, "", 3)
    tid = db.create_task("111", {}, "111", batch_id=bid)
    # 同批重复提交同一任务（复用命中）→ 追加一行，不覆盖
    db.attach_batch_item(bid, tid, reused=True, cached=True)
    db.record_batch_rejection(bid, "222", "invalid seller")
    s = db.batch_summary(bid)
    assert s["submitted"] == 3
    assert s["accepted"] == 1          # 去重任务数
    assert s["deduped"] == 1           # 被合并的提交
    assert s["rejected"] == 1
    assert s["total"] == 1 and s["finished"] is False
    assert len(db.batch_rejections(bid)) == 1
    assert [t["id"] for t in db.list_batch_tasks(bid)] == [tid]
    assert db.find_batches_for_task(tid) == [bid]

    task = db.claim_next_pending("w", 120, 3)
    db.mark_success(task["id"], {"product_count": 1}, task["lease_id"], "file:1")
    s = db.batch_summary(bid)
    assert s["done"] == 1 and s["finished"] is True
    assert bid in db.pending_finished_batches()
    assert db.claim_batch_completion(bid) is True
    assert db.claim_batch_completion(bid) is False
    assert bid not in db.pending_finished_batches()
