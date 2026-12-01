"""多机分布式 IP 租约测试（fakeredis 模拟两台采集机）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _make_manager(client):
    from utils.ss_proxy_manager import SSProxyManager
    mgr = SSProxyManager()
    mgr._redis = client
    mgr._redis_checked = True
    mgr.load_from_uris(["ss://aes-256-cfb:pw@10.0.0.10:8089"])
    # 避免测试触碰真实状态文件 / 启动中继
    mgr._load_state = lambda: None
    mgr._save_state = lambda: None
    mgr._ensure_loop = lambda: None
    mgr._cleanup_idle_clients = lambda: None
    mgr._start_instance = lambda info: setattr(info, "started", True)
    return mgr


def test_distributed_lease_prevents_collision(monkeypatch):
    import fakeredis
    from config.settings import settings

    monkeypatch.setattr(settings, "distributed_leases", True)
    monkeypatch.setattr(settings, "queue_backend", "redis")
    client = fakeredis.FakeRedis(decode_responses=True)

    machine_a = _make_manager(client)
    machine_b = _make_manager(client)

    p1 = machine_a.get_proxy(strategy="random", holder="machineA:walmart_a")
    assert p1 is not None and p1.remote_ip == "10.0.0.10"

    # 另一台机器不能拿到同一 IP
    assert machine_b.get_proxy(strategy="random", holder="machineB:walmart_a") is None

    # A 释放后 B 可以接管
    machine_a.release_by_holder("machineA:walmart_a")
    p2 = machine_b.get_proxy(strategy="random", holder="machineB:walmart_a")
    assert p2 is not None and p2.remote_ip == "10.0.0.10"


def test_distributed_flag_off_keeps_local_behavior(monkeypatch):
    import fakeredis
    from config.settings import settings

    monkeypatch.setattr(settings, "distributed_leases", False)
    client = fakeredis.FakeRedis(decode_responses=True)
    m1 = _make_manager(client)
    m2 = _make_manager(client)
    assert m1.get_proxy(strategy="random", holder="A") is not None
    assert m2.get_proxy(strategy="random", holder="B") is not None
