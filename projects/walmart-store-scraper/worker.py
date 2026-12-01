"""后台 worker：认领任务 → 采集 → 写回结果。

设计（优化计划书 §3.1 / §3.2）：
- 原子认领 + 租约（lease_id 为 fencing token）+ 心跳续租；终态写入校验租约，
  僵尸 worker 无法覆盖结果；
- reaper 只回收「租约过期」任务（取代 90 分钟 claimed_at 阈值），长任务不再被误重置；
- 错误按类型化 ErrorCode + 重试策略表决策（延迟回队 / 失败 / 死信）；
- webhook 走事务性发件箱 + 独立投递线程（worker 不再被回调重试阻塞）；
- 结果外置 ResultStore，队列只存元数据 + result_ref；
- 浏览器空闲 TTL 保温；优雅停机（停止认领、等待当前任务、超时交回租约）。
"""
from __future__ import annotations

import json
import random
import socket
import threading
import time
from typing import Optional

import task_db
from config.settings import settings
from core.errors import (
    CollectCancelled,
    CollectError,
    ErrorCode,
    LeaseLost,
    backoff_seconds,
    policy_for,
)
from core.models import CollectOutcome
from observability.metrics import LEASE_RECOVERED, record_task_finished
from scheduling.outbox import CallbackDispatcher
from utils.event_bus import emit
from utils.logger import clear_log_context, get_logger, set_log_context

logger = get_logger("worker")

# 换 IP 即可恢复的失败：立即回队，不坐等退避
_FAST_RETRY_CODES = {
    ErrorCode.CAPTCHA_FAILED,
    ErrorCode.BOT_WALL,
    ErrorCode.BLOCKED,
    ErrorCode.PROXY_PRECHECK,
    ErrorCode.PROXY_FAILED,
}

_stop_event: Optional[threading.Event] = None
_threads: list = []
_dispatcher: Optional[CallbackDispatcher] = None
_prober = None

# ---- 任务唤醒 ----
# 空闲 worker 按退避间隔轮询（最长 _IDLE_POLL_MAX 秒）；API 收到新任务后调用
# wake_workers() 立刻打断等待，任务在毫秒级被认领。轮询保留作兜底：
# 手工 INSERT / 另一台机器入库 / 回调重排 都能被捡起来。
_wake_cond = threading.Condition()
_wake_seq = 0
_IDLE_POLL_MAX = 15.0


def wake_workers() -> None:
    """唤醒本进程内所有空闲 worker（跨进程仍靠轮询兜底）。"""
    global _wake_seq
    with _wake_cond:
        _wake_seq += 1
        _wake_cond.notify_all()


def _wake_snapshot() -> int:
    with _wake_cond:
        return _wake_seq


def _wait_for_work(seen: int, seconds: float) -> None:
    with _wake_cond:
        _wake_cond.wait_for(
            lambda: _wake_seq != seen
            or bool(_stop_event and _stop_event.is_set()),
            timeout=max(0.2, seconds),
        )


def _worker_id(instance_id: str) -> str:
    return f"{socket.gethostname()}:{instance_id}".lower()


class TaskHeartbeat(threading.Thread):
    """任务租约心跳：每 interval 秒续租；续租失败即标记租约丢失。"""

    def __init__(self, task_id: int, lease_id: str):
        super().__init__(daemon=True, name=f"hb-{task_id}")
        self.task_id = task_id
        self.lease_id = lease_id
        self.interval = max(5.0, float(settings.heartbeat_interval_seconds))
        self.lost = threading.Event()
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                ok = task_db.heartbeat(self.task_id, self.lease_id,
                                       settings.lease_ttl_seconds)
            except Exception as e:
                logger.debug(f"[Heartbeat] task={self.task_id} 续租异常: {e}")
                continue
            if not ok:
                self.lost.set()
                logger.warning(f"[Heartbeat] task={self.task_id} 租约丢失，通知采集中止")
                emit({"event": "task.lease_lost", "task_id": self.task_id})
                return

    def stop(self) -> None:
        self._stop.set()


