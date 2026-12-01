"""任务结果质量判定（自动异常标记）。

纯函数，不发请求、不读库；worker 落结果时计算一次写入 result.quality，
查询接口对历史/缺失的任务在线补算。
"""
from __future__ import annotations

import json as _json
from typing import Any, Dict, Optional

# 生效即视为"带过滤条件"的参数（过滤后条数少属预期，不该报 low_product_count）
_FILTER_KEYS = ("tags", "exclude_keywords", "categories", "price_min", "price_max")


def _params_of(result: Dict[str, Any], task: Dict[str, Any]) -> Dict[str, Any]:
    params = result.get("params") or task.get("params") or {}
    if isinstance(params, str):
        try:
            params = _json.loads(params)
        except Exception:
            params = {}
    return params if isinstance(params, dict) else {}


def filters_active(result: Dict[str, Any], task: Dict[str, Any]) -> bool:
    params = _params_of(result, task)
    if str(params.get("mode") or "").lower() == "custom":
        return True
    if params.get("exclude_clothing"):
        return True
    for key in _FILTER_KEYS:
        v = params.get(key)
        if v not in (None, "", [], 0, False):
            return True
    return False


def evaluate_quality(result: Optional[Dict[str, Any]],
                     task: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """返回 {level, score, flags, product_count, image_ratio, price_ratio}。

    level:
      - ok   : 正常结果
      - warn : 可用的异常（空店、缺页、图片/价格缺失、重试多、商品过少）
      - bad  : 失败/死信/0 商品
    """
    result = result or {}
    task = task or {}
    status = str(task.get("status") or
                 ("success" if result.get("ok") else "failed"))
    # 非 store 模式（product/search/category/suggest/related/lookup）以 data 为载荷，
    # 不适用「商品数/图片率/价格率」这类店铺商品质量旗标。
    is_discovery = (str(task.get("task_type") or "store") != "store"
                    or bool(result.get("data")))
    # 带过滤条件的任务：命中条数少是过滤本身的作用，不报 low_product_count
    filtered = filters_active(result, task)
    products = result.get("products") or []
    n = len(products)
    flags: list[str] = []
    score = 100

    if status in ("failed", "dead") or result.get("error_code"):
        flags.append("task_dead" if status == "dead" else "task_failed")
        score -= 60
    if result.get("empty_store"):
        flags.append("empty_store")
        score -= 5
    if n == 0 and not result.get("empty_store") and status == "success" \
            and not is_discovery:
        flags.append("zero_products")
        score -= 50
    if result.get("partial"):
        flags.append("partial")
        score -= 20
    missing = result.get("missing_pages") or []
    if missing:
        flags.append("missing_pages")
        score -= min(20, 5 * len(missing))

    attempts = int(task.get("attempts") or 1)
    if attempts >= 3:
        flags.append("high_retry")
        score -= 10

    img_ratio: Optional[float] = None
    price_ratio: Optional[float] = None
    if n:
        img = sum(1 for p in products if p.get("image_url"))
        price = sum(1 for p in products if p.get("price"))
        img_ratio = round(img / n, 3)
        price_ratio = round(price / n, 3)
        if not is_discovery:
            if img_ratio < 0.8:
                flags.append("low_image_ratio")
                score -= 15
            if price_ratio < 0.5:
                flags.append("low_price_ratio")
                score -= 10
            if n < 10 and not filtered:
                flags.append("low_product_count")
                score -= 5
            urls = [p.get("product_url") for p in products if p.get("product_url")]
            if urls and len(urls) != len(set(urls)):
                flags.append("duplicate_products")
                score -= 10

    score = max(0, min(100, score))
    if status in ("failed", "dead") or score < 50 or "zero_products" in flags:
        level = "bad"
    elif flags:
        level = "warn"
    else:
        level = "ok"

    return {
        "level": level,
        "score": score,
        "flags": flags,
        "filtered": filtered,
        "product_count": n,
        "image_ratio": img_ratio,
        "price_ratio": price_ratio,
    }
