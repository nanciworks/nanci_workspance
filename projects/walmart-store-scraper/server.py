"""FastAPI 服务：沃尔玛店铺商品采集任务接口（优化后）。

启动（worker 在 lifespan 里自动起后台线程）：
    uvicorn server:app --host 0.0.0.0 --port 8018
    （或 python main.py serve）

接口（v1 与兼容别名）：
    POST   /api/walmart/collect            提交采集任务
    GET    /api/walmart/collect            快捷提交（query 传参，可 wait_seconds）
    GET    /api/walmart/tasks              列表（status 过滤 / 分页 / 状态计数）
    GET    /api/walmart/tasks/{id}         任务状态 + 结果
    DELETE /api/walmart/tasks/{id}         取消任务（running → 协作取消）
    GET    /api/walmart/tasks/{id}/images  图片链接导出（json/txt/csv）
    GET    /api/walmart/tasks/{id}/products 商品分页
    GET    /api/walmart/proxies            节点池健康（5s 缓存）
    GET    /api/walmart/events             SSE 实时事件流（断线续传）
    GET    /api/walmart/events/recent      最近事件回放
    GET    /api/walmart/health             健康检查（兼容别名）
    GET    /health/live | /health/ready    存活 / 就绪探针
    GET    /metrics                        Prometheus 指标（本地或带 token）
    GET    /admin                          监控面板（仅 loopback）
    /api/v1/{site}/...                     v1 版本化别名（site=walmart）

鉴权：
- loopback（127.0.0.1 / ::1）：放行；
- 非 loopback：必须携带 X-Token（WALMART_API_TOKEN）；未配置 token 时一律 401（默认拒绝）。
"""
from __future__ import annotations

import asyncio
import csv as _csv
import io as _io
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

import task_db
from config.settings import settings
from core.keys import natural_key as make_natural_key, params_digest
from core.models import TERMINAL_STATUSES
from core.security import constant_time_equals, validate_callback_url
from core.validation import (
    validate_collect_params,
    validate_store_input,
    validate_task_input,
)
from core.walmart_urls import TASK_TYPES
from utils.event_bus import emit
from utils.logger import clear_log_context, set_log_context
from worker import start_worker, stop_worker

# Windows Proactor 事件循环在客户端中断连接时会刷 _call_connection_lost 栈
if sys.platform == "win32":
    from asyncio.proactor_events import _ProactorBasePipeTransport

    _orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

    def _quiet_call_connection_lost(self, exc):
        try:
            _orig_call_connection_lost(self, exc)
        except (ConnectionResetError, ConnectionAbortedError):
            pass

    _ProactorBasePipeTransport._call_connection_lost = _quiet_call_connection_lost

API_TOKEN = settings.api_token
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
VALID_MODES = ("all", "tagged", "custom")
VALID_SITES = ("walmart",)
VALID_VIEWS = ("full", "compact", "urls", "meta")
PRODUCT_FIELDS = ("seller_id", "title", "image_url", "product_url", "price",
                  "price_value", "currency", "tags", "promo_tags",
                  "delivery_badges", "category", "page", "extracted_at")
INCLUDE_BLOCKS = ("products", "image_urls", "missing_pages", "cost", "params")
PUBLIC_PATHS = {"/api/walmart/health"}

# 语义错误码：error.code 不再回填 HTTP 状态字符串
API_STATUS_CODES = {
    400: "INVALID_INPUT",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL",
    503: "NOT_READY",
}


def _new_request_id() -> str:
    return "req_" + uuid.uuid4().hex[:16]


def _api_error_code(status_code: int, explicit: str = "") -> str:
    return explicit or API_STATUS_CODES.get(int(status_code), str(status_code))


def _raise_api(status_code: int, detail: str, code: str = "",
               headers: Optional[dict] = None):
    """抛带语义码的 HTTPException（api_code 供 exception handler 读取）。"""
    exc = HTTPException(status_code=status_code, detail=detail, headers=headers)
    if code:
        exc.api_code = code  # type: ignore[attr-defined]
    raise exc


def _record_submit_reject_code(code: str, route: str,
                               message: str = "") -> None:
    """提交校验被拒：指标 + 事件留痕（被拒不再无痕）。"""
    try:
        from observability.metrics import SUBMIT_REJECTED
        SUBMIT_REJECTED.labels(code=code or "INVALID_INPUT",
                               route=route).inc()
    except Exception:
        pass
    try:
        emit({"event": "submit.rejected",
              "code": code or "INVALID_INPUT", "route": route,
              "message": (message or "")[:300]})
    except Exception:
        pass


def _record_submit_reject(exc: HTTPException, route: str) -> None:
    code = getattr(exc, "api_code", "") or _api_error_code(exc.status_code)
    _record_submit_reject_code(code, route, str(exc.detail))


# ── 图片代理（admin 看图不依赖查看端到 Walmart CDN 的连通性）──────────────
IMAGE_HOST_SUFFIXES = (".walmartimages.com",)
IMAGE_MAX_BYTES = 5 * 1024 * 1024
_image_cache: "OrderedDict[str, tuple]" = OrderedDict()
_image_cache_lock = threading.Lock()
_IMAGE_CACHE_ENTRIES = 200


def _check_image_url(url: str) -> str:
    """只允许 Walmart 图片 CDN（防 SSRF）：http(s) + *.walmartimages.com。"""
    try:
        p = urllib.parse.urlparse(url or "")
    except Exception:
        p = None
    host = (p.hostname or "").lower() if p else ""
    if (not p or p.scheme not in ("http", "https")
            or not (host == "walmartimages.com"
                    or any(host.endswith(s) for s in IMAGE_HOST_SUFFIXES))):
        _raise_api(400, "image url not allowed (only *.walmartimages.com)",
                   "INVALID_INPUT")
    return url


