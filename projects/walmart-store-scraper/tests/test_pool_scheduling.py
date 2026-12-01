"""多国池调度：国家轮询 / 复用间隔抖动 / 每 IP 滑动窗口限次（离线）。"""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import settings  # noqa: E402
from utils.ss_proxy_manager import SSProxyManager  # noqa: E402


def _mgr():
    m = SSProxyManager()
    # 隔离：不碰真实状态文件、不启动中继
    m._load_state = lambda: None
    m._save_state = lambda: None
    m._ensure_loop = lambda: None
    m._cleanup_idle_clients = lambda: None
    m._start_instance = lambda info: setattr(info, "started", True)
    m.load_from_uris(["ss://aes-256-cfb:pw@10.1.1.1:1",
                      "ss://aes-256-cfb:pw@10.1.1.2:1"], country="US")
    m.load_from_uris(["ss://aes-256-cfb:pw@10.2.2.1:1",
                      "ss://aes-256-cfb:pw@10.2.2.2:1"], country="DE")
    m.load_from_uris(["ss://aes-256-cfb:pw@10.3.3.1:1",
                      "ss://aes-256-cfb:pw@10.3.3.2:1"], country="GB")
    return m


def test_country_round_robin(monkeypatch):
    monkeypatch.setattr(settings, "country_rotation", "US,DE,GB")
    m = _mgr()
    seen = []
    for _ in range(6):
        p = m.get_proxy(strategy="round_robin", holder="w",
                        min_interval_seconds=0)
        seen.append(p.country)
    assert seen == ["US", "DE", "GB", "US", "DE", "GB"]


def test_explicit_country_filter():
    m = _mgr()
    for _ in range(4):
        p = m.get_proxy(strategy="round_robin", holder="d",
                        min_interval_seconds=0, country="DE")
        assert p.country == "DE"


def test_rotation_weight(monkeypatch):
    # 重复项 = 权重：US,US,DE → 2/3 美国
    monkeypatch.setattr(settings, "country_rotation", "US,US,DE")
    m = _mgr()
    seen = [m.get_proxy(strategy="round_robin", holder="x",
                        min_interval_seconds=0).country for _ in range(6)]
    assert seen.count("US") == 4 and seen.count("DE") == 2
    assert "GB" not in seen


def test_rest_jitter_bounds_deterministic(monkeypatch):
    monkeypatch.setattr(settings, "ip_reuse_jitter_ratio", 0.3)
    m = _mgr()
    info = m._infos[0]
    now = time.time()
    info.last_used = now - 50.0   # 基准 45s，抖动上限 58.5s
    h = hashlib.md5(f"{info.remote_ip}:{int(info.last_used)}".encode()).digest()
    factor = 1.0 + 0.3 * (int.from_bytes(h[:4], "big") / 0xFFFFFFFF)
    expect = 50.0 >= 45.0 * factor
    assert m._rest_ok(info, now, 45.0) is expect
    # 确定性：同一状态重复判断结果一致
    assert m._rest_ok(info, now, 45.0) is expect
    # 休息足够长（>58.5s）时必过
    info.last_used = now - 60.0
    assert m._rest_ok(info, now, 45.0) is True


def test_rate_window_cap(monkeypatch):
    monkeypatch.setattr(settings, "ip_rate_window_seconds", 600.0)
    monkeypatch.setattr(settings, "ip_rate_max_tasks", 8)
    m = _mgr()
    info = m._infos[0]
    now = time.time()
    info.use_times = [now - 10] * 7
    assert m._rate_ok(info, now) is True
    info.use_times = [now - 10] * 8
    assert m._rate_ok(info, now) is False
    # 窗口外旧记录不计入
    info.use_times = [now - 700] * 8 + [now - 5]
    assert m._rate_ok(info, now) is True


def test_selection_records_use_times(monkeypatch):
    monkeypatch.setattr(settings, "country_rotation", "US,DE,GB")
    m = _mgr()
    p = m.get_proxy(strategy="round_robin", holder="rec", min_interval_seconds=0)
    assert 0 < len(p.use_times) <= 8
    assert abs(p.use_times[-1] - time.time()) < 5
