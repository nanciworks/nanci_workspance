"""批次生命周期回归：缓存复用完成判据、计数口径、复用事件/回调、数据质量字段。

覆盖 2026-11-13 报告中的 P0/P1：
- 批次命中缓存后 done>=accepted、results/images 非空；
- submitted/accepted/deduped/rejected 四桶与 total=accepted；
- task.reused / batch.completed 事件、复用回调入 outbox；
- error.code 语义码、req_ 前缀、未知字段 422；
- price_value/currency、promo_tags/delivery_badges；
- 带过滤任务不再误报 low_product_count。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TOKEN = "test-token"


class _MemStore:
    """内存 ResultStore，避免测试写生产 data/results。"""

    def __init__(self):
        self.data = {}

    def put(self, task_id, payload):
        ref = f"mem:{task_id}"
        self.data[ref] = payload
        return ref

    def get(self, ref):
        return self.data.get(ref)

    def delete(self, ref):
        self.data.pop(ref, None)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import task_db_sqlite
    import results

    store = _MemStore()
    monkeypatch.setattr(results, "get_result_store", lambda: store)
    monkeypatch.setattr(task_db_sqlite, "TASK_DB_FILE", tmp_path / "tasks.db")
    task_db_sqlite._reset_state_for_tests()

    import server
    monkeypatch.setattr(server, "API_TOKEN", TOKEN)
    monkeypatch.setattr(server.settings, "serve_worker", False)
    monkeypatch.setattr(server.settings, "rate_limit_per_min", 0)
    monkeypatch.setattr(server.settings, "queue_max_depth", 0)
    with TestClient(server.app) as c:
        c._mem_store = store  # type: ignore[attr-defined]
        yield c
    task_db_sqlite._reset_state_for_tests()


def _headers() -> dict:
    return {"X-Token": TOKEN}


def _complete_first_task(client, body: dict) -> int:
    """通过 API 建任务 → 手动认领并写成功（无 worker），返回 task_id。"""
    import task_db_sqlite as db

    r = client.post("/api/walmart/collect", json=body, headers=_headers())
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    task = db.claim_next_pending("tester", 60, 3)
    assert task and task["id"] == tid
    db.mark_success(
        tid,
        {"product_count": 2,
         "products": [
             {"title": "Owl Ornament", "image_url": "https://img/1.jpg",
              "product_url": "https://walmart.com/ip/owl/1",
              "price": "Now $29.24", "price_value": 29.24, "currency": "USD",
              "tags": ["Rollback", "Mon, Nov 16"],
              "promo_tags": ["Rollback"], "delivery_badges": ["Mon, Nov 16"]},
             {"title": "Bear Ornament", "image_url": "https://img/2.jpg",
              "product_url": "https://walmart.com/ip/bear/2",
              "price": "$38.99", "price_value": 38.99, "currency": "USD",
              "tags": ["Save with"], "promo_tags": ["Save with"],
              "delivery_badges": []},
         ],
         "image_urls": ["https://img/1.jpg", "https://img/2.jpg"]},
        task["lease_id"],
    )
    return tid


def _events(client, prefix: str = "") -> list:
    r = client.get("/api/walmart/events/recent",
                   params={"limit": 500, "prefix": prefix}, headers=_headers())
    assert r.status_code == 200
    return r.json()["items"]


def _new_events(client, known_ids: set, prefix: str = "") -> list:
    return [e for e in _events(client, prefix) if e.get("id") not in known_ids]


def test_cached_reuse_batch_completes(client):
    body = {"store_url": "101078127", "max_pages": 1, "engine": "http"}
    tid = _complete_first_task(client, body)

    known = {e.get("id") for e in _events(client)}
    r = client.post("/api/v1/walmart/collect/batch", headers=_headers(), json={
        "items": [{"store_url": "101078127"}],
        "defaults": {"max_pages": 1, "engine": "http"},
    })
    assert r.status_code == 202, r.text
    data = r.json()
    item = data["items"][0]
    assert item["reused"] is True and item["cached"] is True
    assert item["task_id"] == tid
    bid = data["batch_id"]

    g = client.get(f"/api/v1/walmart/batch/{bid}", headers=_headers()).json()
    s = g["summary"]
    assert s["submitted"] == 1 and s["accepted"] == 1
    assert s["deduped"] == 0 and s["rejected"] == 0
    assert s["done"] == 1 and s["total"] == 1 and s["finished"] is True
    assert len(g["items"]) == 1 and g["items"][0]["id"] == tid

    res = client.get(f"/api/v1/walmart/batch/{bid}/results",
                     headers=_headers()).json()
    assert len(res["items"]) == 1
    assert res["items"][0]["result"]["product_count"] == 2

    imgs = client.get(f"/api/v1/walmart/batch/{bid}/images",
                      params={"format": "json"}, headers=_headers()).json()
    assert imgs["count"] == 2

    evs = _new_events(client, known)
    assert any(e.get("event") == "task.reused" and e.get("batch_id") == bid
               for e in evs)
    assert any(e.get("event") == "batch.completed" and e.get("batch_id") == bid
               for e in evs)


def test_batch_summary_buckets(client):
    r = client.post("/api/v1/walmart/collect/batch", headers=_headers(), json={
        "items": [
            {"store_url": "111111", "view": "meta"},   # 与下一条仅 view 不同
            {"store_url": "111111"},
            {"store_url": "222222", "mode": "custom"},  # 缺过滤参数 → 被拒
        ],
        "defaults": {"max_pages": 1},
    })
    assert r.status_code == 202, r.text
    data = r.json()
    assert data["submitted"] == 3
    assert data["accepted"] == 1      # 去重后任务数（完成分母）
    assert data["deduped"] == 1
    assert data["rejected"] == 1
    assert data["total"] == 1
    bid = data["batch_id"]
    assert data["items"][2].get("error")

    g = client.get(f"/api/v1/walmart/batch/{bid}", headers=_headers()).json()
    s = g["summary"]
    assert s["submitted"] == 3
    assert s["accepted"] == 1
    assert s["deduped"] == 1
    assert s["rejected"] == 1
    assert s["total"] == 1          # 完成分母 = accepted（去重任务数）
    assert s["finished"] is False   # 任务仍是 pending
    assert len(g["rejected_items"]) == 1
    assert "custom" in g["rejected_items"][0]["error"]


def test_reuse_enqueues_callback(client):
    tid = _complete_first_task(client, {"store_url": "333333", "max_pages": 1})
    r = client.post("/api/v1/walmart/collect/batch", headers=_headers(), json={
        "items": [{"store_url": "333333"}],
        "defaults": {"max_pages": 1},
        "callback_url": "https://example.com/hook",
    })
    assert r.status_code == 202, r.text
    assert r.json()["items"][0]["cached"] is True

    import task_db_sqlite as db
    rows = db.claim_due_callbacks(limit=10)
    mine = [x for x in rows if x["task_id"] == tid]
    assert mine, "缓存复用应补挂回调投递"
    assert mine[0]["url"] == "https://example.com/hook"
    assert mine[0]["event"] == "task.success"


def test_error_semantics_and_request_id(client):
    r = client.post("/api/walmart/collect", json={"store_url": ""},
                    headers=_headers())
    assert r.status_code == 400
    err = r.json()["error"]
    assert err["code"] == "INVALID_INPUT"
    assert err["http_status"] == 400
    assert err["request_id"].startswith("req_")

    r2 = client.post("/api/walmart/collect",
                     json={"store_url": "123456", "bogus_field": 1},
                     headers=_headers())
    assert r2.status_code == 422
    assert r2.json()["error"]["code"] == "VALIDATION_ERROR"

    r3 = client.post("/api/walmart/collect/validate", json={"items": ["123"]},
                     headers=_headers())
    assert r3.status_code == 200
    assert r3.json()["ok"] is False
    assert "task_type=lookup" in " ".join(r3.json()["errors"])


def test_cancel_v1_alias(client):
    tid = client.post("/api/walmart/collect",
                      json={"store_url": "777777", "max_pages": 1},
                      headers=_headers()).json()["task_id"]
    r = client.delete(f"/api/v1/walmart/tasks/{tid}", headers=_headers())
    assert r.status_code == 200 and r.json()["state"] == "cancelled"


def test_price_and_badge_split():
    from browser.product_extractor import extract_products_from_data

    data = {"props": {"pageProps": {"initialData": {"itemStacks": [{
        "items": [{
            "usItemId": "1",
            "name": "Owl Ornament",
            "imageInfo": {"thumbnailUrl": "https://i5.walmartimages.com/a.jpeg"},
            "canonicalUrl": "/ip/Owl/1",
            "priceInfo": {"currentPrice": {"price": "29.24",
                                           "currencyCode": "USD"},
                          "linePriceDisplay": "Now $29.24"},
            "badges": {"tags": ["Save with", "Shipping, arrives",
                                "Mon, Nov 16", "Rollback"]},
            "catalogSellerId": "101078127",
        }],
        "count": 1,
    }]}}}}
    pl = extract_products_from_data(data, "101078127", 1)
    assert len(pl) == 1
    p = pl[0]
    assert p["price"] == "Now $29.24"          # 原展示串保留
    assert p["price_value"] == 29.24           # 数值化价格
    assert p["currency"] == "USD"
    assert "Rollback" in p["promo_tags"]
    assert "Save with" in p["promo_tags"]
    assert "Mon, Nov 16" in p["delivery_badges"]      # 送达日期不再是促销标签
    assert "Shipping, arrives" in p["delivery_badges"]


def test_quality_filtered_not_warned():
    from core.quality import evaluate_quality

    products = [{"image_url": "u", "price": "$1", "product_url": f"p{i}"}
                for i in range(7)]
    filtered = evaluate_quality(
        {"products": products, "ok": True,
         "params": {"mode": "custom", "exclude_clothing": True}},
        {"status": "success"})
    assert filtered["filtered"] is True
    assert "low_product_count" not in filtered["flags"]
    assert filtered["level"] == "ok"

    plain = evaluate_quality(
        {"products": products, "ok": True, "params": {}},
        {"status": "success"})
    assert plain["filtered"] is False
    assert "low_product_count" in plain["flags"]
    assert plain["level"] == "warn"


def test_dispatcher_emits_batch_completed_once(client):
    import threading

    import task_db_sqlite as db
    from scheduling.outbox import CallbackDispatcher

    known = {e.get("id") for e in _events(client)}
    bid = db.create_batch({}, "", 1)
    db.create_task("444000", {}, "444000", batch_id=bid)
    task = db.claim_next_pending("tester", 60, 3)
    db.mark_success(task["id"], {"product_count": 1}, task["lease_id"], None)

    d = CallbackDispatcher(threading.Event())
    d._check_batches()
    done = [e for e in _new_events(client, known)
            if e.get("event") == "batch.completed" and e.get("batch_id") == bid]
    assert len(done) == 1

    d._check_batches()  # 已发过，不应重复
    done2 = [e for e in _new_events(client, known)
             if e.get("event") == "batch.completed" and e.get("batch_id") == bid]
    assert len(done2) == 1


def test_sync_wait_on_cache_hit_returns_200(client):
    body = {"store_url": "555000", "max_pages": 1}
    _complete_first_task(client, body)
    r = client.get("/api/walmart/collect",
                   params={"store_url": "555000", "max_pages": 1,
                           "wait_seconds": 1},
                   headers=_headers())
    assert r.status_code == 200
    assert r.json()["status"] == "success"


def test_image_proxy_url_allowlist():
    from fastapi import HTTPException as FE
    import server

    ok = "https://i5.walmartimages.com/seo/a.jpeg?odnHeight=576"
    assert server._check_image_url(ok) == ok
    for bad in ("http://127.0.0.1/a.jpeg", "file:///etc/passwd",
                "https://evil.com/a.jpg",
                "https://walmartimages.com.evil.com/a.jpg", ""):
        try:
            server._check_image_url(bad)
        except FE:
            continue
        raise AssertionError(f"should reject: {bad!r}")
