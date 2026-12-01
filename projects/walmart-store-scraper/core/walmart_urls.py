"""沃尔玛各类目标 URL 构造与 ID 解析（纯函数，不发请求）。

任务类型（task_type）：
  store     店铺全量（既有，默认）
  product   商品详情（UPC/GTIN/badges/fulfillment 等富字段）
  search    关键词搜索结果
  category  类目 / 榜单（bestsellers/clearance/rollback/deals/new_arrivals）
  suggest   搜索下拉联想词 / 关联搜索词
  related   详情页关联推荐（FBT / similar / sponsored）
  lookup    批量轻量查价 / 查库存 / Buybox

所有目标均为 walmart.com 真实路径；代理由项目 SS 池提供，不替换目标地址。
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote, urlencode

WALMART_BASE = "https://www.walmart.com"

_ITEM_RE = re.compile(r"/ip/(?:[^/]+/)?(\d{4,15})")
_SELLER_RE = re.compile(r"/seller/(\d{5,12})")

# 榜单 preset → 路径（2026-11-13 实测：仅下列路径返回 200，其余 404 已删除）
CATEGORY_PRESETS = {
    "bestsellers": "/shop/best-sellers",
    "best_sellers": "/shop/best-sellers",
    "deals": "/shop/deals",
    "clearance": "/shop/deals/clearance",
    "rollback": "/shop/deals/rollbacks",
    "new_arrivals": "/shop/new-arrivals",
}

SEARCH_SORTS = {
    "best_match": "best_match",
    "price_low": "price_low",
    "price_high": "price_high",
    "rating_high": "rating_high",
    "newest": "newest",
}

TASK_TYPES = ("store", "product", "search", "category", "suggest", "related", "lookup")


def parse_item_id(raw: str) -> str:
    """从纯数字 ID 或 /ip/... 链接解析 item_id；失败抛 ValueError。"""
    s = (raw or "").strip()
    if not s:
        raise ValueError("商品输入为空")
    if s.isdigit():
        return s
    m = _ITEM_RE.search(s)
    if m:
        return m.group(1)
    raise ValueError(f"无法解析沃尔玛商品 ID：{raw!r}（支持纯数字或 /ip/ 链接）")


def parse_seller_id(raw: str) -> str:
    s = (raw or "").strip()
    if s.isdigit():
        return s
    m = _SELLER_RE.search(s)
    if m:
        return m.group(1)
    raise ValueError(f"无法解析沃尔玛店铺 ID：{raw!r}")


def product_url(item_id: str) -> str:
    return f"{WALMART_BASE}/ip/{parse_item_id(item_id)}"


def search_url(keyword: str, page: int = 1, sort: str = "best_match",
               price_min: Optional[float] = None,
               price_max: Optional[float] = None) -> str:
    q = (keyword or "").strip()
    if not q:
        raise ValueError("搜索关键词为空")
    params = {"q": q}
    if page and page > 1:
        params["page"] = str(page)
    s = SEARCH_SORTS.get((sort or "best_match").lower())
    if s and s != "best_match":
        params["sort"] = s
    if price_min is not None or price_max is not None:
        params["min_price"] = "" if price_min is None else str(price_min)
        params["max_price"] = "" if price_max is None else str(price_max)
    return f"{WALMART_BASE}/search?{urlencode(params)}"


def category_url(category: str) -> str:
    """category 可为完整 URL、preset 名、类目路径或 slug。"""
    c = (category or "").strip()
    if not c:
        raise ValueError("类目为空")
    if c.startswith("http://") or c.startswith("https://"):
        return c
    if c.startswith("/"):
        return WALMART_BASE + c
    preset = CATEGORY_PRESETS.get(c.lower())
    if preset:
        return WALMART_BASE + preset
    return f"{WALMART_BASE}/cp/{quote(c)}"


def suggest_url(prefix: str, category_id: Optional[str] = None) -> str:
    """搜索下拉联想词接口（typeahead）。反爬最弱、响应快。"""
    q = (prefix or "").strip()
    if not q:
        raise ValueError("联想词前缀为空")
    params = {"term": q}
    if category_id:
        params["cat"] = str(category_id)
    return f"{WALMART_BASE}/typeahead/v3/complete?{urlencode(params)}"


def with_page(url: str, page: int) -> str:
    if not page or page <= 1:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}page={page}"
