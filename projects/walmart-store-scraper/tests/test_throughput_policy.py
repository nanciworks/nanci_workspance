"""吞吐策略回归（离线，不访问沃尔玛 / 不占代理）。

覆盖：
- 验证码不尝试解算时，失败后 2~5s 立即回队（换 IP 快重试）
- 风控类失败不回落浏览器（避免 60s+/页 的慢路径吞吞吐）
- 同一 IP 休息间隔过滤（换 IP 不等待）
- 冷却探针候选筛选与提前解封
- 配置边界校验
"""
from __future__ import annotations

import threading
import time

import pytest

import worker
from browser import collect_dispatcher as dispatcher
from config.settings import Settings, settings
from core.errors import CollectError, ErrorCode
from core.models import CollectOutcome
from utils.ss_proxy_manager import SSProxyInfo, SSProxyManager, _rest_filter


# ---------------------------------------------------------------- 重试策略
def test_captcha_fast_requeue_when_solve_disabled(monkeypatch):
    monkeypatch.setattr(settings, "captcha_solve", False)
    monkeypatch.setattr(settings, "fast_retry_min_seconds", 2.0)
    monkeypatch.setattr(settings, "fast_retry_max_seconds", 5.0)

    retry, wait, dead = worker._decide_retry(ErrorCode.CAPTCHA_FAILED, 1)
    assert retry is True and dead is False
    assert 2.0 <= wait <= 5.0


def test_blocked_and_proxy_failures_also_fast_requeue(monkeypatch):
    monkeypatch.setattr(settings, "captcha_solve", False)
    monkeypatch.setattr(settings, "fast_retry_min_seconds", 2.0)
    monkeypatch.setattr(settings, "fast_retry_max_seconds", 5.0)
    for code in (ErrorCode.BOT_WALL, ErrorCode.BLOCKED,
                 ErrorCode.PROXY_FAILED, ErrorCode.PROXY_PRECHECK):
        retry, wait, _ = worker._decide_retry(code, 1)
        assert retry is True and 2.0 <= wait <= 5.0, code


def test_captcha_keeps_backoff_when_solve_enabled(monkeypatch):
    monkeypatch.setattr(settings, "captcha_solve", True)
    retry, wait, _ = worker._decide_retry(ErrorCode.CAPTCHA_FAILED, 1)
    assert retry is True and wait >= 30.0  # 旧语义：base 60s ± 20%


def test_pool_exhausted_uses_pool_recovery(monkeypatch):
    monkeypatch.setattr(worker, "_pool_wait_seconds", lambda: 60.0)
    retry, wait, _ = worker._decide_retry(ErrorCode.POOL_EXHAUSTED, 1)
    assert retry is True and wait == 60.0


# ---------------------------------------------------------------- 引擎回落
def test_dispatcher_no_browser_fallback_on_captcha(monkeypatch):
    called = {"browser": False}

    def fake_http(*args, **kwargs):
        raise CollectError(ErrorCode.CAPTCHA_FAILED, "captcha")

    def fake_browser(*args, **kwargs):
        called["browser"] = True
        return CollectOutcome(ok=True)

    monkeypatch.setattr(settings, "captcha_solve", False)
    monkeypatch.setattr("engines.http_engine.run_http_collect", fake_http)
    monkeypatch.setattr("browser.walmart_store.run_store_collect", fake_browser)

    out = dispatcher.run_collect("101078127", engine="auto")
    assert out.ok is False
    assert out.error_code == ErrorCode.CAPTCHA_FAILED
    assert called["browser"] is False


def test_dispatcher_still_falls_back_on_extract_failed(monkeypatch):
    called = {"browser": False}

    def fake_http(*args, **kwargs):
        raise CollectError(ErrorCode.EXTRACT_FAILED, "selector changed")

    def fake_browser(*args, **kwargs):
        called["browser"] = True
        return CollectOutcome(ok=True, reason="ok")

    monkeypatch.setattr(settings, "captcha_solve", False)
    monkeypatch.setattr("engines.http_engine.run_http_collect", fake_http)
    monkeypatch.setattr("browser.walmart_store.run_store_collect", fake_browser)

    out = dispatcher.run_collect("101078127", engine="auto")
    assert out.ok is True
    assert called["browser"] is True


# ---------------------------------------------------------------- 每 IP 休息间隔
def _info(ip: str, last_used: float) -> SSProxyInfo:
    info = SSProxyInfo(ip, 8388, "aes-256-gcm", "x", 0)
    info.last_used = last_used
    return info


def test_rest_filter_keeps_rested_candidates():
    now = time.time()
    rested = _info("1.1.1.1", now - 120)
    hot = _info("2.2.2.2", now - 5)
    out = _rest_filter([rested, hot], now, 30.0)
    assert out == [rested]


def test_rest_filter_falls_back_when_all_hot():
    now = time.time()
    hot1 = _info("1.1.1.1", now - 1)
    hot2 = _info("2.2.2.2", now - 2)
    out = _rest_filter([hot1, hot2], now, 30.0)
    assert out == [hot1, hot2]


def test_rest_filter_noop_when_disabled():
    now = time.time()
    hot = _info("1.1.1.1", now)
    assert _rest_filter([hot], now, 0.0) == [hot]


# ---------------------------------------------------------------- 冷却探针
def _bare_manager() -> SSProxyManager:
    mgr = object.__new__(SSProxyManager)
    mgr._pool_lock = threading.Lock()
    mgr._leases = {}
    mgr._infos = []
    return mgr


def test_cooldown_candidates_only_banned_rested_unleased():
    now = time.time()
    mgr = _bare_manager()
    old = _info("1.1.1.1", now - 1200)
    old.banned_until = now + 3600
    fresh = _info("2.2.2.2", now - 60)
    fresh.banned_until = now + 3600
    leased = _info("3.3.3.3", now - 1200)
    leased.banned_until = now + 3600
    mgr._leases["3.3.3.3"] = "http_00"
    mgr._infos = [old, fresh, leased]

    cands = mgr.cooldown_candidates(min_age_seconds=900, limit=10)
    assert [i.remote_ip for i in cands] == ["1.1.1.1"]


def test_unban_clears_cooldown(monkeypatch):
    now = time.time()
    mgr = _bare_manager()
    info = _info("1.1.1.1", now - 1200)
    info.banned_until = now + 3600
    monkeypatch.setattr(mgr, "_save_state", lambda: None)
    monkeypatch.setattr("utils.ss_proxy_manager._emit_proxy_event",
                        lambda *a, **k: None)

    mgr.unban(info)
    assert info.banned_until == 0.0


# ---------------------------------------------------------------- 配置校验
def test_fast_retry_bounds_validated():
    with pytest.raises(Exception):
        Settings(fast_retry_min_seconds=6, fast_retry_max_seconds=2)


def test_throughput_defaults():
    s = Settings()
    assert s.http_workers >= 0
    assert s.captcha_solve is False
    assert s.fast_retry_min_seconds <= s.fast_retry_max_seconds
    assert s.ss_max_relays >= 1


# ---------------------------------------------------------------- 端口分配
def test_alloc_port_unique_under_concurrency():
    from concurrent.futures import ThreadPoolExecutor

    from utils.ss_proxy_manager import _alloc_port

    with ThreadPoolExecutor(max_workers=16) as ex:
        ports = list(ex.map(lambda _: _alloc_port(), range(16)))
    assert all(ports)
    assert len(set(ports)) == len(ports)
