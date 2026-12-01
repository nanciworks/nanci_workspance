#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""xtable「沃尔玛店铺图片下载池」任务桥接。

轮询 MySQL 表 all_walmart_shop_image_task：
    待处理 → 原子认领(采集中) → 去重检查 → 提交采集服务 → 等结果 → 写回同一行

- 每次提交都采集：不做同店去重，重复提交各自生成新结果（Excel 按店铺覆盖为最新）
- 失败：retry_count < XTABLE_MAX_RETRY 回「待处理」，否则「失败」+ error_message
- 兜底：认领超过 XTABLE_STALE_MINUTES 没有心跳的行回收为「待处理」

配置（环境变量）：
    WALMART_API_BASE             采集服务地址，默认 http://127.0.0.1:8018
    WALMART_API_TOKEN            采集服务 token（同机 loopback 可空）
    XTABLE_DB_CONFIG             DB 配置路径，默认 config/yingdao_db.json
    XTABLE_POLL_SECONDS          空闲轮询间隔，默认 5
    XTABLE_MAX_RETRY             失败重试上限，默认 3
    XTABLE_STALE_MINUTES         认领超时回收分钟数，默认 60
    XTABLE_TASK_TIMEOUT_MINUTES  单任务等待上限，默认 120
    XTABLE_DUP_WINDOW_MINUTES    同店重复提交去重窗口，默认 60（窗口外=重新采集）

用法：
    python main.py xtable-bridge            # 常驻
    python main.py xtable-bridge --once     # 只处理一个任务后退出（测试）
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

import pymysql

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_CONFIG = os.path.join(ROOT, "config", "yingdao_db.json")
DEFAULT_API_BASE = "http://127.0.0.1:8018"
EXPORT_DIR = os.path.join(ROOT, "data", "exports")
FILES_BASE = os.environ.get("XTABLE_FILES_BASE", "http://files.hitb.pro:20008")

TABLE = "all_walmart_shop_image_task"
LINK_TABLE = "all_walmart_store_image_link"
ST_PENDING = "待处理"
ST_RUNNING = "采集中"
ST_OK = "成功"
ST_FAIL = "失败"
ST_SKIP = "跳过"

log = logging.getLogger("xtable_bridge")

# 前端（8021 页面）提交/重取时 set 该命名事件，桥接立刻开工；轮询仍兜底。
WAKE_EVENT = "Local\\WalmartPoolXtableWake"
MUTEX_NAME = "Local\\WalmartPoolXtableBridge"
_mutex_handle = None


def _setup_logging() -> None:
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    if sys.stdout is not None:  # pythonw 下没有控制台
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    try:
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(
            os.path.join(ROOT, "logs", "xtable_bridge.log"),
            maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8",
        )
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass


def _acquire_named_mutex() -> bool:
    """内核互斥体：进程启动瞬间并发也只允许一个桥接实例。"""
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not h:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _mutex_handle = h
        return True
    except Exception:
        return True


def _open_wake_event():
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                                     wintypes.LPCWSTR]
        h = k32.CreateEventW(None, True, False, WAKE_EVENT)  # manual-reset
        return h or None
    except Exception:
        return None


def _acquire_single_instance():
    """单实例：先抢内核互斥体（启动竞态也安全），再用文件锁兜底。"""
    if not _acquire_named_mutex():
        return None
    try:
        import msvcrt
    except ImportError:
        return True
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    path = os.path.join(ROOT, "logs", "xtable_bridge.lock")
    f = open(path, "a+")
    try:
        f.seek(0)  # 固定锁 offset 0，否则文件变长后两个进程各锁不同字节
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        f.close()
        return None


def normalize_seller_id(raw: str | None) -> str:
    """从完整店铺链接/纯数字里提取 seller_id。"""
    s = (raw or "").strip()
    m = re.search(r"(\d{4,})", s)
    return m.group(1) if m else s


