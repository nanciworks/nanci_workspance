"""非 store 模式采集引擎：product / search / category / suggest / related / lookup。

复用 http_engine 的 SS 会话 / 代理租约 / 每 IP 节奏 / 风控处理：
  - 风控（captcha/bot wall/blocked）→ 抛 CollectError，worker 换 IP 快重试
  - 404/410 → INVALID_INPUT（不惩罚代理）
  - 解析主策略 __NEXT_DATA__（detail_extractor / product_extractor）

所有目标 URL 由 core.walmart_urls 构造，均为 walmart.com 真实路径。
真实页面 JSON 结构需小批样本校准后放量。
"""
from __future__ import annotations

import time
from typing import List, Optional

from browser.detail_extractor import (
    extract_product_detail,
    extract_related,
    extract_suggestions,
)
from browser.product_extractor import (
    extract_products_from_data,
    html_page_state,
    parse_next_data_html,
)
from config.settings import settings
from core import walmart_urls as u
from core.errors import CollectCancelled, CollectError, ErrorCode
from core.models import CollectOutcome
from core.pacing import Pacer
from engines.http_engine import _acquire, _drop, _HttpSession
from utils.logger import get_logger
from utils.proxy_pool import get_proxy_pool
from utils.ss_proxy_manager import SSProxyManager

logger = get_logger("discovery")


def _request(sess: _HttpSession, url: str, info, pool, iid: str,
             expect_json: bool = False, referer: Optional[str] = None):
    """统一 GET + 风控判定。风控失败抛 CollectError 并丢弃会话（换 IP）。"""
    try:
        resp = sess.get(url, referer=referer)
    except Exception as e:
        pool.report_fail_connection(info)
        _drop(iid)
        raise CollectError(ErrorCode.PROXY_FAILED,
                           f"{type(e).__name__}: {str(e)[:150]}") from e

    code = resp.status_code
    if code in (404, 410):
        _drop(iid)
        raise CollectError(ErrorCode.INVALID_INPUT, f"not found (HTTP {code})")
    if code == 429:
        pool.report_fail(info)
        _drop(iid)
        raise CollectError(ErrorCode.BLOCKED, "HTTP 429 rate limited")
    if code >= 400:
        pool.report_fail(info)
        _drop(iid)
        raise CollectError(ErrorCode.BLOCKED, f"HTTP {code}")

    text = resp.text or ""
    state, snippet = html_page_state(text)
    if state == "captcha":
        pool.report_fail_captcha(info)
        _drop(iid)
        raise CollectError(ErrorCode.CAPTCHA_FAILED, f"captcha: {snippet}")
    if state == "blocked":
        low = text.lower()
        if any(k in low for k in ("so close to the season", "you're so close")):
            pool.report_fail_bot_wall(info)
            _drop(iid)
            raise CollectError(ErrorCode.BOT_WALL, f"bot wall: {snippet}")
        pool.report_fail(info)
        _drop(iid)
        raise CollectError(ErrorCode.BLOCKED, f"blocked: {snippet}")

    if expect_json:
        try:
            return resp.json()
        except Exception:
            import json
            try:
                return json.loads(text)
            except Exception:
                raise CollectError(ErrorCode.EXTRACT_FAILED, "响应不是合法 JSON")
    return text


def _next_data(html: str) -> dict:
    data = parse_next_data_html(html)
    if not data:
        raise CollectError(ErrorCode.EXTRACT_FAILED, "未找到 __NEXT_DATA__")
    return data


def _interruptible_wait(seconds: float, cancel_check) -> bool:
    end = time.time() + max(0.0, seconds)
    while True:
        if cancel_check and cancel_check():
            return False
        remain = end - time.time()
        if remain <= 0:
            return True
        time.sleep(min(1.0, remain))


