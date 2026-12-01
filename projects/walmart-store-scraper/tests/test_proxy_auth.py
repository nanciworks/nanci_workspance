"""反代鉴权：X-Forwarded-For 存在时不得按 loopback 放行（离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
from starlette.requests import Request  # noqa: E402


def _req(headers=None, client=("127.0.0.1", 5000)) -> Request:
    return Request({
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/walmart/collect",
        "raw_path": b"/api/walmart/collect",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
        "server": ("127.0.0.1", 8018),
    })


def test_forwarded_treated_as_remote_when_trust_proxy(monkeypatch):
    monkeypatch.setattr(server.settings, "trust_proxy", True)
    assert server._is_loopback(_req({"X-Forwarded-For": "203.0.113.9"})) is False
    assert server._is_loopback(_req({"X-Real-IP": "203.0.113.9"})) is False
    assert server._is_loopback(_req({"CF-Connecting-IP": "203.0.113.9"})) is False
    # 无转发头仍是 loopback（代理自身探测 / 本机调用）
    assert server._is_loopback(_req()) is True


def test_forwarded_ignored_when_trust_proxy_off(monkeypatch):
    monkeypatch.setattr(server.settings, "trust_proxy", False)
    assert server._is_loopback(_req({"X-Forwarded-For": "203.0.113.9"})) is True


def test_client_key_uses_forwarded_ip(monkeypatch):
    monkeypatch.setattr(server.settings, "trust_proxy", True)
    req = _req({"X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
    assert server._client_key(req) == "203.0.113.9"


def test_client_key_loopback_without_forward(monkeypatch):
    monkeypatch.setattr(server.settings, "trust_proxy", True)
    assert server._client_key(_req()) == "127.0.0.1"
