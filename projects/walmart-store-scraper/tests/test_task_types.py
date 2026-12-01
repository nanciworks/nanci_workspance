"""通用化任务模型（task_type）接线测试：校验 / API / 质量判定（离线）。"""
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


def _h():
    return {"X-Token": TOKEN}


# ---------------------------------------------------------------- 目标校验
def test_validate_task_input_each_type():
    from core.validation import validate_task_input

    assert validate_task_input("product", {"item_id": "123456789"})["ok"]
    assert validate_task_input("product", {"product_url": "https://www.walmart.com/ip/X/123456789"})["target"] == "123456789"
    assert validate_task_input("search", {"keyword": "earbuds"})["target"] == "earbuds"
    assert validate_task_input("category", {"category": "bestsellers"})["target"].endswith("/shop/best-sellers")
    assert validate_task_input("suggest", {"prefix_keyword": "ear"})["ok"]
    r = validate_task_input("lookup", {"items": ["123456789", "987654321"]})
    assert r["ok"] and "123456789" in r["target"]


def test_validate_task_input_errors():
    from core.validation import validate_task_input

    assert not validate_task_input("product", {})["ok"]
    assert not validate_task_input("search", {"keyword": " "})["ok"]
    assert not validate_task_input("category", {})["ok"]
    assert not validate_task_input("suggest", {})["ok"]
    assert not validate_task_input("lookup", {"items": []})["ok"]
    assert not validate_task_input("bogus", {})["ok"]


# ---------------------------------------------------------------- API 接线
def test_validate_endpoint_product(client):
    r = client.post("/api/walmart/collect/validate", headers=_h(),
                    json={"task_type": "product", "item_id": "123456789"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["task_type"] == "product"
    assert d["estimate"]["pages"] == 1


def test_validate_endpoint_search_missing_keyword(client):
    r = client.post("/api/walmart/collect/validate", headers=_h(),
                    json={"task_type": "search"})
    d = r.json()
    assert d["ok"] is False and d["errors"]


def test_create_product_task(client):
    r = client.post("/api/walmart/collect", headers=_h(),
                    json={"task_type": "product", "item_id": "123456789"})
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    t = client.get(f"/api/walmart/tasks/{tid}", headers=_h()).json()
    assert t["params"]["task_type"] == "product"
    assert t["status"] == "pending"


def test_create_lookup_task(client):
    r = client.post("/api/walmart/collect", headers=_h(),
                    json={"task_type": "lookup", "items": ["123456789", "987654321"]})
    assert r.status_code == 202, r.text
    tid = r.json()["task_id"]
    t = client.get(f"/api/walmart/tasks/{tid}", headers=_h()).json()
    assert t["params"]["task_type"] == "lookup"
    assert t["params"]["items"] == ["123456789", "987654321"]


def test_get_quick_product(client):
    r = client.get("/api/walmart/collect", headers=_h(),
                   params={"task_type": "product", "item_id": "123456789"})
    assert r.status_code == 202, r.text


def test_store_still_requires_store_url(client):
    r = client.post("/api/walmart/collect", headers=_h(), json={"task_type": "store"})
    assert r.status_code == 400


# ---------------------------------------------------------------- 质量判定
def test_quality_discovery_ok_with_data():
    from core.quality import evaluate_quality

    q = evaluate_quality({"ok": True, "products": [], "data": {"product": {"item_id": "1"}}},
                         {"status": "success", "task_type": "product"})
    assert q["level"] == "ok"
    assert "zero_products" not in q["flags"]


def test_quality_discovery_failed_bad():
    from core.quality import evaluate_quality

    q = evaluate_quality({"ok": False, "error_code": "BLOCKED", "data": {}},
                         {"status": "failed", "task_type": "search"})
    assert q["level"] == "bad"
