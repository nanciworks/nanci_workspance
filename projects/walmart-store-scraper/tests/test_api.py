"""API 层测试：默认拒绝鉴权、admin 仅 loopback、提交幂等/缓存、SSRF、v1 别名。"""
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


def _headers(loopback: bool = False) -> dict:
    return {"X-Token": TOKEN}


def test_non_local_without_token_is_rejected(client):
    r = client.get("/api/walmart/tasks")
    assert r.status_code == 401
    r = client.get("/api/walmart/tasks", headers={"X-Token": "wrong"})
    assert r.status_code == 401


def test_admin_local_only(client):
    # TestClient 的 client host 是 testclient → 非 loopback
    assert client.get("/admin").status_code == 403


def test_admin_rejects_forwarded_headers_even_on_loopback(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "_is_loopback", lambda req: True)
    assert client.get("/admin").status_code == 200
    r = client.get("/admin", headers={"X-Forwarded-For": "1.2.3.4"})
    assert r.status_code == 403


def test_public_health(client):
    r = client.get("/api/walmart/health")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/health/live").status_code in (200, 401)
    assert client.get("/api/v1/walmart/health").status_code == 200


def test_submit_dedup_and_cache(client):
    h = _headers()
    body = {"store_url": "123456", "mode": "all", "max_pages": 1}
    r = client.post("/api/walmart/collect", json=body, headers=h)
    assert r.status_code == 202, r.text
    first = r.json()
    assert first["reused"] is False

    # 同店不同写法（URL）→ 复用同一任务
    r2 = client.post("/api/walmart/collect",
                     json={**body,
                           "store_url": "https://www.walmart.com/seller/123456/cp/shopall"},
                     headers=h)
    assert r2.status_code == 202
    assert r2.json()["task_id"] == first["task_id"]
    assert r2.json()["reused"] is True

    # 参数不同（max_pages）→ 新任务
    r3 = client.post("/api/walmart/collect",
                     json={**body, "max_pages": 2}, headers=h)
    assert r3.status_code == 202
    assert r3.json()["task_id"] != first["task_id"]
    assert r3.json()["reused"] is False


def test_callback_ssrf_rejected(client):
    r = client.post("/api/walmart/collect",
                    json={"store_url": "123456",
                          "callback_url": "http://127.0.0.1:9000/hook"},
                    headers=_headers())
    assert r.status_code == 400


def test_task_list_and_cancel(client):
    h = _headers()
    tid = client.post("/api/walmart/collect",
                      json={"store_url": "777777", "max_pages": 1},
                      headers=h).json()["task_id"]
    r = client.get("/api/walmart/tasks", headers=h)
    assert r.status_code == 200
    data = r.json()
    assert data["total"] >= 1 and "counts" in data
    assert data["items"][0]["partial"] is False
    assert "result" not in data["items"][0]

    r = client.get(f"/api/walmart/tasks/{tid}", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "pending"

    r = client.delete(f"/api/walmart/tasks/{tid}", headers=h)
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert client.delete(f"/api/walmart/tasks/{tid}", headers=h).status_code == 409


def test_v1_alias(client):
    h = _headers()
    r = client.post("/api/v1/walmart/collect",
                    json={"store_url": "999999", "max_pages": 1}, headers=h)
    assert r.status_code == 202
    tid = r.json()["task_id"]
    assert client.get(f"/api/v1/walmart/tasks/{tid}", headers=h).status_code == 200
    assert client.post("/api/v1/other/collect",
                       json={"store_url": "1"}, headers=h).status_code == 404


def test_batch_submit_and_views(client):
    h = _headers()
    r = client.post("/api/v1/walmart/collect/batch", headers=h, json={
        "items": [{"store_url": "111111"}, {"store_url": "222222"}],
        "defaults": {"max_pages": 1},
    })
    assert r.status_code == 202, r.text
    data = r.json()
    assert data["accepted"] == 2 and data["total"] == 2
    bid = data["batch_id"]

    g = client.get(f"/api/v1/walmart/batch/{bid}", headers=h)
    assert g.status_code == 200
    assert g.json()["summary"]["total"] == 2

    res = client.get(f"/api/v1/walmart/batch/{bid}/results?view=meta", headers=h)
    assert res.status_code == 200
    assert all(item.get("result") is None for item in res.json()["items"])

    r2 = client.post("/api/v1/walmart/collect/batch", headers=h,
                     json={"items": [{"store_url": "333333"}],
                           "defaults": {"mode": "custom"}})
    assert r2.status_code == 202
    assert r2.json()["items"][0].get("error")


def test_view_and_fields(client):
    h = _headers()
    tid = client.post("/api/walmart/collect",
                      json={"store_url": "555555", "max_pages": 1}, headers=h
                      ).json()["task_id"]
    meta = client.get(f"/api/walmart/tasks/{tid}?view=meta", headers=h).json()
    assert meta["result"] is None
    urls = client.get(f"/api/walmart/tasks/{tid}?view=urls", headers=h).json()
    assert urls["result"] is None  # pending 任务无结果
