"""自定义采集过滤层（mode=custom / 附加过滤），SSR 与 DOM 两策略共用。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")


def parse_price(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    m = _PRICE_RE.search(str(text))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def apply_custom_filters(products: List[Dict[str, Any]],
                         tags: Optional[List[str]] = None,
                         exclude_keywords: Optional[List[str]] = None,
                         price_min: Optional[float] = None,
                         price_max: Optional[float] = None,
                         categories: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """在提取结果上叠加自定义过滤。所有条件为 AND；列表内部为 OR。"""
    tags_l = [t.lower() for t in (tags or []) if t]
    excl_l = [k.lower() for k in (exclude_keywords or []) if k]
    cats_l = [c.lower() for c in (categories or []) if c]
    out = []
    for p in products:
        title = (p.get("title") or "").lower()
        if tags_l:
            ptags = " | ".join(p.get("tags") or []).lower()
            if not any(t in ptags for t in tags_l):
                continue
        if excl_l and any(k in title for k in excl_l):
            continue
        if price_min is not None or price_max is not None:
            price = parse_price(p.get("price"))
            if price is None:
                continue
            if price_min is not None and price < price_min:
                continue
            if price_max is not None and price > price_max:
                continue
        if cats_l:
            hay = f"{p.get('category') or ''} {title}".lower()
            if not any(c in hay for c in cats_l):
                continue
        out.append(p)
    return out