def _save_result(task_id: int, outcome: CollectOutcome, task: dict,
                 params: dict, started: float) -> tuple:
    """把采集结果写入 ResultStore，返回 (summary, ref)。"""
    image_urls, seen = [], set()
    for p in outcome.products:
        u = p.get("image_url") or ""
        if u and u not in seen:
            seen.add(u)
            image_urls.append(u)
    cost = round(time.time() - started, 1)
    result = {
        "seller_id": task.get("seller_id"),
        "store_input": task.get("store_input"),
        "params": params,
        "product_count": len(outcome.products),
        "image_urls": image_urls,
        "products": outcome.products,
        "ok": outcome.ok,
        "reason": outcome.reason,
        "error_code": outcome.error_code.value if not outcome.ok else "",
        "partial": outcome.partial,
        "missing_pages": outcome.missing_pages,
        "empty_store": outcome.empty_store,
        "pages_done": outcome.pages_done,
        "cost_seconds": cost,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if outcome.data is not None:
        result["data"] = outcome.data
    try:
        from core.quality import evaluate_quality
        result["quality"] = evaluate_quality(
            result,
            {"status": "success" if outcome.ok else
                       ("cancelled" if outcome.cancelled else "failed"),
             "attempts": task.get("attempts"),
             "task_type": params.get("task_type")},
        )
    except Exception as e:
        logger.debug(f"[worker] task={task_id} 质量判定失败（忽略）: {e}")
    ref = None
    try:
        from results import get_result_store
        ref = get_result_store().put(task_id, result)
    except Exception as e:
        logger.warning(f"[worker] task={task_id} 结果外置失败（仅保留摘要）: {e}")
    summary = {
        "product_count": len(outcome.products),
        "partial": outcome.partial,
        "missing_pages": outcome.missing_pages,
        "empty_store": outcome.empty_store,
        "cost_seconds": cost,
    }
    return summary, ref


def _pool_wait_seconds() -> float:
    try:
        from utils.proxy_pool import get_proxy_pool
        wait = get_proxy_pool().earliest_recovery_seconds()
    except Exception:
        wait = 0.0
    return min(settings.task_requeue_max_wait,
               max(30.0, float(wait) + random.uniform(5, 20)))


def _decide_retry(code: ErrorCode, attempts: int) -> tuple:
    """返回 (should_retry, wait_seconds, dead)。

    风控/代理类失败换 IP 即可重来，不需要长时间退避（旧 IP 已在冷却，
    等待保护不了任何东西）：默认 2~5s 立即回队，保持吞吐。
    验证码解算开启时（captcha_solve=1）保留原有退避语义。
    """
    policy = policy_for(code, settings.max_attempts)
    max_attempts = min(int(policy.max_attempts), int(settings.max_attempts))
    can_retry = bool(policy.retryable) and attempts < max_attempts
    if can_retry:
        if policy.use_pool_recovery:
            wait = _pool_wait_seconds()
        elif code in _FAST_RETRY_CODES and not (
                settings.captcha_solve
                and code in (ErrorCode.CAPTCHA_FAILED, ErrorCode.BOT_WALL)):
            wait = random.uniform(settings.fast_retry_min_seconds,
                                  settings.fast_retry_max_seconds)
        else:
            wait = backoff_seconds(policy, attempts)
        return True, wait, False
    dead = bool(policy.retryable) and attempts >= max_attempts
    return False, 0.0, dead


def _finish_cancelled(task_id: int, lease_id: str, outcome: CollectOutcome,
                      task: dict, params: dict, started: float) -> None:
    summary, ref = _save_result(task_id, outcome, task, params, started) \
        if outcome.products else ({"product_count": 0, "partial": outcome.partial,
                                    "missing_pages": outcome.missing_pages,
                                    "empty_store": False}, None)
    task_db.complete_cancelled(task_id, lease_id, summary, ref)
    logger.info(f"[worker] 任务 #{task_id} 已取消（已采 {len(outcome.products)} 商品）")
    emit({"event": "task.cancelled", "task_id": task_id, "status": "cancelled",
          "seller_id": task.get("seller_id"), "product_count": len(outcome.products)})
    record_task_finished("cancelled", ErrorCode.CANCELLED.value,
                         time.time() - started)


def _process_task(task: dict, instance_cfg: dict) -> None:
    from browser.collect_dispatcher import run_collect
    from browser.walmart_store import parse_store_input

    task_id = int(task["id"])
    lease_id = task.get("lease_id") or ""
    worker_id = task.get("worker_id") or ""
    started = time.time()
    try:
        params = json.loads(task.get("params") or "{}")
    except Exception:
        params = {}
    callback_url = params.get("callback_url") or ""

    hb = TaskHeartbeat(task_id, lease_id)
    hb.start()
    set_log_context(task_id=task_id, instance=instance_cfg["instance_id"],
                    worker=worker_id)
    try:
        logger.info(
            f"[worker] 任务 #{task_id} 开始 store={task.get('store_input')!r} "
            f"mode={params.get('mode', 'all')} max_pages={params.get('max_pages')} "
            f"attempts={task.get('attempts')}")

        task_type = (params.get("task_type") or "store").lower()
        seller_id = ""
        if task_type == "store":
            try:
                seller_id = parse_store_input(task.get("store_input") or "")
            except ValueError as e:
                task_db.mark_failed(task_id, f"invalid store input: {e}",
                                    ErrorCode.INVALID_INPUT.value, lease_id,
                                    callback_url=callback_url)
                emit({"event": "task.failed", "task_id": task_id, "status": "failed",
                      "reason": str(e), "error_code": ErrorCode.INVALID_INPUT.value})
                record_task_finished("failed", ErrorCode.INVALID_INPUT.value, 0)
                return
        # 非 store 任务不做店铺 ID 校验；目标合法性由 discovery 引擎各自负责

        if task_db.is_cancel_requested(task_id):
            _finish_cancelled(task_id, lease_id, CollectOutcome(), task, params, started)
            return

        def _cancel_check() -> bool:
            if hb.lost.is_set():
                return True
            try:
                return task_db.is_cancel_requested(task_id)
            except Exception:
                return False

        def _progress(page_num: int, done: int, total_hint: Optional[int]) -> None:
            emit({"event": "task.progress", "task_id": task_id,
                  "page": page_num, "product_count": done,
                  "total_pages": total_hint})

        try:
            mode = params.get("mode", "all")
            custom = None
            custom_keys = ("tags", "exclude_keywords", "price_min",
                           "price_max", "categories")
            if mode == "custom" or any(params.get(k) for k in custom_keys):
                custom = {k: params.get(k) for k in custom_keys}
                if mode == "custom":
                    mode = "all"
            # 独立 HTTP worker 强制走 HTTP（不回落浏览器，保住吞吐）；
            # 重试一律从头采（换 IP 后不续旧会话）。
            engine = params.get("engine")
            if instance_cfg.get("force_engine"):
                if engine and engine != instance_cfg["force_engine"]:
                    logger.warning(
                        f"[worker] task={task_id} 显式 engine={engine} 由 HTTP worker "
                        f"执行，改为 {instance_cfg['force_engine']}")
                engine = instance_cfg["force_engine"]
            resume_page = int(params.get("resume_page") or 1)
            if int(task.get("attempts") or 1) > 1:
                resume_page = 1
            task_type = (params.get("task_type") or "store").lower()
            if task_type == "related" and (engine or "").lower() == "browser":
                from browser.related_collect import run_related_browser
                outcome = run_related_browser(
                    params.get("item_id") or params.get("product_url") or "",
                    params, instance_cfg=instance_cfg,
                    cancel_check=_cancel_check, progress_cb=_progress)
            elif task_type != "store":
                from engines.discovery_engine import run_discovery
                outcome = run_discovery(
                    task_type, params, instance_cfg=instance_cfg,
                    cancel_check=_cancel_check, progress_cb=_progress)
            else:
                outcome = run_collect(
                    task.get("store_input") or "",
                    mode=mode,
                    exclude_clothing=bool(params.get("exclude_clothing", False)),
                    max_pages=params.get("max_pages"),
                    download_images=bool(params.get("download", False)),
                    page_wait=params.get("page_wait"),
                    instance_cfg=instance_cfg,
                    cancel_check=_cancel_check,
                    progress_cb=_progress,
                    engine=engine,
                    custom=custom,
                    prefer_ip=params.get("ip"),
                    segment=params.get("segment"),
                    exclude_ips=params.get("exclude_ips"),
                    strategy=params.get("proxy_strategy"),
                    country=params.get("country"),
                    resume_page=resume_page,
                )
        except CollectCancelled as e:
            hb.stop()
            if hb.lost.is_set():
                logger.warning(f"[worker] task={task_id} 租约丢失，放弃写回")
                emit({"event": "task.lease_lost", "task_id": task_id})
                return
            outcome = CollectOutcome(products=e.partial_products, cancelled=True,
                                     partial=True, missing_pages=e.missing_pages,
                                     cost_seconds=time.time() - started)
            _finish_cancelled(task_id, lease_id, outcome, task, params, started)
            return
        except LeaseLost:
            logger.warning(f"[worker] task={task_id} 租约丢失，放弃写回")
            emit({"event": "task.lease_lost", "task_id": task_id})
            return
        except CollectError as e:
            outcome = CollectOutcome(
                products=e.partial_products, ok=False, reason=e.detail,
                error_code=e.code, partial=bool(e.partial_products),
                missing_pages=e.missing_pages,
                cost_seconds=time.time() - started,
            )
        except Exception as e:  # 采集核心兜底
            outcome = CollectOutcome(ok=False, reason=f"{type(e).__name__}: {e}",
                                     error_code=ErrorCode.INTERNAL,
                                     cost_seconds=time.time() - started)
            logger.error(f"[worker] 任务 #{task_id} 采集异常: {e}", exc_info=True)

        hb.stop()
        if hb.lost.is_set():
            logger.warning(f"[worker] task={task_id} 心跳丢失，跳过写回")
            emit({"event": "task.lease_lost", "task_id": task_id})
            return

        # 采集中途收到取消（采集核心保留已采部分后返回 cancelled 结果）
        if outcome.cancelled or outcome.error_code == ErrorCode.CANCELLED:
            _finish_cancelled(task_id, lease_id, outcome, task, params, started)
            return

        # ---- 成功 ----
        if outcome.ok:
            summary, ref = _save_result(task_id, outcome, task, params, started)
            ok = task_db.mark_success(task_id, summary, lease_id, ref,
                                      callback_url=callback_url)
            cost = time.time() - started
            if not ok:
                logger.warning(f"[worker] task={task_id} 写回成功态被拒（租约失效）")
                return
            logger.info(
                f"[worker] 任务 #{task_id} 成功 seller={seller_id} "
                f"商品数={len(outcome.products)} 耗时={cost:.0f}s"
                f"{'（空店）' if outcome.empty_store else ''}"
                f"{'（部分页缺失）' if outcome.partial else ''}")
            emit({"event": "task.success", "task_id": task_id, "status": "success",
                  "seller_id": seller_id, "product_count": len(outcome.products),
                  "partial": outcome.partial, "empty_store": outcome.empty_store,
                  "cost_seconds": round(cost, 1)})
            record_task_finished("success", "", cost)
            return

        # ---- 失败 / 取消 / 重试 ----
        code = outcome.error_code
        attempts = int(task.get("attempts") or 1)
        should_retry, wait, dead = _decide_retry(code, attempts)
        partial_summary, partial_ref = (None, None)
        if outcome.products:
            partial_summary, partial_ref = _save_result(
                task_id, outcome, task, params, started)

        if should_retry:
            requeued = task_db.requeue_task(
                task_id, f"{code.value}: {outcome.reason}", wait,
                code.value, lease_id)
            if requeued:
                elapsed = time.time() - started
                logger.warning(
                    f"[worker] 任务 #{task_id} {code.value} → 延迟回队 {wait:.0f}s"
                    f"（attempts={attempts}）")
                emit({"event": "task.requeued", "task_id": task_id,
                      "status": "pending", "seller_id": seller_id,
                      "reason": outcome.reason, "error_code": code.value,
                      "retry_count": int(task.get("retry_count") or 0) + 1,
                      "wait_seconds": round(wait), "cost_seconds": round(elapsed, 1)})
                record_task_finished("requeued", code.value, elapsed)
                return

        ok = task_db.mark_failed(
            task_id, f"{code.value}: {outcome.reason}", code.value, lease_id,
            callback_url=callback_url, dead=dead,
            result_summary=partial_summary, result_ref=partial_ref)
        cost = time.time() - started
        logger.warning(
            f"[worker] 任务 #{task_id} {'死信' if dead else '失败'} seller={seller_id} "
            f"code={code.value} reason={outcome.reason} 耗时={cost:.0f}s")
        emit({"event": "task.failed", "task_id": task_id,
              "status": "dead" if dead else "failed", "seller_id": seller_id,
              "reason": outcome.reason, "error_code": code.value,
              "cost_seconds": round(cost, 1)})
        record_task_finished("dead" if dead else "failed", code.value, cost)
    finally:
        hb.stop()
        clear_log_context()


def _maybe_shutdown_idle(instance_cfg: dict, last_activity: float) -> None:
    ttl = float(settings.browser_idle_ttl_seconds)
    idle = time.time() - last_activity
    if ttl > 0 and idle < ttl:
        return
    try:
        from browser.walmart_store import BrowserInstance
        with BrowserInstance._registry_lock:
            bs = BrowserInstance._registry.get(instance_cfg["instance_id"])
        if bs is not None:
            bs.shutdown()
            logger.info(
                f"[worker] 浏览器空闲 {idle:.0f}s，已关闭（instance={instance_cfg['instance_id']}）")
    except Exception as e:
        logger.debug(f"[worker] 关闭空闲浏览器异常（忽略）: {e}")


def _worker_loop(stop_event: threading.Event, instance_cfg: dict) -> None:
    iid = instance_cfg["instance_id"]
    worker_id = _worker_id(iid)
    logger.info(
        f"[worker] 启动 worker={worker_id} cdp={instance_cfg['cdp_port']} "
        f"backend={task_db.backend_name()}")
    last_reaper = 0.0
    last_activity = time.time()
    empty_polls = 0

    while not stop_event.is_set():
        try:
            seen = _wake_snapshot()
            now = time.time()
            task_db.touch_worker(worker_id)
            if now - last_reaper >= settings.reaper_interval_seconds:
                reaped = task_db.reset_expired_leases()
                if reaped:
                    LEASE_RECOVERED.inc(reaped)
                    emit({"event": "lease.recovered", "count": reaped})
                    logger.info(f"[worker][{iid}] 回收 {reaped} 个租约过期任务")
                last_reaper = now
                task_db.prune_worker_heartbeats()

            # 全局验证码率熔断：级别>0 时认领前降速（不改变冷却/隔离逻辑）
            try:
                from utils.captcha_brake import get_brake
                _delay = get_brake().claim_delay()
                if _delay > 0 and not stop_event.is_set():
                    logger.debug(f"[worker][{iid}] captcha brake 降速 {_delay:.1f}s")
                    stop_event.wait(_delay)
            except Exception:
                pass

            # engine 路由：HTTP worker 不认领 engine=browser 的任务；
            # 浏览器 worker 先认领 browser 任务，没有时再认领普通任务。
            pref = instance_cfg.get("force_engine")
            if pref == "http":
                task = task_db.claim_next_pending(
                    worker_id, settings.lease_ttl_seconds, settings.max_attempts,
                    engine_pref="http")
            else:
                task = task_db.claim_next_pending(
                    worker_id, settings.lease_ttl_seconds, settings.max_attempts,
                    engine_pref="browser")
                if not task:
                    task = task_db.claim_next_pending(
                        worker_id, settings.lease_ttl_seconds, settings.max_attempts)
            if not task:
                _maybe_shutdown_idle(instance_cfg, last_activity)
                # 连续空轮询逐级放慢，最长 _IDLE_POLL_MAX；有任务入库时
                # API 侧 wake_workers() 会立刻打断等待。
                empty_polls += 1
                _wait_for_work(
                    seen,
                    min(_IDLE_POLL_MAX,
                        settings.worker_poll_interval + 3.0 * empty_polls),
                )
                continue

            empty_polls = 0
            last_activity = time.time()
            logger.info(f"[worker][{iid}] 认领任务 #{task['id']} "
                        f"store={task['store_input']!r}")
            emit({"event": "task.running", "task_id": task["id"],
                  "status": "running", "seller_id": task.get("seller_id"),
                  "store_input": task.get("store_input"), "instance": iid,
                  "worker": worker_id})
            _process_task(task, instance_cfg)
            try:
                from utils.captcha_brake import get_brake
                get_brake().record_task()
            except Exception:
                pass
            last_activity = time.time()

            # 浏览器 worker 保留任务间休息；HTTP worker 的节奏改由
            # 「同一 IP 最小复用间隔」控制（换 IP 即干活，不空等）。
            if not instance_cfg.get("force_engine"):
                gap = random.uniform(settings.task_gap_min, settings.task_gap_max) \
                    if settings.task_gap_max > 0 else 0
                if gap > 0 and not stop_event.is_set():
                    stop_event.wait(gap)
        except Exception as e:
            logger.error(f"[worker][{iid}] 循环异常: {e}", exc_info=True)
            stop_event.wait(settings.worker_poll_interval)

    logger.info(f"[worker][{iid}] 已退出（worker={worker_id}）")


def start_worker(instances: list = None, with_dispatcher: bool = True,
                 count: int = None, with_http: bool = True) -> None:
    """启动 worker 线程（默认数量 = min(WALMART_API_WORKERS, 实例数)）+ 回调投递器。

    instances: 指定实例配置列表（进程模式子进程只跑一个实例）。
    with_dispatcher: 是否启动回调投递器（每台机器只应有一个投递器）。
    with_http: 是否启动独立 HTTP worker 池（进程模式子进程必须关，避免重复）。
    WALMART_HTTP_WORKERS>0 时额外启动独立 HTTP worker 池（不占浏览器实例槽位）。
    """
    global _stop_event, _threads, _dispatcher, _prober
    if _threads and any(t.is_alive() for t in _threads):
        return

    from config.walmart_config import WALMART_INSTANCES

    cfgs = list(instances or WALMART_INSTANCES)
    n = count or max(1, min(settings.api_workers, len(cfgs)))
    _stop_event = threading.Event()
    _threads = []
    _prober = None
    for i in range(n):
        cfg = cfgs[i % len(cfgs)]
        t = threading.Thread(
            target=_worker_loop,
            args=(_stop_event, cfg),
            daemon=True,
            name=f"walmart-worker-{cfg['instance_id']}",
        )
        t.start()
        _threads.append(t)

    # 独立 HTTP worker 池：不绑定浏览器实例，纯 HTTP 引擎，不回落浏览器。
    http_n = max(0, int(settings.http_workers)) if with_http else 0
    for i in range(http_n):
        cfg = {"instance_id": f"http_{i:02d}", "cdp_port": 0,
               "profile_dir": "", "force_engine": "http"}
        t = threading.Thread(
            target=_worker_loop,
            args=(_stop_event, cfg),
            daemon=True,
            name=f"walmart-http-{i:02d}",
        )
        t.start()
        _threads.append(t)

    if with_dispatcher:
        _dispatcher = CallbackDispatcher(_stop_event)
        _dispatcher.start()

    # 封禁 IP 早期探针：每台机器一个（严格节流，干净才提前解封）
    if with_dispatcher and settings.cooldown_probe and settings.proxy_enabled:
        from scheduling.cooldown_prober import CooldownProber
        _prober = CooldownProber(_stop_event)
        _prober.start()

    logger.info(f"[worker] 已启动 {n} 个浏览器 worker + {http_n} 个 HTTP worker"
                f"{' + 回调投递器' if with_dispatcher else ''}"
                f"{' + 冷却探针' if _prober else ''}")


def stop_worker() -> None:
    """优雅停机：停止认领 → 等待当前任务完成（上限 DRAIN_TIMEOUT）→ 停投递器。"""
    global _stop_event, _dispatcher, _prober
    if _stop_event is None:
        return
    _stop_event.set()
    wake_workers()  # 打断空闲等待，尽快退出
    timeout = float(settings.drain_timeout_seconds)
    deadline = time.time() + timeout
    for t in list(_threads):
        remaining = max(0.1, deadline - time.time())
        t.join(timeout=remaining)
        if t.is_alive():
            logger.warning(
                f"[worker] {t.name} 未在 {timeout:.0f}s 内结束（任务由租约过期回收）")
    if _prober is not None:
        _prober.join(timeout=5)
    if _dispatcher is not None:
        _dispatcher.join(timeout=5)
    logger.info("[worker] 已停止")