class _SafeImageRedirect(urllib.request.HTTPRedirectHandler):
    """重定向目标同样必须落在图片 CDN 白名单内。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_image_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_image(url: str) -> tuple:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/131.0 Safari/537.36",
    })
    # 直连，避免本机 v2rayN 等系统代理干扰；重定向做二次白名单校验
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _SafeImageRedirect())
    with opener.open(req, timeout=15) as r:
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            _raise_api(502, f"upstream is not an image ({ctype or 'unknown'})",
                       "UPSTREAM_ERROR")
        data = r.read(IMAGE_MAX_BYTES + 1)
    if len(data) > IMAGE_MAX_BYTES:
        _raise_api(502, "image too large", "UPSTREAM_ERROR")
    return data, ctype

_rate_lock = threading.Lock()
_rate_buckets: dict = {}
_proxies_cache = {"ts": 0.0, "data": None}


def _is_loopback(req: Request) -> bool:
    host = req.client.host if req.client else ""
    # 反代场景：带转发头的请求不能按 loopback 放行（否则外部可绕过 token）
    if getattr(settings, "trust_proxy", False):
        forwarded = any(req.headers.get(h) for h in
                        ("x-forwarded-for", "cf-connecting-ip", "x-real-ip"))
        if forwarded:
            return False
    return host in LOCAL_HOSTS


def _is_public(path: str) -> bool:
    if path in PUBLIC_PATHS:
        return True
    if path.startswith("/api/v1/") and path.endswith("/health"):
        return True
    return False


def _token_ok(req: Request) -> bool:
    token = req.headers.get("X-Token")
    if not API_TOKEN:
        return False  # 默认拒绝：未配置 token 时非本地一律拒绝
    return constant_time_equals(token, API_TOKEN)


def _rate_limited(key: str) -> bool:
    limit = settings.rate_limit_per_min
    if limit <= 0:
        return False
    now = time.time()
    with _rate_lock:
        # 防御性清理：长期运行时不无限累积 key
        if len(_rate_buckets) > 2000:
            for k in [k for k, v in _rate_buckets.items()
                      if not v or v[-1] <= now - 60]:
                _rate_buckets.pop(k, None)
        hits = [t for t in _rate_buckets.get(key, []) if t > now - 60]
        if len(hits) >= limit:
            _rate_buckets[key] = hits
            return True
        hits.append(now)
        _rate_buckets[key] = hits
    return False


def _client_key(req: Request) -> str:
    if getattr(settings, "trust_proxy", False):
        xff = req.headers.get("x-forwarded-for") or ""
        if xff:
            return xff.split(",")[0].strip()
    return req.headers.get("X-Token") or (req.client.host if req.client else "unknown")


@asynccontextmanager
async def lifespan(app: FastAPI):
    task_db.init_table()
    reaped = task_db.reset_expired_leases()
    if reaped:
        print(f"[startup] 回收 {reaped} 个租约过期的 running 任务")
    supervisor = None
    if settings.serve_worker:
        if settings.worker_mode == "process":
            from worker_supervisor import start_supervisor
            supervisor = start_supervisor()
            print("[startup] worker 监督进程已起（每实例一个子进程）")
        else:
            start_worker()
            print("[startup] worker 已起")
    else:
        print("[startup] 本机不启动 worker（WALMART_SERVE_WORKER=0）")
    yield
    if supervisor is not None:
        from worker_supervisor import stop_supervisor
        stop_supervisor()
    stop_worker()
    print("[shutdown] worker 已停")


app = FastAPI(title="Walmart Store Collect API", version="1.1.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def observability_middleware(req: Request, call_next):
    rid = req.headers.get("X-Request-ID") or _new_request_id()
    req.state.request_id = rid
    set_log_context(request_id=rid)
    started = time.perf_counter()
    status_code = 500
    try:
        resp = await call_next(req)
        status_code = resp.status_code
        resp.headers["X-Request-ID"] = rid
        return resp
    finally:
        route = ""
        try:
            route = getattr(req.scope.get("route"), "path", "") or "unmatched"
        except Exception:
            route = "unmatched"
        try:
            from observability.metrics import HTTP_DURATION, HTTP_REQUESTS
            HTTP_REQUESTS.labels(method=req.method, route=route,
                                 status=str(status_code)).inc()
            HTTP_DURATION.labels(method=req.method, route=route).observe(
                time.perf_counter() - started)
        except Exception:
            pass
        clear_log_context()


def _deny(req: Request, message: str, status_code: int,
          headers: Optional[dict] = None) -> JSONResponse:
    rid = getattr(req.state, "request_id", "") or _new_request_id()
    code = _api_error_code(status_code)
    return JSONResponse(
        {"detail": message,
         "error": {"code": code, "message": message,
                   "request_id": rid, "http_status": int(status_code)}},
        status_code=status_code,
        headers={**(headers or {}), "X-Request-ID": rid},
    )


@app.middleware("http")
async def auth_middleware(req: Request, call_next):
    path = req.url.path
    loopback = _is_loopback(req)

    # /admin：仅 loopback，且不接受任何反向代理转发头（防同机反代绕过）
    if path.startswith("/admin"):
        forwarded = any(req.headers.get(h) for h in
                        ("x-forwarded-for", "cf-connecting-ip", "cdn-loop"))
        if not loopback or forwarded:
            return _deny(req, "admin only local", 403)
        return await call_next(req)

    # /metrics：非 loopback 需要 token
    if path.startswith("/metrics"):
        if not loopback and not _token_ok(req):
            return _deny(req, "unauthorized", 401)
        return await call_next(req)

    # /api/*：loopback 放行；非 loopback 必须有效 token（默认拒绝）
    if path.startswith("/api/") and not _is_public(path):
        if not loopback and not _token_ok(req):
            return _deny(req, "unauthorized", 401)

    if path.startswith("/api/") and (path.endswith("/collect")
                                     or path.endswith("/collect/batch")):
        if _rate_limited(_client_key(req)):
            return _deny(req, "rate limited", 429, {"Retry-After": "60"})

    return await call_next(req)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(req: Request, exc: StarletteHTTPException):
    rid = getattr(req.state, "request_id", "") or _new_request_id()
    code = _api_error_code(exc.status_code,
                           getattr(exc, "api_code", "") or "")
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error": {"code": code, "message": str(exc.detail),
                      "request_id": rid, "http_status": int(exc.status_code)},
        },
        headers={**(getattr(exc, "headers", None) or {}), "X-Request-ID": rid},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(req: Request, exc: RequestValidationError):
    rid = getattr(req.state, "request_id", "") or _new_request_id()
    return JSONResponse(
        status_code=422,
        content={
            "detail": jsonable_encoder(exc.errors()),
            "error": {"code": "VALIDATION_ERROR", "message": "请求参数校验失败",
                      "request_id": rid, "http_status": 422},
        },
        headers={"X-Request-ID": rid},
    )


# ── Schemas ──────────────────────────────────────────────────────────────

class CollectRequest(BaseModel):
    # 未知字段直接 422（VALIDATION_ERROR），不再静默忽略后误报"店铺输入为空"
    model_config = ConfigDict(extra="forbid")

    store_url: str = Field(
        "", max_length=500,
        description="店铺链接或纯数字 seller_id（task_type=store 时必填）",
    )
    task_type: str = Field(
        "store",
        description="任务类型：store/product/search/category/suggest/related/lookup",
    )
    item_id: Optional[str] = Field(None, max_length=200,
                                   description="商品 ID 或 /ip/ 链接（product/related）")
    product_url: Optional[str] = Field(None, max_length=500,
                                       description="商品链接（product/related，与 item_id 二选一）")
    keyword: Optional[str] = Field(None, max_length=200,
                                   description="搜索关键词（search）")
    sort: Optional[str] = Field(None, description="搜索排序：best_match/price_low/price_high/rating_high/newest")
    category: Optional[str] = Field(None, max_length=500,
                                    description="类目 preset/URL/slug（category）")
    prefix_keyword: Optional[str] = Field(None, max_length=200,
                                          description="联想词前缀（suggest）")
    category_id: Optional[str] = Field(None, max_length=50,
                                       description="联想词类目限定（suggest）")
    items: Optional[List[str]] = Field(None, description="批量商品 ID/链接（lookup）")
    related_kind: Optional[str] = Field(None, description="关联类型：all/frequently_bought_together/similar_items/sponsored")
    mode: str = Field("all", description="采集模式：all=全部商品 / tagged=仅带促销标签商品")
    exclude_clothing: bool = Field(False, description="是否跳过服装类商品（标题关键词判定）")
    max_pages: Optional[int] = Field(None, ge=1, le=200,
                                     description="最多翻页数；不传=翻到空店为止")
    download: bool = Field(False, description="是否下载商品图片到本地")
    page_wait: Optional[int] = Field(None, ge=5, le=180, description="翻页间隔秒数")
    callback_url: Optional[str] = Field(None, max_length=500,
                                        description="任务完成后的回调地址（webhook）")
    force: bool = Field(False, description="跳过复用，强制新建")
    priority: int = Field(0, ge=0, le=100, description="任务优先级（越大越先）")
    engine: Optional[str] = Field(None, description="采集引擎：auto/http/browser")
    view: str = Field("full", description="返回视图：full/compact/urls/meta")
    fields: Optional[str] = Field(None, description="商品字段白名单（逗号分隔）")
    include: Optional[str] = Field(None, description="结果块：products,image_urls,missing_pages,cost,params")
    tags: Optional[List[str]] = Field(None, description="mode=custom 时的目标标签")
    exclude_keywords: Optional[List[str]] = Field(None, description="标题排除关键词")
    price_min: Optional[float] = Field(None, ge=0, description="最低价（美元）")
    price_max: Optional[float] = Field(None, ge=0, description="最高价（美元）")
    categories: Optional[List[str]] = Field(None, description="类目/标题关键词")
    ip: Optional[str] = Field(None, description="钉住出口 IP")
    segment: Optional[str] = Field(None, description="优先网段，如 104.221.132")
    exclude_ips: Optional[List[str]] = Field(None, description="排除 IP 列表")
    proxy_strategy: Optional[str] = Field(None, description="random/round_robin/on_fail/score")
    country: Optional[str] = Field(None, description="国家池：US/DE/GB/any（默认按轮询分配）")
    resume_page: int = Field(1, ge=1, le=200, description="从第 N 页开始（断点续采）")


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: List[dict] = Field(..., description="任务列表，每项至少含 store_url")
    defaults: dict = Field(default_factory=dict, description="所有任务的默认参数")
    callback_url: Optional[str] = Field(None, max_length=500)
    concurrency: Optional[int] = Field(None, ge=1, le=64,
                                       description="建议并发（客户端自律，服务端按队列准入）")
    view: str = Field("compact")


class TaskCreateResp(BaseModel):
    task_id: int
    seller_id: str
    reused: bool = False
    cached: bool = False
    status_url: str = ""


class TaskCancelResp(BaseModel):
    ok: bool
    task_id: int
    state: str = ""


# ── Helpers ──────────────────────────────────────────────────────────────

def _load_result(t: dict) -> Optional[dict]:
    """读取任务结果：优先 ResultStore（result_ref），兼容旧库内联 result。"""
    ref = t.get("result_ref")
    if ref:
        try:
            from results import get_result_store
            return get_result_store().get(ref)
        except Exception:
            return None
    raw = t.get("result")
    if raw:
        try:
            return json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return None
    return None


def _parse_csv(value) -> List[str]:
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def _shape_result(result: Optional[dict], view: str = "full",
                  fields: Optional[str] = None,
                  include: Optional[str] = None) -> Optional[dict]:
    """按 view/fields/include 裁剪结果（提交与查询均可指定）。"""
    if not result:
        return None
    view = view if view in VALID_VIEWS else "full"
    products = result.get("products") or []
    field_list = [f for f in _parse_csv(fields) if f in PRODUCT_FIELDS] or None
    include_blocks = [b for b in _parse_csv(include) if b in INCLUDE_BLOCKS]

    def _p(p: dict) -> dict:
        if not field_list:
            return p
        return {k: p.get(k) for k in field_list if k in p}

    urls = result.get("image_urls") or [p.get("image_url") for p in products
                                        if p.get("image_url")]
    if view == "meta":
        # 只回元信息小对象（商品明细省略）；文档口径：meta=统计摘要，非 null
        return {
            "seller_id": result.get("seller_id"),
            "ok": result.get("ok"),
            "reason": result.get("reason"),
            "error_code": result.get("error_code") or "",
            "product_count": result.get("product_count", len(products)),
            "image_count": len(urls),
            "pages_done": result.get("pages_done"),
            "cost_seconds": result.get("cost_seconds"),
            "finished_at": result.get("finished_at"),
            "partial": bool(result.get("partial")),
            "empty_store": bool(result.get("empty_store")),
            "missing_pages": result.get("missing_pages") or [],
            "quality": result.get("quality"),
        }
    if view == "urls" and not include_blocks:
        return {"seller_id": result.get("seller_id"), "count": len(urls),
                "image_urls": urls}
    if include_blocks:
        out: dict = {}
        if "products" in include_blocks:
            out["products"] = [_p(p) for p in products]
        if "image_urls" in include_blocks:
            out["image_urls"] = urls
        if "missing_pages" in include_blocks:
            out["missing_pages"] = result.get("missing_pages") or []
        if "cost" in include_blocks:
            out["cost_seconds"] = result.get("cost_seconds")
        if "params" in include_blocks:
            out["params"] = result.get("params")
        for k in ("seller_id", "product_count", "ok", "reason", "error_code",
                  "partial", "empty_store", "pages_done"):
            out[k] = result.get(k)
        out["quality"] = result.get("quality")
        out["data"] = result.get("data")
        return out
    if view == "compact":
        return {
            "seller_id": result.get("seller_id"),
            "product_count": result.get("product_count", len(products)),
            "image_count": len(urls),
            "ok": result.get("ok"),
            "reason": result.get("reason"),
            "error_code": result.get("error_code") or "",
            "partial": bool(result.get("partial")),
            "missing_pages": result.get("missing_pages") or [],
            "empty_store": bool(result.get("empty_store")),
            "pages_done": result.get("pages_done"),
            "cost_seconds": result.get("cost_seconds"),
            "finished_at": result.get("finished_at"),
            "quality": result.get("quality"),
            "data": result.get("data"),
            "products": [_p(p) for p in products],
        }
    out = dict(result)
    if field_list:
        out["products"] = [_p(p) for p in products]
    return out


def _serialize_task(t: dict, include_result: bool = True, view: str = "full",
                    fields: Optional[str] = None,
                    include: Optional[str] = None) -> dict:
    out = dict(t)
    raw = out.pop("result", None)
    # 内部调度字段不对外暴露
    out.pop("lease_id", None)
    out.pop("lease_expires_at", None)
    out.pop("params_digest", None)
    if out.get("params"):
        try:
            out["params"] = json.loads(out["params"])
        except Exception:
            pass
    if out.get("missing_pages"):
        try:
            out["missing_pages"] = json.loads(out["missing_pages"])
        except Exception:
            pass
    else:
        out["missing_pages"] = []
    out["partial"] = bool(out.get("partial"))
    out["empty_store"] = bool(out.get("empty_store"))
    out["cancel_requested"] = bool(out.get("cancel_requested"))
    out["callback_status"] = out.get("callback_status") or ""
    if include_result:
        full = _load_result(t) if (t.get("result_ref") or raw) else None
        if full is not None and "quality" not in full:
            try:
                from core.quality import evaluate_quality
                full["quality"] = evaluate_quality(full, t)
            except Exception:
                pass
        out["result"] = _shape_result(full, view, fields, include)
    else:
        out.pop("result", None)
    return out


def _validate_site(site: str) -> None:
    if site not in VALID_SITES:
        _raise_api(404, f"unknown site: {site}", "NOT_FOUND")


def _signal_workers() -> None:
    """新任务入库后唤醒空闲 worker（失败静默，轮询兜底）。"""
    try:
        from worker import wake_workers
        wake_workers()
    except Exception:
        pass


def _create_collect_task(
    store_url: str, mode: str, exclude_clothing: bool,
    max_pages: Optional[int], download: bool, page_wait: Optional[int],
    callback_url: Optional[str] = None, force: bool = False,
    use_cache: bool = True, priority: int = 0, site: str = "walmart",
    extra: Optional[dict] = None, batch_id: Optional[int] = None,
) -> tuple:
    """POST/GET/Batch 共用的建任务逻辑。非法输入抛 HTTPException(400/429)。

    幂等/缓存（优化计划书 §3.3）：
      - natural_key = site + seller_id + 结果参数摘要（URL 与纯数字 ID 归一）
      - 同 natural_key 已有 pending/running → 复用
      - 近期 success（同参数、缓存窗口内）→ 复用结果
      - force=True 跳过以上所有复用
    """
    _validate_site(site)
    if mode not in VALID_MODES:
        _raise_api(400, f"invalid mode: {mode}（可选 all / tagged / custom）",
                   "INVALID_INPUT")
    extra = dict(extra or {})
    engine = (extra.get("engine") or "").lower()
    if engine and engine not in ("auto", "http", "browser"):
        _raise_api(400, f"invalid engine: {engine}（auto/http/browser）",
                   "INVALID_INPUT")
    strat = (extra.get("proxy_strategy") or "").lower()
    if strat and strat not in ("random", "round_robin", "on_fail", "score"):
        _raise_api(400, f"invalid proxy_strategy: {strat}", "INVALID_INPUT")
    country = (extra.get("country") or "").strip().upper()
    if country and country not in ("US", "DE", "GB", "ANY", "ALL"):
        _raise_api(400, f"invalid country: {country}（US/DE/GB/any）",
                   "INVALID_INPUT")
    if country in ("ANY", "ALL"):
        extra["country"] = None
    if mode == "custom" and not any(extra.get(k) for k in
                                    ("tags", "exclude_keywords", "categories",
                                     "price_min", "price_max")):
        _raise_api(400,
                   "custom 模式需要 tags / exclude_keywords / categories / price_min / price_max 之一",
                   "INVALID_INPUT")
    task_type = (extra.get("task_type") or "store").lower()
    if task_type not in TASK_TYPES:
        _raise_api(400,
                   f"invalid task_type: {task_type}（可选 {'/'.join(TASK_TYPES)}）",
                   "INVALID_INPUT")
    if task_type == "store":
        if not (store_url or "").strip() and extra.get("items"):
            _raise_api(400,
                       "items 需配合 task_type=lookup 使用（store_url 为空且收到 items）",
                       "INVALID_INPUT")
        store_info = validate_store_input(store_url)
        if not store_info["ok"]:
            _raise_api(400, "; ".join(store_info["errors"]), "INVALID_INPUT")
        seller_id = store_info["seller_id"]
        key_target = seller_id
        store_clean = store_url.strip()
        input_warnings = list(store_info["warnings"])
    else:
        tv = validate_task_input(task_type, extra)
        if not tv["ok"]:
            _raise_api(400, "; ".join(tv["errors"]), "INVALID_INPUT")
        seller_id = ""
        key_target = f"{task_type}:{tv['target']}"
        store_clean = tv["target"]
        input_warnings = list(tv["warnings"])
    param_check = validate_collect_params(
        {"mode": mode, "engine": extra.get("engine"),
         "proxy_strategy": extra.get("proxy_strategy"),
         "callback_url": callback_url, "max_pages": max_pages,
         "page_wait": page_wait,
         **{k: extra.get(k) for k in ("tags", "exclude_keywords",
                                      "categories", "price_min", "price_max")}},
        callback_allow_private=settings.callback_allow_private)
    if not param_check["ok"]:
        _raise_api(400, "; ".join(param_check["errors"]), "INVALID_INPUT")

    params = {
        "mode": mode,
        "exclude_clothing": exclude_clothing,
        "max_pages": max_pages,
        "download": download,
        "page_wait": page_wait,
        "callback_url": callback_url,
        **{k: v for k, v in extra.items() if v not in (None, "", [])},
    }
    params["task_type"] = task_type
    if input_warnings or param_check["warnings"]:
        params["input_warnings"] = input_warnings + param_check["warnings"]
    digest = params_digest(params)
    nkey = make_natural_key(site, key_target, digest)

    if not force:
        active = task_db.find_active_task(nkey)
        if active:
            return int(active["id"]), seller_id, True, False
        if use_cache and settings.cache_hours > 0:
            cached = task_db.find_recent_success(
                nkey, mode=mode,
                within_seconds=int(settings.cache_hours * 3600))
            if cached:
                return int(cached["id"]), seller_id, True, True

    if settings.queue_max_depth > 0 and \
            task_db.count_tasks("pending") >= settings.queue_max_depth:
        _raise_api(429, "queue is full, retry later", "QUEUE_FULL",
                   {"Retry-After": "120"})

    task_id = task_db.create_task(
        store_clean, params, seller_id, priority=int(priority or 0),
        natural_key=nkey, params_digest=digest, site=site, batch_id=batch_id,
    )
    _signal_workers()
    return task_id, seller_id, False, False


def _extra_from_req(req: CollectRequest) -> dict:
    return {
        "task_type": req.task_type or "store",
        "item_id": req.item_id,
        "product_url": req.product_url,
        "keyword": req.keyword,
        "sort": req.sort,
        "category": req.category,
        "prefix_keyword": req.prefix_keyword,
        "category_id": req.category_id,
        "items": req.items,
        "related_kind": req.related_kind,
        "engine": req.engine,
        "tags": req.tags,
        "exclude_keywords": req.exclude_keywords,
        "price_min": req.price_min,
        "price_max": req.price_max,
        "categories": req.categories,
        "ip": req.ip,
        "segment": req.segment,
        "exclude_ips": req.exclude_ips,
        "proxy_strategy": req.proxy_strategy,
        "country": req.country,
        "resume_page": req.resume_page if req.resume_page and req.resume_page > 1 else None,
    }


def _emit_created(task_id: int, seller_id: str, store_input: str,
                  mode: str, max_pages: Optional[int], site: str = "walmart") -> None:
    emit({"event": "task.created", "task_id": task_id, "status": "pending",
          "seller_id": seller_id, "store_input": store_input.strip(),
          "mode": mode, "max_pages": max_pages, "site": site})


def _emit_reused(task_id: int, seller_id: str, reused: bool, cached: bool,
                 callback_url: Optional[str], batch_id: Optional[int],
                 site: str = "walmart") -> None:
    """复用/缓存命中不经过 worker：为本次提交补发终态信号。

    - 事件流/Webhook 消费方收到 task.reused（含当前状态与商品数）；
    - 本次提交带了与任务自身不同的 callback_url → 补挂回调投递：
      任务已终态立即入队；仍在跑则延迟入队（投递器看到未终态会自动顺延）。
    """
    t = task_db.get_task(task_id) or {}
    status = str(t.get("status") or "")
    emit({"event": "task.reused", "task_id": task_id, "status": status,
          "seller_id": seller_id or t.get("seller_id") or "",
          "reused": bool(reused), "cached": bool(cached),
          "product_count": t.get("product_count"), "batch_id": batch_id,
          "site": site})
    try:
        from observability.metrics import TASK_REUSED
        TASK_REUSED.labels(kind="cached" if cached else "active",
                           in_batch="1" if batch_id else "0").inc()
    except Exception:
        pass
    url = (callback_url or "").strip()
    if not url:
        return
    own = ""
    try:
        own = (json.loads(t.get("params") or "{}").get("callback_url")
               or "").strip()
    except Exception:
        pass
    if own == url:
        return  # 任务自带回调由 worker 终态时处理，避免双发
    if status in TERMINAL_STATUSES:
        task_db.enqueue_callback(
            task_id, url,
            "task.success" if status == "success" else "task.failed")
    else:
        task_db.enqueue_callback(task_id, url, "task.success",
                                 delay_seconds=30.0)


async def _wait_task(task_id: int, wait_seconds: int):
    """长轮询等待终态；DB 访问放线程池，不阻塞事件循环。"""
    deadline = time.monotonic() + wait_seconds
    interval = 1.0
    while True:
        t = await asyncio.to_thread(task_db.get_task, task_id)
        if not t or t["status"] in TERMINAL_STATUSES:
            return t
        if time.monotonic() >= deadline:
            return t
        await asyncio.sleep(interval)
        interval = min(3.0, interval + 0.5)


# ── Health ───────────────────────────────────────────────────────────────

@app.get("/health/live")
def health_live():
    return {"ok": True, "version": app.version}


@app.get("/health/ready")
def health_ready():
    checks = {"db": task_db.ping()}
    ok = checks["db"]
    try:
        alive = task_db.alive_workers()
        checks["workers_alive"] = len(alive)
        if settings.serve_worker:
            ok = ok and bool(alive)
    except Exception:
        checks["workers_alive"] = 0
        if settings.serve_worker:
            ok = False
    if settings.proxy_enabled and settings.serve_worker:
        try:
            from utils.proxy_pool import get_proxy_pool
            available = get_proxy_pool().available_count()
        except Exception:
            available = 0
        checks["proxies_available"] = available
        ok = ok and available > 0
    code = 200 if ok else 503
    return JSONResponse({"ok": ok, "checks": checks}, status_code=code)


@app.get("/api/walmart/health")
@app.get("/api/v1/{site}/health")
def health(site: str = "walmart"):
    if site != "walmart":
        raise HTTPException(status_code=404, detail=f"unknown site: {site}")
    return {"ok": True, "version": app.version}


# ── Collect ──────────────────────────────────────────────────────────────

@app.post("/api/walmart/collect", status_code=202)
async def create_task(
    req: CollectRequest,
    response: Response,
    wait_seconds: int = Query(0, ge=0, le=3600,
                              description=">0 时阻塞等待任务完成（最多 N 秒）"),
    cache: bool = Query(True, description="是否复用近期成功结果"),
):
    return await _collect_post(req, response, wait_seconds, cache, "walmart")


@app.post("/api/v1/{site}/collect", status_code=202)
async def create_task_v1(
    site: str,
    req: CollectRequest,
    response: Response,
    wait_seconds: int = Query(0, ge=0, le=3600),
    cache: bool = Query(True),
):
    _validate_site(site)
    return await _collect_post(req, response, wait_seconds, cache, site)


async def _collect_post(req: CollectRequest, response: Response,
                        wait_seconds: int, cache: bool, site: str):
    try:
        task_id, seller_id, reused, cached = await asyncio.to_thread(
            _create_collect_task,
            req.store_url, req.mode, req.exclude_clothing, req.max_pages,
            req.download, req.page_wait, req.callback_url, req.force,
            cache, req.priority, site, _extra_from_req(req),
        )
    except HTTPException as e:
        _record_submit_reject(e, "collect")
        raise
    if not (reused or cached):
        _emit_created(task_id, seller_id, req.store_url, req.mode,
                      req.max_pages, site)
    else:
        await asyncio.to_thread(_emit_reused, task_id, seller_id, reused,
                                cached, req.callback_url, None, site)
    if wait_seconds > 0:
        t = await _wait_task(task_id, wait_seconds)
        if t and t.get("status") in TERMINAL_STATUSES:
            response.status_code = 200  # 同步拿到终态结果，不再 202
        return _serialize_task(t, True, req.view, req.fields, req.include)
    response.headers["Location"] = f"/api/walmart/tasks/{task_id}"
    return TaskCreateResp(
        task_id=task_id, seller_id=seller_id, reused=reused, cached=cached,
        status_url=f"/api/walmart/tasks/{task_id}",
    )


@app.get("/api/walmart/collect", status_code=202)
async def create_task_get(
    response: Response,
    store_url: str = Query("", max_length=500),
    task_type: str = Query("store", description="store/product/search/category/suggest/related/lookup"),
    item_id: Optional[str] = Query(None),
    product_url: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    prefix_keyword: Optional[str] = Query(None),
    category_id: Optional[str] = Query(None),
    related_kind: Optional[str] = Query(None),
    items: Optional[str] = Query(None, description="逗号分隔（lookup）"),
    mode: str = Query("all", description="all / tagged / custom"),
    exclude_clothing: bool = Query(False),
    max_pages: Optional[int] = Query(None, ge=1, le=200),
    download: bool = Query(False),
    page_wait: Optional[int] = Query(None, ge=5, le=180),
    callback_url: Optional[str] = Query(None, max_length=500),
    force: bool = Query(False),
    cache: bool = Query(True),
    priority: int = Query(0, ge=0, le=100),
    wait_seconds: int = Query(0, ge=0, le=3600),
    engine: Optional[str] = Query(None, description="auto/http/browser"),
    view: str = Query("full", description="full/compact/urls/meta"),
    fields: Optional[str] = Query(None),
    include: Optional[str] = Query(None),
    tags: Optional[str] = Query(None, description="逗号分隔（custom）"),
    exclude_keywords: Optional[str] = Query(None),
    price_min: Optional[float] = Query(None, ge=0),
    price_max: Optional[float] = Query(None, ge=0),
    categories: Optional[str] = Query(None),
    ip: Optional[str] = Query(None),
    segment: Optional[str] = Query(None),
    exclude_ips: Optional[str] = Query(None),
    proxy_strategy: Optional[str] = Query(None),
    country: Optional[str] = Query(None, description="US/DE/GB/any"),
    resume_page: int = Query(1, ge=1, le=200),
):
    extra = {
        "task_type": task_type, "item_id": item_id, "product_url": product_url,
        "keyword": keyword, "sort": sort, "category": category,
        "prefix_keyword": prefix_keyword, "category_id": category_id,
        "related_kind": related_kind, "items": _parse_csv(items),
        "engine": engine, "tags": _parse_csv(tags),
        "exclude_keywords": _parse_csv(exclude_keywords),
        "price_min": price_min, "price_max": price_max,
        "categories": _parse_csv(categories), "ip": ip, "segment": segment,
        "exclude_ips": _parse_csv(exclude_ips), "proxy_strategy": proxy_strategy,
        "country": country,
        "resume_page": resume_page if resume_page > 1 else None,
    }
    return await _collect_get(
        response, store_url, mode, exclude_clothing, max_pages, download,
        page_wait, callback_url, force, cache, priority, wait_seconds,
        "walmart", extra, view, fields, include)


@app.get("/api/v1/{site}/collect", status_code=202)
async def create_task_get_v1(
    site: str,
    response: Response,
    store_url: str = Query("", max_length=500),
    task_type: str = Query("store"),
    item_id: Optional[str] = Query(None),
    product_url: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    prefix_keyword: Optional[str] = Query(None),
    category_id: Optional[str] = Query(None),
    related_kind: Optional[str] = Query(None),
    items: Optional[str] = Query(None),
    mode: str = Query("all"),
    exclude_clothing: bool = Query(False),
    max_pages: Optional[int] = Query(None, ge=1, le=200),
    download: bool = Query(False),
    page_wait: Optional[int] = Query(None, ge=5, le=180),
    callback_url: Optional[str] = Query(None, max_length=500),
    force: bool = Query(False),
    cache: bool = Query(True),
    priority: int = Query(0, ge=0, le=100),
    wait_seconds: int = Query(0, ge=0, le=3600),
    engine: Optional[str] = Query(None),
    view: str = Query("full"),
    fields: Optional[str] = Query(None),
    include: Optional[str] = Query(None),
    tags: Optional[str] = Query(None),
    exclude_keywords: Optional[str] = Query(None),
    price_min: Optional[float] = Query(None, ge=0),
    price_max: Optional[float] = Query(None, ge=0),
    categories: Optional[str] = Query(None),
    ip: Optional[str] = Query(None),
    segment: Optional[str] = Query(None),
    exclude_ips: Optional[str] = Query(None),
    proxy_strategy: Optional[str] = Query(None),
    country: Optional[str] = Query(None, description="US/DE/GB/any"),
    resume_page: int = Query(1, ge=1, le=200),
):
    _validate_site(site)
    extra = {
        "task_type": task_type, "item_id": item_id, "product_url": product_url,
        "keyword": keyword, "sort": sort, "category": category,
        "prefix_keyword": prefix_keyword, "category_id": category_id,
        "related_kind": related_kind, "items": _parse_csv(items),
        "engine": engine, "tags": _parse_csv(tags),
        "exclude_keywords": _parse_csv(exclude_keywords),
        "price_min": price_min, "price_max": price_max,
        "categories": _parse_csv(categories), "ip": ip, "segment": segment,
        "exclude_ips": _parse_csv(exclude_ips), "proxy_strategy": proxy_strategy,
        "country": country,
        "resume_page": resume_page if resume_page > 1 else None,
    }
    return await _collect_get(
        response, store_url, mode, exclude_clothing, max_pages, download,
        page_wait, callback_url, force, cache, priority, wait_seconds,
        site, extra, view, fields, include)


async def _collect_get(response: Response, store_url: str, mode: str,
                       exclude_clothing: bool, max_pages: Optional[int],
                       download: bool, page_wait: Optional[int],
                       callback_url: Optional[str], force: bool, cache: bool,
                       priority: int, wait_seconds: int, site: str,
                       extra: Optional[dict] = None, view: str = "full",
                       fields: Optional[str] = None,
                       include: Optional[str] = None):
    try:
        task_id, seller_id, reused, cached = await asyncio.to_thread(
            _create_collect_task, store_url, mode, exclude_clothing, max_pages,
            download, page_wait, callback_url, force, cache, priority, site, extra,
        )
    except HTTPException as e:
        _record_submit_reject(e, "collect")
        raise
    if not (reused or cached):
        _emit_created(task_id, seller_id, store_url, mode, max_pages, site)
    else:
        await asyncio.to_thread(_emit_reused, task_id, seller_id, reused,
                                cached, callback_url, None, site)
    if wait_seconds > 0:
        t = await _wait_task(task_id, wait_seconds)
        if t and t.get("status") in TERMINAL_STATUSES:
            response.status_code = 200  # 命中缓存/已完成：同步结果给 200
        return _serialize_task(t, True, view, fields, include)
    response.headers["Location"] = f"/api/walmart/tasks/{task_id}"
    return {"task_id": task_id, "seller_id": seller_id, "reused": reused,
            "cached": cached, "status_url": f"/api/walmart/tasks/{task_id}"}


# ── Validate（dry-run，不建任务、不发请求）────────────────────────────────

@app.post("/api/walmart/collect/validate")
@app.post("/api/v1/walmart/collect/validate")
async def validate_collect(
    req: CollectRequest,
    cache: bool = Query(True, description="是否检查近期成功缓存"),
):
    """提交前自动校验：目标输入 + 参数 + 重复/缓存判断（支持全部 task_type）。"""
    task_type = (req.task_type or "store").lower()
    extra = _extra_from_req(req)
    if task_type == "store":
        store = validate_store_input(req.store_url)
        target_ok = store["ok"]
        errors = list(store["errors"])
        if not (req.store_url or "").strip() and req.items:
            # 误把 lookup 的 items 当 store 提交：给出精确原因，不再"店铺输入为空"
            errors = ["items 需配合 task_type=lookup 使用（store_url 为空且收到 items）"]
        warnings = list(store["warnings"])
        key_target = store["seller_id"]
        store_out = {"input": store["input"], "seller_id": store["seller_id"],
                     "normalized_url": store["normalized_url"]}
    else:
        tv = validate_task_input(task_type, extra)
        target_ok = tv["ok"]
        errors = list(tv["errors"])
        warnings = list(tv["warnings"])
        key_target = f"{task_type}:{tv['target']}"
        store_out = {"input": tv["target"], "seller_id": "",
                     "normalized_url": tv["target"], "task_type": task_type}

    param_check = await asyncio.to_thread(
        validate_collect_params, req.model_dump(),
        callback_allow_private=settings.callback_allow_private)
    errors += list(param_check["errors"])
    warnings += list(param_check["warnings"])

    duplicate = {"active_task_id": None, "cached_task_id": None}
    if target_ok and not errors:
        params = {
            "mode": req.mode,
            "exclude_clothing": req.exclude_clothing,
            "max_pages": req.max_pages,
            "download": req.download,
            "page_wait": req.page_wait,
            "callback_url": req.callback_url,
            **{k: v for k, v in extra.items() if v not in (None, "", [])},
        }
        params["task_type"] = task_type
        digest = params_digest(params)
        nkey = make_natural_key("walmart", key_target, digest)
        active = await asyncio.to_thread(task_db.find_active_task, nkey)
        if active:
            duplicate["active_task_id"] = int(active["id"])
        if cache and settings.cache_hours > 0:
            recent = await asyncio.to_thread(
                task_db.find_recent_success, nkey, req.mode,
                int(settings.cache_hours * 3600))
            if recent:
                duplicate["cached_task_id"] = int(recent["id"])

    engine = (req.engine or settings.default_engine or "auto").lower()
    per_page = 10 if engine in ("auto", "http") else 60
    if task_type in ("product", "related", "suggest"):
        pages = 1
    elif task_type == "lookup":
        pages = max(1, len(req.items or []))
    else:
        pages = int(req.max_pages or 10)
    return {
        "ok": not errors,
        "task_type": task_type,
        "store": store_out,
        "errors": errors,
        "warnings": warnings,
        "duplicate": duplicate,
        "estimate": {"engine": engine, "pages": pages,
                     "seconds": pages * per_page},
    }


# ── Batch ────────────────────────────────────────────────────────────────

def _batch_item_create(bid: int, item: dict, defaults: dict,
                       callback_url: Optional[str]):
    merged = {**defaults, **(item or {})}
    if callback_url and not merged.get("callback_url"):
        merged["callback_url"] = callback_url
    item_cb = str(merged.get("callback_url") or "")
    try:
        cr = CollectRequest(**merged)
    except Exception as e:
        msg = str(e)[:300]
        task_db.record_batch_rejection(bid, (item or {}).get("store_url") or "",
                                       msg, item_cb)
        _record_submit_reject_code("VALIDATION_ERROR", "collect/batch", msg)
        return {"store_url": (item or {}).get("store_url"), "error": msg}
    extra = _extra_from_req(cr)
    try:
        tid, seller, reused, cached = _create_collect_task(
            cr.store_url, cr.mode, cr.exclude_clothing, cr.max_pages, cr.download,
            cr.page_wait, cr.callback_url, cr.force, True, cr.priority,
            "walmart", extra, batch_id=bid)
    except HTTPException as e:
        msg = str(e.detail)
        task_db.record_batch_rejection(bid, cr.store_url, msg, item_cb)
        _record_submit_reject(e, "collect/batch")
        return {"store_url": cr.store_url, "error": msg}
    # 台账关联：新建任务 create_task 已挂行，attach 幂等补标记；复用则新增行
    task_db.attach_batch_item(bid, tid, reused=reused, cached=cached,
                              callback_url=item_cb, store_input=cr.store_url)
    if not (reused or cached):
        _emit_created(tid, seller, cr.store_url, cr.mode, cr.max_pages, "walmart")
    else:
        _emit_reused(tid, seller, reused, cached, item_cb, bid)
    return {"task_id": tid, "seller_id": seller, "reused": reused,
            "cached": cached, "store_url": cr.store_url}


async def _create_batch(req: BatchRequest):
    if not req.items:
        _raise_api(400, "items 不能为空", "INVALID_INPUT")
    if len(req.items) > settings.batch_max_items:
        _raise_api(400, f"单批最多 {settings.batch_max_items} 项",
                   "PAYLOAD_TOO_LARGE")
    ok, reason = validate_callback_url(
        req.callback_url or "", allow_private=settings.callback_allow_private)
    if not ok:
        _raise_api(400, reason, "INVALID_INPUT")
    bid = await asyncio.to_thread(task_db.create_batch, req.defaults,
                                  req.callback_url or "", len(req.items))
    results = []
    for item in req.items:
        try:
            results.append(await asyncio.to_thread(
                _batch_item_create, bid, item, req.defaults, req.callback_url))
        except HTTPException as e:
            msg = str(e.detail)
            await asyncio.to_thread(task_db.record_batch_rejection, bid,
                                    (item or {}).get("store_url") or "", msg,
                                    req.callback_url or "")
            _record_submit_reject(e, "collect/batch")
            results.append({"store_url": (item or {}).get("store_url"),
                            "error": msg})
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:200]}"
            await asyncio.to_thread(task_db.record_batch_rejection, bid,
                                    (item or {}).get("store_url") or "", msg,
                                    req.callback_url or "")
            _record_submit_reject_code("INTERNAL", "collect/batch", msg)
            results.append({"store_url": (item or {}).get("store_url"),
                            "error": msg})
    submitted = len(req.items)
    failed_items = len([r for r in results if r.get("error")])
    summary = await asyncio.to_thread(task_db.batch_summary, bid)
    accepted = int(summary.get("accepted", 0))
    deduped = int(summary.get("deduped", 0))
    rejected = max(int(summary.get("rejected", 0)), failed_items)
    emit({"event": "batch.created", "batch_id": bid,
          "submitted": submitted, "accepted": accepted,
          "rejected": rejected, "deduped": deduped})
    # 全部命中缓存的批次：创建即完成，不等 worker
    await _check_batch_finished(bid)
    return {"batch_id": bid,
            "total": accepted, "submitted": submitted,
            "accepted": accepted, "rejected": rejected,
            "deduped": deduped,
            "items": results}


@app.post("/api/walmart/collect/batch", status_code=202)
@app.post("/api/v1/walmart/collect/batch", status_code=202)
async def create_batch(req: BatchRequest):
    try:
        return await _create_batch(req)
    except HTTPException as e:
        _record_submit_reject(e, "collect/batch")
        raise


async def _check_batch_finished(bid: int) -> None:
    """批次达成完成判据（done>=accepted）时补发 batch.completed（跨进程抢占去重）。"""
    try:
        summary = await asyncio.to_thread(task_db.batch_summary, bid)
        if not summary.get("finished"):
            return
        claimed = await asyncio.to_thread(task_db.claim_batch_completion, bid)
        if claimed:
            emit({"event": "batch.completed", "batch_id": bid,
                  "summary": summary})
    except Exception:
        pass


def _batch_get(batch_id: int, limit: int = 500, offset: int = 0):
    summary = task_db.batch_summary(batch_id)
    batch = task_db.get_batch(batch_id)
    if not batch and not summary.get("submitted"):
        raise HTTPException(status_code=404, detail="batch not found")
    tasks = task_db.list_batch_tasks(batch_id, limit, offset)
    return {"batch_id": batch_id, "summary": summary,
            "items": [_serialize_task(t, False) for t in tasks],
            "rejected_items": task_db.batch_rejections(batch_id)}


@app.get("/api/walmart/batch/{batch_id}")
@app.get("/api/v1/walmart/batch/{batch_id}")
def get_batch(batch_id: int, limit: int = Query(500, ge=1, le=2000),
              offset: int = Query(0, ge=0)):
    return _batch_get(batch_id, limit, offset)


def _batch_result_rows(batch_id: int, view: str, fields: Optional[str],
                       include: Optional[str], limit: int, offset: int):
    for t in task_db.list_batch_tasks(batch_id, limit, offset):
        full = task_db.get_task(t["id"]) if t["status"] in TERMINAL_STATUSES else t
        yield _serialize_task(full or t, True, view, fields, include)


@app.get("/api/walmart/batch/{batch_id}/results")
@app.get("/api/v1/walmart/batch/{batch_id}/results")
def batch_results(batch_id: int,
                  view: str = Query("compact"),
                  fields: Optional[str] = Query(None),
                  include: Optional[str] = Query(None),
                  format: str = Query("json", description="json / ndjson"),
                  limit: int = Query(500, ge=1, le=2000),
                  offset: int = Query(0, ge=0)):
    summary = task_db.batch_summary(batch_id)
    rows = list(_batch_result_rows(batch_id, view, fields, include, limit, offset))
    if (format or "json").lower() == "ndjson":
        def gen():
            for r in rows:
                yield json.dumps(r, ensure_ascii=False) + "\n"
        return StreamingResponse(gen(), media_type="application/x-ndjson")
    return {"batch_id": batch_id, "summary": summary, "items": rows}


@app.get("/api/walmart/batch/{batch_id}/images")
@app.get("/api/v1/walmart/batch/{batch_id}/images")
def batch_images(batch_id: int, format: str = Query("txt")):
    seen, urls, products = set(), [], []
    for t in task_db.list_batch_tasks(batch_id, 2000, 0):
        if t["status"] in ("pending", "running"):
            continue
        full = task_db.get_task(t["id"]) or t
        result = _load_result(full) or {}
        products.extend(result.get("products") or [])
        for u in (result.get("image_urls") or []):
            if u and u not in seen:
                seen.add(u)
                urls.append(u)
    fmt = (format or "txt").lower()
    if fmt == "txt":
        return PlainTextResponse("\n".join(urls) + ("\n" if urls else ""),
                                 media_type="text/plain; charset=utf-8")
    if fmt == "csv":
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["title", "image_url", "product_url", "price", "page"])
        for p in products:
            if p.get("image_url"):
                w.writerow([p.get("title", ""), p.get("image_url", ""),
                            p.get("product_url", ""), p.get("price", ""),
                            p.get("page", "")])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8")
    return {"batch_id": batch_id, "count": len(urls), "image_urls": urls}


@app.get("/api/walmart/image")
@app.get("/api/v1/walmart/image")
def proxy_image(u: str = Query(..., min_length=1, max_length=3000)):
    """同源图片代理：服务端拉取 Walmart CDN 并缓存，查看端无需直连 i5.walmartimages.com。"""
    url = _check_image_url(u)
    with _image_cache_lock:
        hit = _image_cache.get(url)
        if hit:
            _image_cache.move_to_end(url)
            return Response(content=hit[2], media_type=hit[0],
                            headers={"Cache-Control": "public, max-age=86400",
                                     "X-Image-Cache": "hit"})
    try:
        data, ctype = _fetch_image(url)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"image fetch failed: {type(e).__name__}: {str(e)[:120]}")
    with _image_cache_lock:
        _image_cache[url] = (ctype, time.time(), data)
        _image_cache.move_to_end(url)
        while len(_image_cache) > _IMAGE_CACHE_ENTRIES:
            _image_cache.popitem(last=False)
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400",
                             "X-Image-Cache": "miss"})


# ── Tasks ────────────────────────────────────────────────────────────────

@app.get("/api/walmart/tasks/anomalies")
@app.get("/api/v1/walmart/tasks/anomalies")
def task_anomalies(
    level: Optional[str] = Query(None, description="ok/warn/bad；不传=只返回 warn+bad"),
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """最近任务的异常判定列表（默认只返回 warn/bad）。"""
    if level and level not in ("ok", "warn", "bad"):
        raise HTTPException(status_code=400, detail="invalid level")
    if status and status not in task_db.VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"invalid status: {status}")
    scan = min(500, max(limit * 5, 100))
    rows = task_db.list_tasks(status=status, limit=scan, offset=0)
    from core.quality import evaluate_quality

    counts = {"ok": 0, "warn": 0, "bad": 0}
    items = []
    for r in rows:
        if r.get("status") not in TERMINAL_STATUSES:
            continue
        result = _load_result(r)
        quality = (result or {}).get("quality") or evaluate_quality(result or {}, r)
        counts[quality["level"]] = counts.get(quality["level"], 0) + 1
        if level:
            if quality["level"] != level:
                continue
        elif quality["level"] == "ok":
            continue
        if len(items) < limit:
            items.append({
                "task_id": int(r["id"]),
                "seller_id": r.get("seller_id"),
                "status": r.get("status"),
                "level": quality["level"],
                "score": quality.get("score"),
                "flags": quality.get("flags") or [],
                "product_count": r.get("product_count"),
                "error_code": r.get("error_code") or "",
            })
    total = counts.get(level, 0) if level else (counts["warn"] + counts["bad"])
    return {"total": total, "returned": len(items),
            "counts": counts, "items": items}


@app.get("/api/walmart/tasks/{task_id}/images")
def task_images(task_id: int, format: str = Query("json", description="json / txt / csv")):
    t = task_db.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    if t["status"] in ("pending", "running"):
        raise HTTPException(status_code=409,
                            detail=f"task not finished (status={t['status']})")
    result = _load_result(t) or {}
    products = result.get("products") or []
    urls = result.get("image_urls") or \
        [p.get("image_url") for p in products if p.get("image_url")]
    seen, dedup = set(), []
    for u in urls:
        if u and u not in seen:
            seen.add(u)
            dedup.append(u)

    fmt = (format or "json").lower()
    if fmt == "txt":
        return PlainTextResponse("\n".join(dedup) + ("\n" if dedup else ""),
                                 media_type="text/plain; charset=utf-8")
    if fmt == "csv":
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["title", "image_url", "product_url", "price", "page"])
        for p in products:
            if p.get("image_url"):
                w.writerow([p.get("title", ""), p.get("image_url", ""),
                            p.get("product_url", ""), p.get("price", ""),
                            p.get("page", "")])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8")
    return {
        "task_id": task_id,
        "seller_id": t.get("seller_id"),
        "status": t["status"],
        "partial": bool(t.get("partial")),
        "count": len(dedup),
        "image_urls": dedup,
    }


@app.get("/api/walmart/tasks/{task_id}/products")
def task_products(task_id: int,
                  limit: int = Query(200, ge=1, le=1000),
                  offset: int = Query(0, ge=0)):
    t = task_db.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    result = _load_result(t) or {}
    products = result.get("products") or []
    return {
        "task_id": task_id,
        "status": t["status"],
        "partial": bool(t.get("partial")),
        "total": len(products),
        "limit": limit,
        "offset": offset,
        "items": products[offset:offset + limit],
    }


def _get_task_payload(task_id: int, view: str = "full",
                      fields: Optional[str] = None,
                      include: Optional[str] = None) -> dict:
    t = task_db.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    return _serialize_task(t, True, view, fields, include)


@app.get("/api/walmart/tasks/{task_id}")
async def get_task(task_id: int,
                   view: str = Query("full"),
                   fields: Optional[str] = Query(None),
                   include: Optional[str] = Query(None),
                   wait_seconds: int = Query(
                       0, ge=0, le=300,
                       description=">0 时阻塞到任务终态或超时（最长 300s）")):
    if wait_seconds > 0:
        t = await _wait_task(task_id, wait_seconds)
        if not t:
            raise HTTPException(status_code=404, detail="task not found")
    return _get_task_payload(task_id, view, fields, include)


@app.get("/api/v1/{site}/tasks/{task_id}")
async def get_task_v1(site: str, task_id: int,
                      view: str = Query("full"),
                      fields: Optional[str] = Query(None),
                      include: Optional[str] = Query(None),
                      wait_seconds: int = Query(0, ge=0, le=300)):
    _validate_site(site)
    if wait_seconds > 0:
        t = await _wait_task(task_id, wait_seconds)
        if not t:
            raise HTTPException(status_code=404, detail="task not found")
    return _get_task_payload(task_id, view, fields, include)


@app.get("/api/walmart/tasks/{task_id}/verdict")
@app.get("/api/v1/walmart/tasks/{task_id}/verdict")
def task_verdict(task_id: int):
    """任务质量/异常判定（未完成时 quality=null）。"""
    t = task_db.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    result = _load_result(t)
    from core.quality import evaluate_quality
    quality = (result or {}).get("quality")
    if quality is None:
        quality = evaluate_quality(result or {}, t)
    return {
        "task_id": task_id,
        "status": t["status"],
        "ready": t["status"] in TERMINAL_STATUSES,
        "quality": quality if t["status"] in TERMINAL_STATUSES else None,
    }


@app.get("/api/walmart/tasks")
def list_tasks(
    status: Optional[str] = Query(None,
                                  description="pending / running / success / failed / cancelled / dead"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    if status and status not in task_db.VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"invalid status: {status}")
    rows = task_db.list_tasks(status=status, limit=limit, offset=offset)
    total = task_db.count_tasks(status=status)
    counts = task_db.count_by_status()
    return {"total": total,
            "items": [_serialize_task(r, include_result=False) for r in rows],
            "counts": counts}


@app.get("/api/v1/{site}/tasks")
def list_tasks_v1(site: str,
                  status: Optional[str] = Query(None),
                  limit: int = Query(50, ge=1, le=500),
                  offset: int = Query(0, ge=0)):
    _validate_site(site)
    return list_tasks(status=status, limit=limit, offset=offset)


@app.delete("/api/walmart/tasks/{task_id}", response_model=TaskCancelResp)
def cancel_task(task_id: int):
    t = task_db.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    state = task_db.mark_cancelled(task_id)
    if not state:
        raise HTTPException(
            status_code=409,
            detail=f"cannot cancel task in status={t['status']}",
        )
    emit({"event": "task.cancelled" if state == "cancelled" else "task.cancelling",
          "task_id": task_id,
          "status": "cancelled" if state == "cancelled" else "running",
          "seller_id": t.get("seller_id")})
    return TaskCancelResp(ok=True, task_id=task_id, state=state)


@app.delete("/api/v1/{site}/tasks/{task_id}", response_model=TaskCancelResp)
def cancel_task_v1(site: str, task_id: int):
    """v1 别名：DELETE 取消任务（此前 v1 路径缺该路由）。"""
    _validate_site(site)
    return cancel_task(task_id)


# ── Events ───────────────────────────────────────────────────────────────

@app.get("/api/walmart/events")
async def sse_events(request: Request):
    """SSE 实时事件流（断线续传：Last-Event-ID）。"""
    import asyncio as _asyncio

    from utils import event_bus, event_store

    last_id = (request.headers.get("last-event-id") or "").strip()

    q = event_bus.subscribe()

    async def gen():
        try:
            yield "retry: 3000\n\n"
            yield ": ping\n\n"  # 首拍立即心跳，慢启动期间不再让客户端读超时断线
            if last_id and last_id not in ("0", "0-0"):
                for ev in event_store.list_events(limit=200, since_id=last_id):
                    yield f"id: {ev['id']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            loop = _asyncio.get_running_loop()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    # 心跳间隔 ≤5s（原 15s 会击穿 8s 读超时的客户端）
                    ev = await loop.run_in_executor(None, q.get, True, 5)
                except Exception:
                    ev = None
                if ev is None:
                    yield ": ping\n\n"
                else:
                    prefix = f"id: {ev['id']}\n" if ev.get("id") else ""
                    yield f"{prefix}data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        finally:
            event_bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )


@app.get("/api/walmart/events/recent")
def recent_events(limit: int = Query(100, ge=1, le=1000),
                  since_id: str = Query("0"),
                  prefix: str = Query("", max_length=50)):
    from utils import event_store
    return {"items": event_store.list_events(limit=limit, since_id=since_id,
                                             prefix=prefix)}


# ── Proxy pool ───────────────────────────────────────────────────────────

@app.get("/api/walmart/proxies")
def proxy_stats():
    """节点池健康（5s 缓存）：总数/可用/冷却 + 分段统计 + IP 明细。"""
    now = time.time()
    if _proxies_cache["data"] is not None and now - _proxies_cache["ts"] < 5:
        return _proxies_cache["data"]

    from config.walmart_config import (ALL_IPS_FILE, PROXY_ENABLED,
                                       PROXY_POOL_FILE, PROXY_POOL_FILES)
    from utils.proxy_pool import get_proxy_pool
    from utils.ss_proxy_manager import SSProxyManager

    get_proxy_pool()
    snap = SSProxyManager.get().snapshot()

    segments: dict = {}
    for s in snap:
        seg = s["segment"]
        g = segments.setdefault(seg, {
            "segment": seg, "total": 0, "available": 0, "cooldown": 0,
            "success": 0, "fail": 0, "max_cooldown": 0.0,
        })
        g["total"] += 1
        if s["available"]:
            g["available"] += 1
        else:
            g["cooldown"] += 1
            g["max_cooldown"] = max(g["max_cooldown"], s["cooldown_remaining"])
        g["success"] += s["success_count"]
        g["fail"] += s["fail_count"]

    src = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE

    def _count_pool_file(path):
        n, note = 0, ""
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("#"):
                    if not note:
                        note = line.lstrip("# ").strip()
                    continue
                if line.strip():
                    n += 1
        except Exception:
            return 0, note
        return n, note

    # 节点来源逐项列出（修复：loaded_total 与单文件 file_ips 口径不明）
    entries = ([("country_pack", p, c) for c, p in PROXY_POOL_FILES]
               + [("all_ips", ALL_IPS_FILE, ""),
                  ("legacy_pool", PROXY_POOL_FILE, "")])
    sources, seen_paths = [], set()
    sources_ips_total = 0
    file_ips, file_note = 0, ""
    for kind, path, code in entries:
        pstr = str(path)
        if pstr in seen_paths or not path:
            continue
        seen_paths.add(pstr)
        exists = path.exists()
        n, note = _count_pool_file(path) if exists else (0, "")
        if exists:
            sources_ips_total += n
        if path == src:
            file_ips, file_note = n, note
        sources.append({"kind": kind, "country": code or None, "path": pstr,
                        "exists": exists, "ips": n, "note": note,
                        "primary": path == src})

    from utils.proxy_geo import region_label, timezone_for
    from utils.ip_identity import get_identity, has_warm_cookies
    ip_detail: dict = {}
    for s in snap:
        ident = get_identity(s["ip"], create=False) or {}
        fp = ident.get("fingerprint") or {}
        ip_detail.setdefault(s["segment"], []).append({
            "ip": s["ip"],
            "available": s["available"],
            "cooldown_remaining": round(s["cooldown_remaining"]),
            "success": s["success_count"],
            "fail": s["fail_count"],
            "region": region_label(s["ip"]),
            "timezone": timezone_for(s["ip"]) or "",
            "leased_by": s.get("leased_by") or "",
            "identity": {
                "renderer": fp.get("renderer") or "",
                "hardware_concurrency": fp.get("hardware_concurrency"),
                "warm_cookie": has_warm_cookies(s["ip"]),
                "success": ident.get("success_count", 0),
                "fail": ident.get("fail_count", 0),
            },
        })
    for g in segments.values():
        g["ips"] = sorted(ip_detail.get(g["segment"], []),
                          key=lambda x: int(x["ip"].rsplit(".", 1)[1]))
        tzs = sorted({ip["timezone"] for ip in g["ips"] if ip["timezone"]})
        g["timezones"] = tzs

    available = sum(1 for s in snap if s["available"])
    leased = sum(1 for s in snap if s.get("leased_by"))
    cooldown = sum(1 for s in snap if not s["available"])
    data = {
        "enabled": PROXY_ENABLED,
        "pool_file": str(src),
        "file_note": file_note,
        "file_ips": file_ips,
        "sources": sources,
        "sources_ips_total": sources_ips_total,
        "loaded_total": len(snap),
        "unattributed": len(snap) - sources_ips_total,
        "available": available,
        "cooldown": cooldown,
        "leased": leased,
        "segment_count": len(segments),
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "segments": sorted(segments.values(),
                           key=lambda x: (-x["available"], x["segment"])),
    }
    _proxies_cache["ts"] = now
    _proxies_cache["data"] = data
    try:
        from observability.metrics import set_proxy_metrics
        set_proxy_metrics(available, leased, cooldown)
    except Exception:
        pass
    return data


# ── IP 评分 / 容量 / 普查 ───────────────────────────────────────────────

@app.get("/api/walmart/proxies/score")
@app.get("/api/v1/walmart/proxies/score")
def proxy_scores():
    from utils.proxy_pool import get_proxy_pool
    from utils.ss_proxy_manager import SSProxyManager
    get_proxy_pool()
    return {"items": SSProxyManager.get().scores()}


def _captcha_brake_snapshot() -> dict:
    try:
        from utils.captcha_brake import get_brake
        return get_brake().snapshot()
    except Exception:
        return {"enabled": False}


@app.get("/api/walmart/proxies/capacity")
@app.get("/api/v1/walmart/proxies/capacity")
def proxy_capacity():
    now = time.time()
    from utils.proxy_pool import get_proxy_pool
    from utils.ss_proxy_manager import SSProxyManager
    get_proxy_pool()
    snap = SSProxyManager.get().snapshot()
    total = len(snap)
    available = sum(1 for s in snap if s["available"])
    leased = sum(1 for s in snap if s.get("leased_by"))
    cooling = total - available
    segments = len({s["segment"] for s in snap})
    succ = sum(s["success_count"] for s in snap)
    fail = sum(s["fail_count"] for s in snap)
    fail_ratio = (fail / (succ + fail)) if (succ + fail) else None
    engine = settings.default_engine
    avg_pages = 5
    http_est = avg_pages * 15
    browser_est = 30 + max(1, avg_pages - 1) * (105 + 10)
    http_workers = max(0, int(settings.http_workers))
    browser_workers = max(1, settings.api_workers) if settings.serve_worker else 0
    # 实测口径：最近成功事件的 cost_seconds 中位数（无历史时退回模型估算）
    observed_task_seconds = None
    try:
        from utils import event_store
        evs = event_store.list_events(limit=300, prefix="task.success")
        costs = sorted(float(e.get("cost_seconds") or 0) for e in evs
                       if e.get("cost_seconds"))
        if costs:
            observed_task_seconds = costs[len(costs) // 2]
    except Exception:
        observed_task_seconds = None
    if observed_task_seconds:
        est_per_hour = int(http_workers * 3600 / max(1.0, observed_task_seconds)
                           + browser_workers * 3600 / max(1, browser_est))
    elif http_workers > 0:
        est_per_hour = int(http_workers * 3600 / max(1, http_est)
                           + browser_workers * 3600 / max(1, browser_est))
    elif engine == "browser":
        est_per_hour = int(browser_workers * 3600 / max(1, browser_est))
    else:
        est_per_hour = int(browser_workers * 3600 / max(1, http_est))
    # IP 侧容量：每 IP 每 sticky_ttl 秒最多 sticky_max_tasks 个任务
    ttl_hours = max(0.01, float(settings.sticky_ttl_seconds) / 3600.0)
    pool_capacity_per_hour = int(available * (settings.sticky_max_tasks / ttl_hours))
    return {
        "pool": {"total": total, "available": available, "leased": leased,
                 "cooling": cooling, "segments": segments},
        "observed": {"success": succ, "fail": fail,
                     "fail_ratio": round(fail_ratio, 3) if fail_ratio is not None else None},
        "captcha_brake": _captcha_brake_snapshot(),
        "assumptions": {"engine": engine, "workers": browser_workers,
                        "http_workers": http_workers,
                        "browser_workers": browser_workers,
                        "avg_pages": avg_pages,
                        "est_http_task_seconds": http_est,
                        "est_browser_task_seconds": browser_est,
                        "observed_median_seconds": observed_task_seconds},
        "estimated_tasks_per_hour": est_per_hour,
        "pool_capacity_per_hour": pool_capacity_per_hour,
        "effective_tasks_per_hour": min(est_per_hour, pool_capacity_per_hour),
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
    }


@app.post("/api/walmart/proxies/census")
@app.post("/api/v1/walmart/proxies/census")
def proxy_census(max_ips: Optional[int] = Query(None, ge=1, le=200),
                 per_segment: int = Query(1, ge=1, le=3)):
    from utils.proxy_census import start_census
    return start_census(max_ips, per_segment)


@app.get("/api/walmart/proxies/census")
@app.get("/api/v1/walmart/proxies/census")
def proxy_census_status():
    from utils.proxy_census import census_status
    return census_status()


# ── Metrics / Admin ──────────────────────────────────────────────────────

@app.get("/metrics")
def metrics():
    from observability.metrics import render_latest
    payload, content_type = render_latest()
    return Response(content=payload, media_type=content_type)


ADMIN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "static", "admin.html")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    try:
        with open(ADMIN_FILE, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(),
                                headers={"Cache-Control": "no-cache"})
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="static/admin.html not found")