# ---------------------------------------------------------------- 各模式
def _run_product(params, sess, info, pool, iid) -> CollectOutcome:
    item_id = u.parse_item_id(params.get("item_id") or params.get("product_url") or "")
    html = _request(sess, u.product_url(item_id), info, pool, iid)
    detail = extract_product_detail(_next_data(html))
    if not detail:
        raise CollectError(ErrorCode.EXTRACT_FAILED, "商品详情解析为空")
    products = [{
        "title": detail.get("title"),
        "image_url": detail.get("image_url"),
        "product_url": detail.get("product_url"),
        "price": detail.get("price_display"),
        "price_value": detail.get("price"),
        "currency": "USD" if detail.get("price") else None,
    }]
    return CollectOutcome(products=products, ok=True, reason="ok",
                          data={"product": detail}, pages_done=1)


def _run_related(params, sess, info, pool, iid) -> CollectOutcome:
    item_id = u.parse_item_id(params.get("item_id") or params.get("product_url") or "")
    html = _request(sess, u.product_url(item_id), info, pool, iid)
    related = extract_related(_next_data(html))
    kind = (params.get("related_kind") or "all").lower()
    if kind != "all" and kind in related:
        related = {kind: related[kind]}
    data: dict = {"related": related, "item_id": item_id}
    # http 引擎拿不到关联模块（页面客户端渲染）：显式声明降级，不再静默空数组
    if related and not any(v for v in related.values()):
        data["degraded"] = {
            "reason": "frequently_bought_together/similar_items/sponsored/"
                      "customers_also_viewed 全部为空：该商品的关联模块未在 "
                      "HTTP 响应中直出",
            "suggestion": "改用 engine=browser 重新提交 related 任务",
            "engine": params.get("engine") or "auto",
        }
    return CollectOutcome(products=related.get("similar_items", []), ok=True,
                          reason="ok", data=data,
                          pages_done=1)


def _run_suggest(params, sess, info, pool, iid) -> CollectOutcome:
    prefix = (params.get("prefix_keyword") or "").strip()
    url = u.suggest_url(prefix, params.get("category_id"))
    payload = _request(sess, url, info, pool, iid, expect_json=True)
    terms = extract_suggestions(payload)
    return CollectOutcome(ok=True, reason="ok",
                          data={"suggestions": terms, "prefix": prefix,
                                "count": len(terms)}, pages_done=1)


def _run_list(params, sess, info, pool, iid, cancel_check, progress_cb,
              kind: str) -> CollectOutcome:
    if kind == "search":
        base = u.search_url(params.get("keyword") or "", sort=params.get("sort") or "best_match",
                            price_min=params.get("price_min"), price_max=params.get("price_max"))
    else:
        base = u.category_url(params.get("category") or "")
    max_pages = int(params.get("max_pages") or 10)
    pacer = Pacer(base=params.get("page_wait"), adaptive=settings.adaptive_pacing)
    items: List[dict] = []
    seen = set()
    total = 0
    pages_done = 0
    no_new = 0
    for page in range(1, max_pages + 1):
        if cancel_check and cancel_check():
            raise CollectCancelled(items, [])
        if page > 1 and not _interruptible_wait(pacer.next_wait(), cancel_check):
            raise CollectCancelled(items, [])
        referer = u.with_page(base, page - 1) if page > 1 else None
        html = _request(sess, u.with_page(base, page), info, pool, iid,
                        referer=referer)
        data = parse_next_data_html(html)
        if not data:
            break
        pl = extract_products_from_data(data, "", page, mode="all")
        total = max(total, pl.total_count)
        new = 0
        for p in pl:
            key = p.get("product_url") or (p.get("title"), p.get("image_url"))
            if key in seen:
                continue
            seen.add(key)
            items.append(p)
            new += 1
        pages_done = page
        no_new = 0 if new else no_new + 1
        if progress_cb:
            try:
                progress_cb(page, len(items), total or None)
            except Exception:
                pass
        if total and len(items) >= total:
            break
        if no_new >= 2 or not pl:
            break
    return CollectOutcome(products=items, ok=True, reason="ok",
                          data={"kind": kind, "total": total, "pages": pages_done},
                          pages_done=pages_done)


