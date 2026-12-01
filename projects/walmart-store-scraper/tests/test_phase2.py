"""Phase 2 单元测试：自定义过滤 / 自适应节奏 / HTTP 解析 / 视图裁剪 / 重放。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.filters import apply_custom_filters, parse_price  # noqa: E402
from core.pacing import Pacer  # noqa: E402


def test_parse_price_variants():
    assert parse_price("$38.99") == 38.99
    assert parse_price("Now $12.74") == 12.74
    assert parse_price("Options from $36.99") == 36.99
    assert parse_price("$1,299.00") == 1299.0
    assert parse_price("") is None
    assert parse_price("free") is None


def test_custom_filters_and():
    products = [
        {"title": "Rollback Blender", "price": "$20.00", "tags": ["Rollback"],
         "category": "Home"},
        {"title": "Clearance Shirt", "price": "$5.00", "tags": ["Clearance"],
         "category": "Apparel"},
        {"title": "Normal Chair", "price": "$80.00", "tags": [], "category": "Home"},
    ]
    assert len(apply_custom_filters(products)) == 3
    got = apply_custom_filters(products, tags=["Rollback"])
    assert [p["title"] for p in got] == ["Rollback Blender"]
    got = apply_custom_filters(products, exclude_keywords=["shirt"])
    assert len(got) == 2
    got = apply_custom_filters(products, price_min=10, price_max=50)
    assert [p["title"] for p in got] == ["Rollback Blender"]
    got = apply_custom_filters(products, categories=["home"])
    assert len(got) == 2


def test_pacer_bounds_and_adaptation():
    p = Pacer(base=10, floor=5, cap=60, jitter=0, adaptive=True)
    assert p.next_wait() == 10
    p.observe(ok=True)
    p.observe(ok=True)
    p.observe(ok=True)
    assert p.next_wait() == 9  # 3 次干净后降 10%
    p.observe(ok=True, soft=True)
    assert p.next_wait() == 11.25
    p.observe(ok=False)
    assert p.current == 15  # base*1.5
    for _ in range(50):
        p.observe(ok=True)
    assert p.current >= 5


def test_html_parse_and_state():
    from browser.product_extractor import html_page_state, parse_next_data_html
    fx = (Path(__file__).resolve().parent / "fixtures" / "next_data_sample.json")
    payload = fx.read_text(encoding="utf-8")
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{payload}</script></html>'
    data = parse_next_data_html(html)
    assert data and "props" in data
    assert parse_next_data_html("<html>no data</html>") is None
    assert html_page_state("<html><title>Robot or human?</title></html>")[0] == "captcha"
    assert html_page_state('<html><div id="px-captcha"></div></html>')[0] == "captcha"
    assert html_page_state("<html><title>Access Denied</title></html>")[0] == "blocked"
    # 正常页面 JS 里出现 captcha 字样不能误判
    assert html_page_state("<html><title>All Apparel - Walmart.com</title>"
                           "<script>var captcha='x';</script></html>")[0] == "ok"
    assert html_page_state("<html><title>Blocked</title>"
                           "<body>Access Denied</body></html>")[0] == "blocked"


def test_shape_result_views():
    from server import _shape_result
    result = {
        "seller_id": "1", "product_count": 2, "image_urls": ["u1", "u2"],
        "products": [{"title": "a", "image_url": "u1", "price": "$1"},
                     {"title": "b", "image_url": "u2", "price": "$2"}],
        "partial": False, "missing_pages": [], "empty_store": False,
        "cost_seconds": 1.2, "params": {"mode": "all"},
    }
    # meta = 统计摘要小对象（新口径：不再返回 null）
    meta = _shape_result(result, "meta")
    assert meta["product_count"] == 2 and meta["image_count"] == 2
    assert "products" not in meta and meta["cost_seconds"] == 1.2
    urls = _shape_result(result, "urls")
    assert urls["count"] == 2 and urls["image_urls"] == ["u1", "u2"]
    compact = _shape_result(result, "compact")
    assert len(compact["products"]) == 2 and "image_urls" not in compact
    # compact 补齐批量默认视图需要的进度/终态字段
    assert compact["pages_done"] is None and compact["ok"] is None
    assert "finished_at" in compact and "error_code" in compact
    only = _shape_result(result, "full", fields="title,price")
    assert set(only["products"][0].keys()) == {"title", "price"}
    inc = _shape_result(result, "full", include="products")
    assert "image_urls" not in inc and "products" in inc


def test_replay_dead_task_sqlite(tmp_path, monkeypatch):
    import task_db_sqlite
    monkeypatch.setattr(task_db_sqlite, "TASK_DB_FILE", tmp_path / "t.db")
    task_db_sqlite._reset_state_for_tests()
    task_db_sqlite.init_table()
    tid = task_db_sqlite.create_task("123", {}, "123")
    task = task_db_sqlite.claim_next_pending("w", 60, 1)
    task_db_sqlite.mark_failed(tid, "boom", "INTERNAL", task["lease_id"], dead=True)
    assert task_db_sqlite.get_task(tid)["status"] == "dead"
    assert task_db_sqlite.replay_task(tid) is True
    row = task_db_sqlite.get_task(tid)
    assert row["status"] == "pending" and row["attempts"] == 0
    task_db_sqlite._reset_state_for_tests()
