"""webhook 事务性发件箱投递器（优化计划书 §3.1 / B5）。

- 任务终态与 outbox 行同事务写入（见 task_db._finish），进程崩溃不丢回调；
- 独立线程投递，worker 不再被 urllib 重试 sleep 阻塞；
- 指数退避 + 最大尝试 → 死信；带 X-Task-Id / X-Event / X-Attempt / X-Signature；
- 投递前二次 SSRF 校验。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.request
from typing import Optional

import task_db
from config.settings import settings
from core.models import TERMINAL_STATUSES
from core.security import validate_callback_url
from utils.event_bus import emit
from utils.logger import get_logger

logger = get_logger("outbox")


def build_payload(row: dict, task: Optional[dict]) -> dict:
    """按任务终态重建回调 JSON（成功任务从 ResultStore 取完整结果）。"""
    event = row.get("event") or "task.success"
    tid = int(row.get("task_id") or 0)
    payload = {"event": event, "task_id": tid}
    if not task:
        payload.update({"ok": False, "reason": "task not found"})
        return payload
    payload.update({
        "seller_id": task.get("seller_id"),
        "store_input": task.get("store_input"),
        "status": task.get("status"),
    })
    if event == "task.success":
        result = {}
        ref = task.get("result_ref")
        if ref:
            try:
                from results import get_result_store
                result = get_result_store().get(ref) or {}
            except Exception as e:
                logger.warning(f"[Outbox] 结果读取失败 task={tid} ref={ref}: {e}")
        payload.update(result)
        payload.setdefault("ok", True)
        payload.setdefault("product_count", int(task.get("product_count") or 0))
        payload.setdefault("partial", bool(task.get("partial")))
        payload.setdefault("empty_store", bool(task.get("empty_store")))
        try:
            payload.setdefault("missing_pages", json.loads(task.get("missing_pages") or "[]"))
        except Exception:
            pass
    else:
        payload.update({
            "ok": False,
            "reason": task.get("error_msg") or "",
            "error_code": task.get("error_code") or "",
            "partial": bool(task.get("partial")),
            "product_count": int(task.get("product_count") or 0),
        })
        # 失败/死信也可能有部分结果（partial），一并回调给消费方
        ref = task.get("result_ref")
        if ref and task.get("partial"):
            try:
                from results import get_result_store
                partial = get_result_store().get(ref) or {}
                payload["products"] = partial.get("products") or []
                payload["image_urls"] = partial.get("image_urls") or []
                payload["missing_pages"] = partial.get("missing_pages") or []
            except Exception:
                pass
    return payload


def _post(url: str, payload: dict, headers: dict, timeout: float) -> tuple:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    # 本地回调常被系统代理干扰（v2rayN 等），强制直连
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"


class CallbackDispatcher(threading.Thread):
    def __init__(self, stop_event: threading.Event,
                 poll_interval: float = 3.0, batch: int = 20):
        super().__init__(daemon=True, name="callback-dispatcher")
        self.stop_event = stop_event
        self.poll_interval = poll_interval
        self.batch = batch

    def run(self) -> None:
        logger.info("[Outbox] 回调投递器已启动")
        while not self.stop_event.is_set():
            try:
                rows = task_db.claim_due_callbacks(limit=self.batch)
                for row in rows:
                    if self.stop_event.is_set():
                        break
                    self._deliver(row)
                self._check_batches()
            except Exception as e:
                logger.warning(f"[Outbox] 投递循环异常（继续）: {type(e).__name__}: {e}")
            self.stop_event.wait(self.poll_interval)
        logger.info("[Outbox] 回调投递器已停止")

    def _check_batches(self) -> None:
        """批次达成完成判据（done>=accepted）时发 batch.completed（跨进程抢占，只发一次）。"""
        try:
            for bid in task_db.pending_finished_batches(limit=50):
                if task_db.claim_batch_completion(bid):
                    emit({"event": "batch.completed", "batch_id": bid,
                          "summary": task_db.batch_summary(bid)})
                    logger.info(f"[Outbox] 批次 #{bid} 全部到达终态")
        except Exception as e:
            logger.debug(f"[Outbox] 批次完成检查异常（忽略）: {e}")

    def _deliver(self, row: dict) -> None:
        outbox_id = int(row.get("id") or 0)
        task_id = int(row.get("task_id") or 0)
        url = row.get("url") or ""
        ok, reason = validate_callback_url(
            url, allow_private=settings.callback_allow_private)
        if not ok:
            level = task_db.retry_callback(
                outbox_id, reason, settings.callback_retries,
                settings.callback_retry_base)
            task_db.update_callback_status(task_id, "failed" if level == "retry" else "dead")
            emit({"event": "callback.failed", "task_id": task_id,
                  "reason": reason, "outcome": level})
            logger.warning(f"[Outbox] 回调地址被拒绝 task={task_id}: {reason}")
            return

        task = task_db.get_task(task_id)
        if task and task.get("status") not in TERMINAL_STATUSES:
            # 复用路径预挂的回调：任务还没终态，顺延等待，不消耗重试次数
            task_db.defer_callback(outbox_id, 15.0)
            return
        if task:
            # 事件名以任务实际终态为准（复用预挂时只能猜）
            event = ("task.success" if task.get("status") == "success"
                     else "task.failed")
            if event != (row.get("event") or ""):
                row = {**row, "event": event}
        payload = build_payload(row, task)
        headers = {
            "X-Task-Id": str(task_id),
            "X-Event": str(row.get("event") or ""),
            "X-Attempt": str(row.get("attempts") or 1),
            "X-Request-Id": f"cb-{outbox_id}",
        }
        if settings.callback_secret:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["X-Signature"] = hmac.new(
                settings.callback_secret.encode("utf-8"), body,
                hashlib.sha256).hexdigest()

        ok, reason = _post(url, payload, headers, settings.callback_timeout_seconds)
        if ok:
            task_db.complete_callback(outbox_id)
            task_db.update_callback_status(task_id, "ok")
            emit({"event": "callback.success", "task_id": task_id,
                  "attempt": int(row.get("attempts") or 1)})
            logger.info(f"[Outbox] 回调成功 task={task_id} 第 {row.get('attempts')} 次")
        else:
            outcome = task_db.retry_callback(
                outbox_id, reason, settings.callback_retries,
                settings.callback_retry_base)
            task_db.update_callback_status(
                task_id, "failed" if outcome == "retry" else "dead")
            emit({"event": "callback.failed", "task_id": task_id,
                  "reason": reason, "outcome": outcome})
            logger.warning(
                f"[Outbox] 回调失败 task={task_id} 第 {row.get('attempts')} 次: {reason}"
                f" → {outcome}")