def _run_lookup(params, sess, info, pool, iid, cancel_check) -> CollectOutcome:
    raw_items = params.get("items") or []
    ids = []
    for it in raw_items:
        try:
            ids.append(u.parse_item_id(str(it)))
        except ValueError:
            continue
    ids = list(dict.fromkeys(ids))
    pacer = Pacer(base=params.get("page_wait") or 3, adaptive=False)
    results = []
    for idx, item_id in enumerate(ids):
        if cancel_check and cancel_check():
            raise CollectCancelled(results, [])
        if idx > 0 and not _interruptible_wait(pacer.next_wait(), cancel_check):
            raise CollectCancelled(results, [])
        try:
            html = _request(sess, u.product_url(item_id), info, pool, iid)
            detail = extract_product_detail(_next_data(html)) or {}
            results.append({
                "item_id": item_id,
                "title": detail.get("title"),
                "price": detail.get("price"),
                "price_display": detail.get("price_display"),
                "price_value": detail.get("price"),
                "currency": "USD" if detail.get("price") else None,
                "was_price": detail.get("was_price"),
                "availability": detail.get("availability"),
                "fulfillment_type": detail.get("fulfillment_type"),
                "seller_id": detail.get("seller_id"),
                "seller_name": detail.get("seller_name"),
                "image_url": detail.get("image_url"),
                "product_url": detail.get("product_url"),
            })
        except CollectError as e:
            if e.code == ErrorCode.INVALID_INPUT:
                results.append({"item_id": item_id, "error": e.code.value,
                                "reason": e.detail})
                continue
            raise  # 风控/代理类 → 整任务换 IP 重试
    # data 不再重复整份 items（与 products 同内容、体积翻倍）：
    # 明细看 products[]，data 只留计数与被拒 item_id
    errors = [{"item_id": r.get("item_id"), "error": r.get("error"),
               "reason": r.get("reason")} for r in results if r.get("error")]
    return CollectOutcome(products=results, ok=True, reason="ok",
                          data={"count": len(results), "requested": len(ids),
                                "errors": errors},
                          pages_done=len(ids))


# ---------------------------------------------------------------- 入口
def run_discovery(task_type: str, params: dict,
                  instance_cfg: Optional[dict] = None,
                  cancel_check=None, progress_cb=None) -> CollectOutcome:
    cfg = instance_cfg or {"instance_id": "http_default"}
    iid = cfg.get("instance_id", "http_default")
    started = time.time()
    pool = get_proxy_pool()
    st = _acquire(iid, params.get("ip"), params.get("segment"),
                  params.get("exclude_ips"), params.get("proxy_strategy"),
                  country=params.get("country"))
    info = st["info"]
    sess: _HttpSession = st["session"]
    tt = (task_type or "").lower()
    try:
        if tt == "product":
            outcome = _run_product(params, sess, info, pool, iid)
        elif tt == "related":
            outcome = _run_related(params, sess, info, pool, iid)
        elif tt == "suggest":
            outcome = _run_suggest(params, sess, info, pool, iid)
        elif tt in ("search", "category"):
            outcome = _run_list(params, sess, info, pool, iid, cancel_check,
                                progress_cb, tt)
        elif tt == "lookup":
            outcome = _run_lookup(params, sess, info, pool, iid, cancel_check)
        else:
            raise CollectError(ErrorCode.INVALID_INPUT, f"未知 task_type：{task_type}")
        outcome.cost_seconds = round(time.time() - started, 1)
        try:
            pool.report_success(info)
        except Exception:
            pass
        return outcome
    except CollectCancelled:
        raise
    except CollectError:
        raise
    except Exception as e:
        pool.report_fail(info)
        _drop(iid)
        raise CollectError(ErrorCode.INTERNAL,
                           f"{type(e).__name__}: {str(e)[:150]}") from e
    finally:
        st["last_end"] = time.time()
        try:
            SSProxyManager.get().mark_used(info)
        except Exception:
            pass
