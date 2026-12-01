"""worker 任务处理流程测试（不启动浏览器/代理）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.errors import CollectError, ErrorCode  # noqa: E402
from core.models import CollectOutcome  # noqa: E402

CFG = {"instance_id": "test_a", "cdp_port": 19999,
       "profile_dir": str(Path(__file__).resolve().parent / "_browser_profile")}


def _setup(tmp_path, monkeypatch):
    import task_db_sqlite
    import results
    import results.file_store as fs
    from config.settings import settings
    monkeypatch.setattr(settings, "default_engine", "browser")
    monkeypatch.setattr(task_db_sqlite, "TASK_DB_FILE", tmp_path / "tasks.db")
    task_db_sqlite._reset_state_for_tests()
    task_db_sqlite.init_table()
    results._store = fs.FileResultStore(tmp_path / "results")
    return task_db_sqlite


def _outcome(ok=True, products=None, code=ErrorCode.INTERNAL, detail="x"):
    return CollectOutcome(products=products or [], ok=ok, reason=detail,
                          error_code=code)


def test_success_flow_writes_result_ref(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    tid = db.create_task("123", {"mode": "all"}, "123")
    task = db.claim_next_pending("w1", 120, 3)

    import browser.walmart_store as ws
    import worker
    monkeypatch.setattr(ws, "run_store_collect", lambda *a, **k: _outcome(
        products=[{"title": "T", "image_url": "https://img/1.jpg"}]))
    worker._process_task(task, CFG)

    row = db.get_task(tid)
    assert row["status"] == "success"
    assert row["product_count"] == 1 and row["result_ref"]
    from results import get_result_store
    result = get_result_store().get(row["result_ref"])
    assert result["products"][0]["title"] == "T"
    assert result["image_urls"] == ["https://img/1.jpg"]


def test_retryable_failure_requeues_with_delay(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    tid = db.create_task("123", {}, "123")
    task = db.claim_next_pending("w1", 120, 3)

    import browser.walmart_store as ws
    import worker

    def _boom(*a, **k):
        raise CollectError(ErrorCode.PAGE_TIMEOUT, "page timeout")

    monkeypatch.setattr(ws, "run_store_collect", _boom)
    worker._process_task(task, CFG)

    row = db.get_task(tid)
    assert row["status"] == "pending"
    assert row["error_code"] == "PAGE_TIMEOUT"
    assert row["attempts"] == 1
    assert (row["not_before_ts"] or 0) > 0


def test_non_retryable_exhausts_to_dead(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    tid = db.create_task("123", {}, "123")
    task = db.claim_next_pending("w1", 120, 1)

    import browser.walmart_store as ws
    import worker
    from config.settings import settings
    monkeypatch.setattr(settings, "max_attempts", 1)

    def _boom(*a, **k):
        raise CollectError(ErrorCode.EXTRACT_FAILED, "selector broken")

    monkeypatch.setattr(ws, "run_store_collect", _boom)
    worker._process_task(task, CFG)

    row = db.get_task(tid)
    assert row["status"] == "dead"
    assert row["error_code"] == "EXTRACT_FAILED"


def test_cancel_before_start(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    tid = db.create_task("123", {}, "123")
    task = db.claim_next_pending("w1", 120, 3)
    assert db.mark_cancelled(tid) == "cancelling"

    import browser.walmart_store as ws
    import worker
    called = {"n": 0}

    def _should_not_run(*a, **k):
        called["n"] += 1
        return _outcome()

    monkeypatch.setattr(ws, "run_store_collect", _should_not_run)
    worker._process_task(task, CFG)

    row = db.get_task(tid)
    assert row["status"] == "cancelled"
    assert called["n"] == 0


def test_cancelled_outcome_ends_cancelled(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    tid = db.create_task("123", {}, "123")
    task = db.claim_next_pending("w1", 120, 3)

    import browser.walmart_store as ws
    import worker
    monkeypatch.setattr(ws, "run_store_collect", lambda *a, **k: CollectOutcome(
        products=[{"title": "T", "image_url": "u"}], ok=False, cancelled=True,
        partial=True, error_code=ErrorCode.CANCELLED))

    worker._process_task(task, CFG)
    row = db.get_task(tid)
    assert row["status"] == "cancelled"
    assert row["product_count"] == 1


def test_success_enqueues_callback_outbox(tmp_path, monkeypatch):
    db = _setup(tmp_path, monkeypatch)
    params = {"mode": "all", "callback_url": "https://example.com/hook"}
    tid = db.create_task("123", params, "123")
    task = db.claim_next_pending("w1", 120, 3)

    import browser.walmart_store as ws
    import worker
    monkeypatch.setattr(ws, "run_store_collect",
                        lambda *a, **k: _outcome(products=[{"title": "T",
                                                            "image_url": "u"}]))
    worker._process_task(task, CFG)

    rows = db.claim_due_callbacks(limit=10)
    assert len(rows) == 1 and rows[0]["task_id"] == tid
    assert rows[0]["url"] == "https://example.com/hook"