class CollectApiError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Bridge:
    def __init__(self, db_config_path: str, api_base: str, token: str,
                 poll_seconds: float = 5.0, max_retry: int = 3,
                 stale_minutes: int = 60, task_timeout_minutes: int = 120,
                 concurrency: int = 4, max_pages: int = 5):
        self.db_config_path = db_config_path
        self.api_base = (api_base or DEFAULT_API_BASE).rstrip("/")
        self.token = token or ""
        self.poll_seconds = poll_seconds
        self.max_retry = max_retry
        self.stale_minutes = stale_minutes
        self.task_timeout_minutes = task_timeout_minutes
        self.concurrency = max(1, int(concurrency))
        self.max_pages = int(max_pages)
        self._stop = threading.Event()
        self._cfg = None
        self._wake = _open_wake_event()
        # 重试引擎：默认仍走 auto（HTTP）。本机是 RDP/软件渲染会话，
        # stealth gate 会拒掉真实浏览器，配 browser 只会在重试时全部暴毙；
        # 有 GPU 的机器可设 XTABLE_RETRY_ENGINE=browser 绕 robot wall。
        self.retry_engine = (os.environ.get("XTABLE_RETRY_ENGINE", "auto")
                             .strip().lower() or "auto")

    # ---------------- 空闲等待 ----------------
    def _idle_wait(self) -> None:
        """等下一轮：收到前端信号立刻返回，否则最多等 poll_seconds。"""
        if self._wake:
            try:
                import ctypes
                from ctypes import wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
                k32.ResetEvent.argtypes = [wintypes.HANDLE]
                r = k32.WaitForSingleObject(wintypes.HANDLE(self._wake),
                                            int(max(0.5, self.poll_seconds) * 1000))
                if r == 0:  # WAIT_OBJECT_0
                    k32.ResetEvent(wintypes.HANDLE(self._wake))
                return
            except Exception:
                pass
        self._stop.wait(self.poll_seconds)

    # ---------------- DB ----------------
    def connect(self) -> pymysql.Connection:
        if self._cfg is None:
            with open(self.db_config_path, encoding="utf-8") as f:
                self._cfg = json.load(f)
        return pymysql.connect(
            host=self._cfg["host"],
            user=self._cfg["user"],
            password=self._cfg["password"],
            database=self._cfg["database"],
            charset=self._cfg.get("charset", "utf8mb4"),
            connect_timeout=8,
            autocommit=True,
        )

    def reclaim_stale(self, minutes: int | None = None) -> int:
        m = self.stale_minutes if minutes is None else minutes
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE %s SET status=%%s, error_message=%%s "
                "WHERE status=%%s AND last_update_date < NOW() - INTERVAL %%s MINUTE" % TABLE,
                (ST_PENDING, "桥接超时回收，重新排队", ST_RUNNING, m),
            )
            n = cur.rowcount
            if n:
                log.warning("回收超时认领行 %d 条", n)
            return n

    def claim_next(self) -> dict | None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, seller_id, retry_count, force_rerun FROM %s "
                "WHERE status=%%s ORDER BY id ASC LIMIT 1" % TABLE,
                (ST_PENDING,),
            )
            row = cur.fetchone()
            if not row:
                return None
            rid, raw_sid, retry_count, force_rerun = row
            sid = normalize_seller_id(raw_sid)
            cur.execute(
                "UPDATE %s SET status=%%s, seller_id=%%s WHERE id=%%s AND status=%%s" % TABLE,
                (ST_RUNNING, sid, rid, ST_PENDING),
            )
            if cur.rowcount != 1:
                return None
            return {"id": rid, "seller_id": sid, "retry_count": int(retry_count or 0),
                    "force_rerun": bool(force_rerun)}

    def touch(self, row_id: int) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE %s SET status=status WHERE id=%%s" % TABLE, (row_id,))

    def mark_ok(self, row_id: int, product_count: int, image_count: int, urls: str,
                download_url: str = "", remark: str | None = None) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE %s SET status=%%s, product_count=%%s, image_count=%%s, "
                "image_urls=%%s, download_url=%%s, error_message=%%s, retry_count=0, "
                "force_rerun=0 WHERE id=%%s" % TABLE,
                (ST_OK, product_count, image_count, urls, download_url or None,
                 remark or None, row_id),
            )

    def mark_fail(self, row_id: int, message: str, retry_count: int) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE %s SET status=%%s, error_message=%%s, retry_count=%%s WHERE id=%%s" % TABLE,
                (ST_FAIL, message[:1000], retry_count, row_id),
            )

    def requeue(self, row_id: int, message: str, retry_count: int) -> None:
        """自动重试：不把中间错误暴露给页面（备注保持空）。"""
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE %s SET status=%%s, error_message=NULL, retry_count=%%s WHERE id=%%s" % TABLE,
                (ST_PENDING, retry_count, row_id),
            )

    # ---------------- HTTP ----------------
    def _request(self, method: str, path: str, payload: dict | None = None,
                 timeout: float = 40.0) -> tuple[int, str]:
        url = self.api_base + path
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        if self.token:
            req.add_header("X-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def submit(self, seller_id: str, force: bool = False, engine: str = "auto") -> int:
        payload = {
            "store_url": seller_id,
            "force": force,
            "engine": engine,
            "max_pages": self.max_pages,
        }
        path = "/api/walmart/collect?cache=%s" % ("false" if force else "true")
        status, body = self._request("POST", path, payload)
        if status not in (200, 201, 202):
            raise CollectApiError(status, body[:500])
        try:
            return int(json.loads(body)["task_id"])
        except (KeyError, ValueError, TypeError) as e:
            raise CollectApiError(status, "响应解析失败: %s" % body[:300]) from e

    def get_task(self, task_id: int, wait_seconds: int = 60) -> dict:
        status, body = self._request(
            "GET",
            "/api/walmart/tasks/%d?wait_seconds=%d&view=meta" % (task_id, wait_seconds),
            timeout=wait_seconds + 30,
        )
        if status != 200:
            raise CollectApiError(status, body[:500])
        return json.loads(body)

    def get_links_csv(self, task_id: int) -> list[dict]:
        """逐商品链接（csv：title/image_url/product_url/price/page）。"""
        status, body = self._request("GET", "/api/walmart/tasks/%d/images?format=csv" % task_id,
                                     timeout=60)
        if status != 200:
            raise CollectApiError(status, body[:500])
        rows = []
        for rec in csv.DictReader(io.StringIO(body)):
            url = (rec.get("image_url") or "").strip()
            if not url:
                continue
            rows.append({
                "title": (rec.get("title") or "").strip(),
                "image_url": url,
                "product_url": (rec.get("product_url") or "").strip(),
                "price": (rec.get("price") or "").strip(),
            })
        return rows

    def save_excel(self, row_id: int, seller_id: str, links: list[dict]) -> str:
        """生成竖向整店 Excel（店铺ID / 序号 / 图片链接，一行一条），返回下载地址。"""
        import openpyxl

        os.makedirs(EXPORT_DIR, exist_ok=True)
        name = "%s.xlsx" % seller_id
        path = os.path.join(EXPORT_DIR, name)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "图片链接"
        ws.append(["店铺id", "序号", "图片链接"])
        for i, l in enumerate(links, 1):
            ws.append([seller_id, i, l["image_url"]])
        ws.column_dimensions["A"].width = 14
        ws.column_dimensions["B"].width = 8
        ws.column_dimensions["C"].width = 100
        tmp = path + ".tmp"
        wb.save(tmp)
        os.replace(tmp, path)
        return "%s/d/%s" % (FILES_BASE.rstrip("/"), seller_id)

    def save_links(self, task_id: int, seller_id: str, links: list[dict]) -> None:
        """明细表按店铺保留最新一次采集结果（重复采集覆盖旧明细）。"""
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM %s WHERE seller_id=%%s" % LINK_TABLE, (seller_id,))
            if not links:
                return
            cur.executemany(
                "INSERT INTO %s (task_id, seller_id, image_url, product_url) "
                "VALUES (%%s,%%s,%%s,%%s)" % LINK_TABLE,
                [(task_id, seller_id, l["image_url"], l["product_url"] or None)
                 for l in links],
            )

    # ---------------- flow ----------------
    def wait_task(self, row_id: int, task_id: int) -> dict | None:
        deadline = time.monotonic() + self.task_timeout_minutes * 60
        while time.monotonic() < deadline:
            self.touch(row_id)
            t = self.get_task(task_id, wait_seconds=60)
            st = t.get("status")
            if st in ("success", "failed", "cancelled", "dead"):
                return t
        return None

    def handle(self, row: dict) -> None:
        rid, sid = row["id"], row["seller_id"]
        log.info("认领 #%d seller_id=%s", rid, sid)

        if not sid or not re.fullmatch(r"\d{4,}", sid):
            self.mark_fail(rid, "seller_id 非法: %r" % sid, row["retry_count"])
            log.warning("#%d seller_id 非法，直接失败", rid)
            return

        try:
            # 首次走 auto（HTTP 快）；重试引擎见 retry_engine（默认 auto）
            engine = self.retry_engine if row["retry_count"] > 0 else "auto"
            task_id = self.submit(sid, force=row["force_rerun"], engine=engine)
            log.info("#%d 已提交采集任务 task_id=%d engine=%s pages=%d",
                     rid, task_id, engine, self.max_pages)
        except CollectApiError as e:
            self._on_error(rid, row["retry_count"], "提交失败(%s): %s" % (e.status, str(e)))
            return

        try:
            t = self.wait_task(rid, task_id)
        except (CollectApiError, OSError) as e:
            self._on_error(rid, row["retry_count"], "等待结果异常: %s" % e)
            return

        if t is None:
            self._on_error(rid, row["retry_count"], "等待超时（>%d 分钟）" % self.task_timeout_minutes)
            return

        st = t.get("status")
        if st != "success":
            msg = (t.get("error_msg") or t.get("error") or t.get("error_message")
                   or ("采集任务状态: %s" % st))
            self._on_error(rid, row["retry_count"], str(msg))
            return

        try:
            links = self.get_links_csv(task_id)
        except (CollectApiError, OSError) as e:
            self._on_error(rid, row["retry_count"], "取图片链接失败: %s" % e)
            return

        self.save_links(rid, sid, links)
        uniq_urls = list(dict.fromkeys(l["image_url"] for l in links))
        file_url = self.save_excel(rid, sid, links)
        product_count = int(t.get("product_count") or 0)
        # 空店是合法结果（页面明确返回“没有结果”），但页面上要和普通成功区分开；
        # 解析到 0 条但没判定为空店的，不冒充“店铺无产品”，仍按普通成功记。
        remark = "店铺无产品" if bool(t.get("empty_store")) else None
        # 下载列存 seller_id（页面按 data_format 模板拼出下载地址，显示蓝色 id）
        self.mark_ok(rid, product_count, len(uniq_urls), "\n".join(uniq_urls), sid,
                     remark=remark)
        log.info("#%d 完成：商品 %d，图片链接 %d，Excel %s%s",
                 rid, product_count, len(uniq_urls), file_url,
                 "（店铺无产品）" if remark else "")

    # 输入类错误重试无意义，直接失败，避免无效店铺反复占用代理/浏览器
    _PERMANENT_ERRORS = ("INVALID_INPUT", "store not found", "seller_id 非法",
                         "提交失败(400")

    def _on_error(self, row_id: int, retry_count: int, message: str) -> None:
        n = retry_count + 1
        if any(k in message for k in self._PERMANENT_ERRORS):
            self.mark_fail(row_id, message, n)
            log.error("#%d 失败（%d/%d）：%s → 终止（不可重试）",
                      row_id, n, self.max_retry, message)
            return
        if n < self.max_retry:
            self.requeue(row_id, message, n)
            log.warning("#%d 失败（%d/%d）：%s → 重新排队", row_id, n, self.max_retry, message)
        else:
            self.mark_fail(row_id, message, n)
            log.error("#%d 失败（%d/%d）：%s → 终止", row_id, n, self.max_retry, message)

    def _worker(self, index: int) -> None:
        while not self._stop.is_set():
            if index == 0:
                try:
                    self.reclaim_stale()
                except Exception:  # noqa: BLE001
                    log.exception("回收超时认领失败")
            try:
                row = self.claim_next()
            except Exception as e:  # noqa: BLE001
                log.exception("认领失败: %s", e)
                self._idle_wait()
                continue
            if not row:
                self._idle_wait()
                continue
            try:
                self.handle(row)
            except Exception as e:  # noqa: BLE001 - 单任务异常不拖垮进程
                log.exception("#%d 处理异常: %s", row["id"], e)
                try:
                    self._on_error(row["id"], row["retry_count"], "桥接异常: %s" % e)
                except Exception:  # noqa: BLE001
                    log.exception("#%d 标记失败也失败", row["id"])

    def _heartbeat(self) -> None:
        path = os.path.join(ROOT, "logs", "xtable_bridge.heartbeat")
        while not self._stop.is_set():
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(str(int(time.time())))
            except OSError:
                pass
            self._stop.wait(15)

    def run(self, once: bool = False) -> None:
        log.info("桥接启动：api=%s poll=%.1fs max_retry=%d concurrency=%d "
                 "max_pages=%d retry_engine=%s",
                 self.api_base, self.poll_seconds, self.max_retry, self.concurrency,
                 self.max_pages, self.retry_engine)
        self.reclaim_stale(minutes=min(10, self.stale_minutes))
        if not once:
            threading.Thread(target=self._heartbeat, daemon=True, name="bridge-hb").start()
        if once:
            self.reclaim_stale()
            row = self.claim_next()
            if row:
                try:
                    self.handle(row)
                except Exception as e:  # noqa: BLE001
                    log.exception("#%d 处理异常: %s", row["id"], e)
                    self._on_error(row["id"], row["retry_count"], "桥接异常: %s" % e)
            else:
                log.info("当前没有待处理任务")
            return
        threads = [
            threading.Thread(target=self._worker, args=(i,), daemon=True,
                             name="bridge-%d" % i)
            for i in range(self.concurrency)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


def run_bridge(once: bool = False, poll: float | None = None,
               api_base: str | None = None) -> int:
    _setup_logging()
    lock = None
    if not once:
        lock = _acquire_single_instance()
        if lock is None:
            log.info("已有桥接实例在运行，退出")
            return 0
    db_cfg = os.environ.get("XTABLE_DB_CONFIG", DEFAULT_DB_CONFIG)
    bridge = Bridge(
        db_config_path=db_cfg,
        api_base=api_base or os.environ.get("WALMART_API_BASE", DEFAULT_API_BASE),
        token=os.environ.get("WALMART_API_TOKEN", ""),
        poll_seconds=float(poll if poll is not None else os.environ.get("XTABLE_POLL_SECONDS", 5)),
        max_retry=int(os.environ.get("XTABLE_MAX_RETRY", 3)),
        stale_minutes=int(os.environ.get("XTABLE_STALE_MINUTES", 60)),
        task_timeout_minutes=int(os.environ.get("XTABLE_TASK_TIMEOUT_MINUTES", 120)),
        concurrency=int(os.environ.get("XTABLE_CONCURRENCY", 4)),
        max_pages=int(os.environ.get("XTABLE_MAX_PAGES", 5)),
    )
    bridge.run(once=once)
    return 0


if __name__ == "__main__":
    sys.exit(run_bridge("--once" in sys.argv))
