"""店铺输入自动校验（提交前判断任务是否异常）。

只做静态校验，不发任何沃尔玛请求：
- 支持纯数字 seller_id、完整店铺链接、无 scheme 的域名；
- 只接受美国站 host（walmart.com / www.walmart.com）；
- 归一化为标准 shopall 链接；
- 返回可展示的 errors / warnings，供 API 与任务详情使用。
"""
from __future__ import annotations

import re
from typing import Any, Dict
from urllib.parse import urlparse

from core.security import validate_callback_url

_SELLER_RE = re.compile(r"^\d{5,12}$")
_URL_SELLER_RE = re.compile(r"/seller/(\d{5,12})(?:/|$)")
_ALLOWED_HOSTS = {"walmart.com", "www.walmart.com"}
_STANDARD_PATH_RE = re.compile(r"^/seller/\d+(?:/cp/shopall)?/?$")


def validate_store_input(raw: str) -> Dict[str, Any]:
    """返回 {ok, input, seller_id, normalized_url, errors[], warnings[]}。"""
    s = (raw or "").strip()
    out: Dict[str, Any] = {
        "input": s, "ok": False, "seller_id": "", "normalized_url": "",
        "errors": [], "warnings": [],
    }
    if not s:
        out["errors"].append("店铺输入为空")
        return out

    errors, warnings = out["errors"], out["warnings"]
    seller = ""

    if s.isdigit():
        seller = s
    else:
        candidate = s if "://" in s else f"https://{s.lstrip('/')}"
        u = urlparse(candidate)
        host = (u.hostname or "").lower()
        if host not in _ALLOWED_HOSTS:
            errors.append(f"不是沃尔玛美国站链接（host={host or '未知'}）")
        m = _URL_SELLER_RE.search(u.path or "")
        if not m:
            errors.append("URL 中未找到 /seller/{数字ID}")
        else:
            seller = m.group(1)
        if u.scheme and u.scheme not in ("http", "https"):
            warnings.append(f"非 http(s) 协议：{u.scheme}")
        if u.query:
            warnings.append("URL 查询参数已忽略")
        if u.path and not _STANDARD_PATH_RE.match(u.path):
            warnings.append("URL 不是标准 shopall 路径（按 seller ID 处理）")

    if seller and not _SELLER_RE.fullmatch(seller):
        errors.append(f"seller_id 格式异常（需要 5~12 位数字）：{seller}")
        seller = ""

    if seller:
        out["seller_id"] = seller
        out["normalized_url"] = f"https://www.walmart.com/seller/{seller}/cp/shopall"
    out["ok"] = not errors
    return out


def validate_task_input(task_type: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """按 task_type 校验目标输入，返回 {ok, target, errors, warnings}。

    target 为归一化后的目标标识（用于 natural_key / store_input 展示）。
    store 类型仍走 validate_store_input，不在此处理。
    """
    from core import walmart_urls as u

    errors: list[str] = []
    warnings: list[str] = []
    target = ""
    tt = (task_type or "store").lower()

    try:
        if tt in ("product", "related"):
            raw = fields.get("item_id") or fields.get("product_url") or ""
            target = u.parse_item_id(raw)
        elif tt == "search":
            kw = (fields.get("keyword") or "").strip()
            if not kw:
                errors.append("search 需要 keyword")
            target = kw
        elif tt == "category":
            cat = (fields.get("category") or "").strip()
            if not cat:
                errors.append("category 需要 category（preset/URL/slug）")
            else:
                target = u.category_url(cat)
        elif tt == "suggest":
            prefix = (fields.get("prefix_keyword") or "").strip()
            if not prefix:
                errors.append("suggest 需要 prefix_keyword")
            target = prefix
        elif tt == "lookup":
            items = fields.get("items") or []
            if not isinstance(items, list) or not items:
                errors.append("lookup 需要非空 items 列表")
            else:
                ids = []
                for it in items:
                    try:
                        ids.append(u.parse_item_id(str(it)))
                    except ValueError as e:
                        errors.append(str(e))
                target = ",".join(sorted(set(ids)))
                if len(ids) > 100:
                    warnings.append("lookup 单次超过 100 项，建议分批")
        else:
            errors.append(f"未知 task_type：{task_type}")
    except ValueError as e:
        errors.append(str(e))

    return {"ok": not errors, "target": target,
            "errors": errors, "warnings": warnings}


def validate_collect_params(req: Dict[str, Any], *,
                            callback_allow_private: bool = False) -> Dict[str, Any]:
    """业务层参数校验（Pydantic 范围之外的部分）。"""
    errors: list[str] = []
    warnings: list[str] = []

    mode = (req.get("mode") or "all").lower()
    if mode not in ("all", "tagged", "custom"):
        errors.append(f"mode 非法：{mode}（可选 all/tagged/custom）")

    engine = (req.get("engine") or "auto").lower()
    if engine not in ("auto", "http", "browser"):
        errors.append(f"engine 非法：{engine}（可选 auto/http/browser）")

    strategy = (req.get("proxy_strategy") or "").lower()
    if strategy and strategy not in ("random", "round_robin", "on_fail", "score"):
        errors.append(f"proxy_strategy 非法：{strategy}")

    pmin, pmax = req.get("price_min"), req.get("price_max")
    if pmin is not None and pmax is not None and float(pmin) > float(pmax):
        errors.append(f"价格区间非法：price_min({pmin}) > price_max({pmax})")

    if mode == "custom" and not any(
            req.get(k) for k in ("tags", "exclude_keywords", "categories",
                                 "price_min", "price_max")):
        errors.append("custom 模式需要 tags / exclude_keywords / categories / price_min / price_max 之一")

    ok_cb, reason = validate_callback_url(
        req.get("callback_url") or "", allow_private=callback_allow_private)
    if not ok_cb:
        errors.append(reason)

    max_pages = req.get("max_pages")
    if max_pages is not None and not (1 <= int(max_pages) <= 200):
        errors.append(f"max_pages 越界：{max_pages}（1~200）")
    page_wait = req.get("page_wait")
    if page_wait is not None and not (5 <= int(page_wait) <= 180):
        errors.append(f"page_wait 越界：{page_wait}（5~180）")

    if req.get("download") and req.get("max_pages") is None:
        warnings.append("download=true 且未限制 max_pages：全店图片可能很多")

    return {"ok": not errors, "errors": errors, "warnings": warnings}
