"""提交前校验 / 结果质量判定 / 异常查询 API（离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TOKEN = "test-token"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import task_db_sqlite

    monkeypatch.setattr(task_db_sqlite, "TASK_DB_FILE", tmp_path / "tasks.db")
    task_db_sqlite._reset_state_for_tests()

    import server
    monkeypatch.setattr(server, "API_TOKEN", TOKEN)
    monkeypatch.setattr(server.settings, "serve_worker", False)
    monkeypatch.setattr(server.settings, "rate_limit_per_min", 0)
    monkeypatch.setattr(server.settings, "queue_max_depth", 0)
    with TestClient(server.app) as c:
        yield c
    task_db_sqlite._reset_state_for_tests()


def _h() -> dict:
    return {"X-Token": TOKEN}


# ---------------------------------------------------------------- 输入校验
def test_store_input_accepts_url_and_id():
    from core.validation import validate_store_input

    a = validate_store_input("https://www.walmart.com/seller/101078127/cp/shopall")
    assert a["ok"] and a["seller_id"] == "101078127"
    assert a["normalized_url"].endswith("/seller/101078127/cp/shopall")
    b = validate_store_input("101078127")
    assert b["ok"] and b["seller_id"] == "101078127"
    c = validate_store_input("www.walmart.com/seller/101078127/cp/shopall")
    assert c["ok"] and c["seller_id"] == "101078127"


def test_store_input_rejects_foreign_host_and_missing_id():
    from core.validation import validate_store_input

    assert validate_store_input("https://example.com/seller/101078127")["ok"] is False
    r = validate_store_input("https://www.walmart.com/ip/123456")
    assert r["ok"] is False and r["errors"]
    assert validate_store_input("")["ok"] is False


def test_store_input_warns_on_query():
    from core.validation import validate_store_input

    r = validate_store_input(
        "https://www.walmart.com/seller/101078127/cp/shopall?utm_source=x")
    assert r["ok"] and any("查询参数" in w for w in r["warnings"])


# ---------------------------------------------------------------- 质量判定
def _result(**kw):
    base = {"ok": True, "products": [], "empty_store": False,
            "partial": False, "missing_pages": [], "pages_done": 1,
            "error_code": ""}
    base.update(kw)
    return base


def test_quality_ok():
    from core.quality import evaluate_quality

    products = [{"title": f"p{i}", "image_url": "u", "price": "$1",
                 "product_url": f"/ip/{i}"} for i in range(20)]
    q = evaluate_quality(_result(products=products), {"status": "success"})
    assert q["level"] == "ok" and q["score"] == 100


def test_quality_warn_cases():
    from core.quality import evaluate_quality

    q = evaluate_quality(_result(empty_store=True), {"status": "success"})
    assert q["level"] == "warn" and "empty_store" in q["flags"]

    products = [{"title": f"p{i}", "image_url": "", "price": "",
                 "product_url": f"/ip/{i}"} for i in range(20)]
    q2 = evaluate_quality(_result(products=products), {"status": "success"})
    assert q2["level"] == "warn"
    assert "low_image_ratio" in q2["flags"]
    assert "low_price_ratio" in q2["flags"]


def test_quality_bad_on_failure_and_zero_products():
    from core.quality import evaluate_quality

    q = evaluate_quality(_result(ok=False, error_code="BLOCKED"),
                         {"status": "failed"})
    assert q["level"] == "bad" and "task_failed" in q["flags"]
    q2 = evaluate_quality(_result(products=[]), {"status": "success"})
    assert q2["level"] == "bad" and "zero_products" in q2["flags"]


# ---------------------------------------------------------------- API
def test_validate_endpoint_ok(client):
    r = client.post("/api/walmart/collect/validate", headers=_h(), json={
        "store_url": "https://www.walmart.com/seller/101078127/cp/shopall",
        "engine": "http", "max_pages": 2,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["store"]["seller_id"] == "101078127"
    assert d["duplicate"]["active_task_id"] is None


def test_validate_endpoint_reports_errors(client):
    r = client.post("/api/walmart/collect/validate", headers=_h(), json={
        "store_url": "https://example.com/seller/101078127",
    })
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is False and d["errors"]


def test_validate_detects_duplicate(client):
    body = {"store_url": "101078127", "engine": "http", "max_pages": 2}
    created = client.post("/api/walmart/collect", headers=_h(), json=body)
    assert created.status_code == 202
    task_id = created.json()["task_id"]
    r = client.post("/api/walmart/collect/validate", headers=_h(), json=body)
    assert r.json()["duplicate"]["active_task_id"] == task_id


def test_verdict_and_anomalies_empty(client):
    body = {"store_url": "101078127", "engine": "http", "max_pages": 1}
    task_id = client.post("/api/walmart/collect", headers=_h(), json=body).json()["task_id"]
    v = client.get(f"/api/walmart/tasks/{task_id}/verdict", headers=_h()).json()
    assert v["ready"] is False and v["quality"] is None
    a = client.get("/api/walmart/tasks/anomalies", headers=_h()).json()
    assert a["total"] == 0 and a["counts"] == {"ok": 0, "warn": 0, "bad": 0}
