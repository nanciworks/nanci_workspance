"""Redis Streams 事件通道测试（fakeredis）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_stream_events_global_ids_and_replay(monkeypatch):
    import fakeredis
    from config.settings import settings
    import utils.event_bus as event_bus
    import utils.event_store as event_store

    monkeypatch.setattr(settings, "queue_backend", "redis")
    monkeypatch.setenv("WALMART_QUEUE_BACKEND", "redis")
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(event_bus, "_redis_client", client)
    event_store.set_stream_client(client)

    event_bus.emit({"event": "task.created", "task_id": 1})
    event_bus.emit({"event": "task.success", "task_id": 1})

    items = event_store.list_events(limit=10)
    assert [i["event"] for i in items] == ["task.created", "task.success"]
    assert all(isinstance(i["id"], str) and "-" in i["id"] for i in items)

    after = event_store.list_events(limit=10, since_id=items[0]["id"])
    assert [i["event"] for i in after] == ["task.success"]

    filtered = event_store.list_events(limit=10, prefix="task.")
    assert len(filtered) == 2


def test_sqlite_mode_unaffected(monkeypatch):
    from config.settings import settings
    import utils.event_store as event_store
    monkeypatch.setattr(settings, "queue_backend", "sqlite")
    assert event_store._redis_mode() is False
