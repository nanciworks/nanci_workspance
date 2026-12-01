"""Prometheus 指标。

- 任务：终态计数（按 status/error_code）、耗时直方图
- 队列：各状态深度（/metrics 时刷新）
- 代理池：可用/在租/冷却
- 回调：投递成功/失败/死信
- HTTP：请求计数与耗时（低基数 route 模板）
- worker：存活数

prometheus_client 未安装时 /metrics 返回 503（指标调用全部 no-op）。
"""
from __future__ import annotations

from typing import Optional

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
    )
    AVAILABLE = True
except Exception:  # pragma: no cover - 依赖缺失时的降级
    AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

    class _Noop:
        def labels(self, *a, **kw):
            return self

        def inc(self, *a, **kw):
            pass

        def observe(self, *a, **kw):
            pass

        def set(self, *a, **kw):
            pass

    def Counter(*a, **kw):  # type: ignore
        return _Noop()

    def Gauge(*a, **kw):  # type: ignore
        return _Noop()

    def Histogram(*a, **kw):  # type: ignore
        return _Noop()

    def generate_latest(*a, **kw):  # type: ignore
        return b""


TASK_TOTAL = Counter("wmt_task_total", "任务终态计数", ["status", "error_code"])
TASK_DURATION = Histogram(
    "wmt_task_duration_seconds", "任务执行耗时",
    buckets=(30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800),
)
QUEUE_DEPTH = Gauge("wmt_queue_depth", "队列各状态任务数", ["status"])
WORKERS_ALIVE = Gauge("wmt_workers_alive", "存活 worker 数")
PROXIES_AVAILABLE = Gauge("wmt_proxies_available", "可用代理数")
PROXIES_LEASED = Gauge("wmt_proxies_leased", "在租代理数")
PROXIES_COOLDOWN = Gauge("wmt_proxies_cooldown", "冷却中代理数")
CALLBACK_TOTAL = Counter("wmt_callback_total", "回调投递结果", ["status"])
LEASE_RECOVERED = Counter("wmt_lease_recovered_total", "租约过期回收次数")
EXTRACT_STRATEGY = Counter("wmt_extract_strategy_total", "提取策略使用次数", ["strategy", "outcome"])
HTTP_REQUESTS = Counter("wmt_http_requests_total", "HTTP 请求数",
                        ["method", "route", "status"])
HTTP_DURATION = Histogram("wmt_http_request_duration_seconds", "HTTP 请求耗时",
                          ["method", "route"])
SUBMIT_REJECTED = Counter("wmt_submit_rejected_total", "提交校验被拒计数",
                          ["code", "route"])
TASK_REUSED = Counter("wmt_task_reused_total", "提交命中复用/缓存计数",
                      ["kind", "in_batch"])


def record_task_finished(status: str, error_code: Optional[str],
                         duration: Optional[float] = None) -> None:
    try:
        TASK_TOTAL.labels(status=status, error_code=error_code or "").inc()
        if duration is not None and duration >= 0:
            TASK_DURATION.observe(float(duration))
    except Exception:
        pass


def refresh_queue_metrics() -> None:
    try:
        import task_db
        counts = task_db.count_by_status()
        for status, n in counts.items():
            QUEUE_DEPTH.labels(status=status).set(n)
        WORKERS_ALIVE.set(len(task_db.alive_workers()))
    except Exception:
        pass


def set_proxy_metrics(available: int, leased: int, cooldown: int) -> None:
    try:
        PROXIES_AVAILABLE.set(available)
        PROXIES_LEASED.set(leased)
        PROXIES_COOLDOWN.set(cooldown)
    except Exception:
        pass


def render_latest() -> tuple:
    if not AVAILABLE:
        return (b"# prometheus_client not installed\n", CONTENT_TYPE_LATEST)
    refresh_queue_metrics()
    return generate_latest(), CONTENT_TYPE_LATEST
