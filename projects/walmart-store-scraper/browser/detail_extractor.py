"""沃尔玛商品详情 / 关联推荐 / 联想词解析（纯函数，离线可测）。

主策略：解析页面 __NEXT_DATA__（与店铺采集一致的抗改版思路）。
真实 JSON 结构以站点为准，这里用「已知路径 + 递归兜底」多路径提取，
单字段失败不影响整体。需真实样本校准后再放量。

高价值字段（跨平台比价 / 选品 / 广告定向）：
  - 工业编码 upc / gtin / ean / isbn / mpn
  - 热度徽章 badges + sales_velocity（"1000+ bought since yesterday" / "in N carts"）
  - 履约 fulfillment_type（1P / WFS / 3P-FBM）+ seller_badges（Pro Seller）
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from browser.product_extractor import _badge_texts, _normalize_image
from utils.logger import get_logger

logger = get_logger("detail_extractor")


def _badge_texts_full(item: dict) -> List[str]:
    """详情/榜单徽章：通用 badge 之外补 labels / flags / groups（销量、in-carts 常在此）。"""
    out = list(_badge_texts(item))
    badges = item.get("badges")
    if isinstance(badges, dict):
        for key in ("labels", "flags", "groups"):
            v = badges.get(key)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, str) and x.strip():
                        out.append(x.strip())
                    elif isinstance(x, dict):
                        t = x.get("text") or x.get("label") or x.get("value")
                        if isinstance(t, str) and t.strip():
                            out.append(t.strip())
    seen, norm = set(), []
    for t in out:
        if t and t not in seen:
            seen.add(t)
            norm.append(t)
    return norm


# 详情页关联模块类型（真实 contentLayout 里按 type 命名）
_RELATED_TYPES = {
    "ItemRelatedShelves": "similar_items",
    "similar_items": "similar_items",
    "CompleteTheLook": "frequently_bought_together",
    "frequently_bought_together": "frequently_bought_together",
    "SoftBundles": "frequently_bought_together",
    "SPONSORED_PRODUCTS": "sponsored",
    "SponsoredProductCarousel": "sponsored",
    "SponsoredTileAd": "sponsored",
    "BuyBoxAd": "sponsored",
    "SellerCarousel": "similar_items",
    "ItemCarousel": "similar_items",
    "RelatedSearch": "people_also_searched",
}

# 数字支持 K/M 后缀（真实徽章：10K+ bought since yesterday / In 100+ people's carts）
_NUM_RE = r"(\d[\d,]*(?:\.\d+)?[KkMm]?)"
_BOUGHT_RE = re.compile(_NUM_RE + r"\s*\+?\s*bought", re.I)
_CARTS_RE = re.compile(_NUM_RE + r"\s*\+?\s*(?:in\s+)?(?:people'?s?\s+)?carts", re.I)


def _to_count(s: str) -> Optional[int]:
    """'10K' -> 10000, '1.5M' -> 1500000, '5,000' -> 5000。"""
    t = s.strip().rstrip("+").replace(",", "")
    mult = 1
    if t and t[-1].upper() in ("K", "M"):
        mult = 1000 if t[-1].upper() == "K" else 1_000_000
        t = t[:-1]
    try:
        return int(float(t) * mult)
    except ValueError:
        return None
_WINDOW_RE = re.compile(r"(since yesterday|past week|past month|last \d+ days|today)", re.I)

_ID_KEYS = {
    "upc": ("upc", "upcCode", "universalProductCode"),
    "gtin": ("gtin", "gtin13", "gtin14", "globalTradeItemNumber"),
    "ean": ("ean", "ean13", "europeanArticleNumber"),
    "isbn": ("isbn", "isbn13", "isbn10"),
    "mpn": ("mpn", "manufacturerPartNumber", "manufacturerNumber", "modelNumber",
            "manufacturerProductId", "model"),
}

# Walmart 自营零售卖家 ID（sellerId 命中即 1P，与 sellerType=INTERNAL 互为印证）
_WMT_RETAIL_SELLER_IDS = {"F55CDC31AB754BB68FE0B39041159D63"}


# ---------------------------------------------------------------- 递归工具
def _walk(node: Any, depth: int = 0):
    if depth > 14:
        return
    if isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _walk(v, depth + 1)
    elif isinstance(node, list):
        for v in node:
            if isinstance(v, (dict, list)):
                yield from _walk(v, depth + 1)


def _first(node: Any, keys: tuple) -> Any:
    """在 node 自身及递归子树中找第一个命中键的非空值。"""
    if isinstance(node, dict):
        for k in keys:
            v = node.get(k)
            if v not in (None, "", [], {}):
                return v
    for sub in _walk(node):
        for k in keys:
            v = sub.get(k)
            if v not in (None, "", [], {}):
                return v
    return None


def _find_product_node(data: dict) -> Optional[dict]:
    """定位商品对象：已知路径优先，递归兜底。"""
    if not isinstance(data, dict):
        return None
    try:
        p = data["props"]["pageProps"]["initialData"]["data"]["product"]
        if isinstance(p, dict) and (p.get("usItemId") or p.get("name")):
            return p
    except (KeyError, TypeError):
        pass
    try:
        d = data["props"]["pageProps"]["initialData"]["data"]
        if isinstance(d, dict) and (d.get("usItemId") or d.get("productName")):
            return d
    except (KeyError, TypeError):
        pass
    # 递归兜底：含 usItemId/productId 且有 name/priceInfo/imageInfo 的 dict
    for sub in _walk(data):
        if (sub.get("usItemId") or sub.get("productId")) and (
                sub.get("name") or sub.get("productName")
                or sub.get("priceInfo") or sub.get("imageInfo")):
            return sub
    return None


# ---------------------------------------------------------------- 字段提取
def _collect_identifiers(product: dict, root: Any = None) -> Dict[str, Optional[str]]:
    """工业编码：先商品子树，再整棵 data 兜底（常见于 seoItemMetaData / specifications）。

    仅接受「看起来像编码」的标量/字符串，避免把布尔/长文本误当编码。
    """
    def _ok(v: Any) -> bool:
        if v is None or isinstance(v, bool) or isinstance(v, (dict, list)):
            return False
        s = str(v).strip()
        if not s or s.lower() == "none":
            return False
        return 3 <= len(s) <= 64 and not s.startswith(("http", "{", "["))

    out: Dict[str, Optional[str]] = {}
    for field, keys in _ID_KEYS.items():
        val = _first(product, keys)
        if not _ok(val) and root is not None and root is not product:
            for sub in _walk(root):
                hit = False
                for k in keys:
                    if k in sub and _ok(sub[k]):
                        val, hit = sub[k], True
                        break
                if hit:
                    break
        if isinstance(val, (list, tuple)):
            val = val[0] if val else None
        out[field] = str(val).strip() if _ok(val) else None
    return out


def _parse_sales_velocity(texts: List[str], product: dict) -> Dict[str, Any]:
    bought = carts = None
    window = None
    blob = " | ".join(texts)
    # 商品对象上也可能直接带销量字段
    sv = product.get("salesVelocity") or product.get("salesVelocityBadge") or {}
    if isinstance(sv, dict):
        blob += " | " + " ".join(str(v) for v in sv.values() if isinstance(v, (str, int)))
    m = _BOUGHT_RE.search(blob)
    if m:
        bought = _to_count(m.group(1))
    m = _CARTS_RE.search(blob)
    if m:
        carts = _to_count(m.group(1))
    m = _WINDOW_RE.search(blob)
    if m:
        window = m.group(1).lower()
    return {"bought_recent": bought, "in_carts": carts, "window": window}


def _classify_fulfillment(product: dict) -> Dict[str, Any]:
    seller_id = str(product.get("sellerId") or product.get("catalogSellerId") or "")
    seller_name = str(product.get("sellerName") or product.get("sellerDisplayName") or "")
    sold_by = str(_first(product, ("soldBy", "soldByName")) or "")
    shipped_by = str(_first(product, ("shippedBy", "shippedByName")) or "")
    ftype = str(_first(product, ("fulfillmentType", "offerType", "fulfillment")) or "").upper()
    # 真实详情页信号：sellerType=INTERNAL（自营）/EXTERNAL（市场），wfsEnabled 标 WFS。
    # fulfillmentType 不可靠：自营多为 FC，3P 也可能是 FC，只有 MARKETPLACE 出现时才可断定外部。
    stype = str(product.get("sellerType") or "").upper()
    wfs = bool(product.get("wfsEnabled"))

    if stype == "INTERNAL" or seller_id in _WMT_RETAIL_SELLER_IDS:
        kind, classification = "1P", "1P"
    elif stype == "EXTERNAL" or "MARKETPLACE" in ftype:
        kind = classification = "WFS" if wfs else "3P"
    else:
        # 无 sellerType 的老结构兜底
        is_walmart = (seller_id in ("0", "") and not seller_name) or \
            "walmart" in (seller_name or sold_by).lower()
        if is_walmart and ("WFS" not in ftype):
            kind = classification = "1P"
        elif "WFS" in ftype or "WALMART_FULFILLED" in ftype or wfs or \
                ("walmart" in shipped_by.lower() and not is_walmart):
            kind = classification = "WFS"
        else:
            kind = classification = "3P"

    badges = _badge_texts(product)
    seller_badges = [b for b in badges if "pro seller" in b.lower()
                     or "pro-seller" in b.lower()]
    sb = product.get("sellerBadges") or product.get("sellerBadge")
    if isinstance(sb, list):
        seller_badges += [str(x) for x in sb if x]
    elif isinstance(sb, dict) and sb.get("text"):
        seller_badges.append(str(sb["text"]))

    return {
        "fulfillment_type": kind,
        "classification": classification,
        "seller_type": stype or None,
        "wfs_enabled": wfs,
        "seller_id": seller_id or None,
        "seller_name": seller_name or sold_by or None,
        "sold_by": sold_by or None,
        "shipped_by": shipped_by or None,
        "seller_badges": sorted(set(seller_badges)),
        "pro_seller": bool(seller_badges),
    }


def _extract_images(product: dict) -> List[str]:
    urls: List[str] = []
    info = product.get("imageInfo") or {}
    candidates = []
    for key in ("allImages", "images", "mediaGallery"):
        v = info.get(key) or product.get(key)
        if isinstance(v, list):
            candidates.extend(v)
    if not candidates:
        thumb = info.get("thumbnailUrl") or product.get("image")
        if thumb:
            candidates.append(thumb)
    seen = set()
    for c in candidates:
        u = c.get("url") or c.get("imageUrl") or c.get("thumbnailUrl") if isinstance(c, dict) else c
        u = _normalize_image(str(u or ""))
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


def _extract_price(product: dict) -> Dict[str, Any]:
    info = product.get("priceInfo") or {}
    cur = info.get("currentPrice") or info.get("linePrice") or product.get("price")
    if isinstance(cur, dict):
        cur = cur.get("price") or cur.get("amount")
    was = info.get("wasPrice") or info.get("listPrice") or info.get("compareAtPrice")
    if isinstance(was, dict):
        was = was.get("price") or was.get("amount")

    def _num(v):
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    return {
        "price": _num(cur),
        "price_display": (info.get("linePriceDisplay") or info.get("currentPriceDisplay")
                          or (f"${_num(cur):.2f}" if _num(cur) is not None else None)),
        "was_price": _num(was),
        "currency": info.get("currency") or "USD",
    }


def _extract_variants(product: dict) -> List[dict]:
    raw = product.get("variantOptions") or product.get("variants") or product.get("skus") or []
    out = []
    if isinstance(raw, dict):
        raw = raw.get("variants") or raw.get("options") or []
    for v in raw if isinstance(raw, list) else []:
        if not isinstance(v, dict):
            continue
        out.append({
            "item_id": str(v.get("usItemId") or v.get("id") or "") or None,
            "name": v.get("name") or v.get("variantName"),
            "price": _extract_price(v).get("price"),
            "availability": v.get("availabilityStatus") or v.get("availability"),
            "attributes": v.get("attributes") or v.get("variantAttributes"),
        })
    if out:
        return out

    # 真实详情页：variantCriteria[].variantList[] 给选项，variantsMap 给价格/库存
    vm = product.get("variantsMap") if isinstance(product.get("variantsMap"), dict) else {}

    def _variant_price(vid: str):
        v = vm.get(vid) or {}
        pi = v.get("priceInfo") or {}
        cur = pi.get("currentPrice") or {}
        p = cur.get("price") if isinstance(cur, dict) else None
        return p if p is not None else _extract_price(v).get("price")

    for c in (product.get("variantCriteria") or []):
        if not isinstance(c, dict):
            continue
        for o in (c.get("variantList") or []):
            if not isinstance(o, dict):
                continue
            ids = [x for x in (o.get("products") or []) if x]
            vid = str(ids[0]) if ids else None
            out.append({
                "item_id": vid,
                "name": o.get("name"),
                "price": _variant_price(vid) if vid else None,
                "availability": o.get("availabilityStatus"),
                "attributes": {"criterion": c.get("name")},
            })
    return out


def _extract_specs(product: dict) -> Dict[str, str]:
    specs: Dict[str, str] = {}
    raw = product.get("specifications") or product.get("attributes") or []
    groups = raw if isinstance(raw, list) else [raw]
    for g in groups:
        if not isinstance(g, dict):
            continue
        attrs = g.get("attributes") or g.get("values") or []
        if isinstance(attrs, list) and attrs:
            for a in attrs:
                if isinstance(a, dict):
                    k = a.get("name") or a.get("key")
                    val = a.get("value") or a.get("values")
                    if isinstance(val, list):
                        val = ", ".join(str(x) for x in val)
                    if k and val not in (None, ""):
                        specs[str(k)] = str(val)
        elif g.get("name") and g.get("value") is not None:
            # 真实页面 idml.specifications 是扁平 [{name, value}, ...]
            specs[str(g["name"])] = str(g["value"])
    return specs


def extract_product_detail(data: dict) -> Optional[dict]:
    """从 __NEXT_DATA__ 提取商品详情富字段；找不到商品对象返回 None。"""
    product = _find_product_node(data)
    if not product:
        return None
    badges = _badge_texts_full(product)
    identifiers = _collect_identifiers(product, root=data)
    # UPC 12/13/14 位纯数字属于 GTIN 族：gtin 缺失时由 upc 推导
    _upc = identifiers.get("upc") or ""
    if not identifiers.get("gtin") and _upc.isdigit() and len(_upc) in (12, 13, 14):
        identifiers["gtin"] = _upc
    fulfillment = _classify_fulfillment(product)
    price = _extract_price(product)
    rating = _first(product, ("averageRating", "ratingValue", "rating"))
    reviews = _first(product, ("numberOfReviews", "reviewCount", "totalReviews"))
    # 真实页面：评分/评论数常在 data.reviews
    if rating is None or reviews is None:
        try:
            rev = data["props"]["pageProps"]["initialData"]["data"].get("reviews") or {}
        except (KeyError, TypeError, AttributeError):
            rev = {}
        if rating is None:
            rating = rev.get("averageOverallRating")
        if reviews is None:
            reviews = rev.get("totalReviewCount")
    # idml：描述/要点/规格常在商品节点的 idml 兄弟节点
    try:
        idml = data["props"]["pageProps"]["initialData"]["data"].get("idml") or {}
    except (KeyError, TypeError, AttributeError):
        idml = {}
    url = product.get("canonicalUrl") or product.get("productUrl") or ""
    if url.startswith("/"):
        url = "https://www.walmart.com" + url
    try:
        rating = float(rating) if rating not in (None, "") else None
    except (TypeError, ValueError):
        rating = None
    try:
        reviews = int(reviews) if reviews not in (None, "") else None
    except (TypeError, ValueError):
        reviews = None

    return {
        "item_id": str(product.get("usItemId") or product.get("id")
                       or product.get("productId") or "") or None,
        "title": (product.get("name") or product.get("productName") or "").strip(),
        "brand": product.get("brandName") or product.get("brand")
                 or _first(data, ("brand",)),
        "product_url": url or None,
        "identifiers": identifiers,
        "badges": badges,
        "sales_velocity": _parse_sales_velocity(badges, product),
        "fulfillment": fulfillment,
        "images": _extract_images(product),
        "image_url": (_extract_images(product) or [None])[0],
        **price,
        "rating": rating,
        "review_count": reviews,
        "availability": _first(product, ("availabilityStatus", "availability", "stockStatus")),
        "fulfillment_classification": fulfillment["classification"],
        "variants": _extract_variants(product),
        "description": _first(product, ("shortDescription", "longDescription", "description"))
                        or _first(idml, ("shortDescription", "longDescription", "description")),
        "highlights": _first(product, ("productHighlights", "highlights", "bullets"))
                        or _first(idml, ("productHighlights",)),
        "specs": _extract_specs(product) or _extract_specs(idml),
        "category": _first(product, ("departmentName", "categoryName")) or product.get("category"),
        "seller_id": fulfillment["seller_id"],
        "seller_name": fulfillment["seller_name"],
        "fulfillment_type": fulfillment["fulfillment_type"],
    }


# ---------------------------------------------------------------- 关联推荐
def _map_related_item(item: dict) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    title = (item.get("name") or item.get("title") or "").strip()
    img = _normalize_image((item.get("imageInfo") or {}).get("thumbnailUrl")
                           or item.get("image") or "")
    url = item.get("canonicalUrl") or item.get("productUrl") or ""
    if url.startswith("/"):
        url = "https://www.walmart.com" + url
    if not title and not img:
        return None
    return {
        "item_id": str(item.get("usItemId") or item.get("id") or "") or None,
        "title": title,
        "image_url": img or None,
        "product_url": url or None,
        "price": _extract_price(item).get("price"),
        "badges": _badge_texts(item),
        "sponsored": bool(item.get("sponsored") or item.get("isSponsored")
                          or item.get("adId")),
    }


def _items_from(node: Any) -> List[dict]:
    out = []
    if isinstance(node, dict):
        node = node.get("items") or node.get("itemsV2") or node.get("products") or []
    if isinstance(node, list):
        for it in node:
            m = _map_related_item(it)
            if m:
                out.append(m)
    return out


def extract_related(data: dict) -> Dict[str, List]:
    """提取详情页关联模块：FBT / similar / sponsored / also_viewed / also_searched。

    真实结构：contentLayout 里模块以 `type` 命名（ItemRelatedShelves /
    SPONSORED_PRODUCTS / SponsoredProductCarousel / CompleteTheLook / RelatedSearch…），
    商品在其 configs.itemStacks[*].items。同时兼容「按 dict key 命名」的旧版结构。
    """
    result = {
        "frequently_bought_together": [],
        "similar_items": [],
        "sponsored": [],
        "customers_also_viewed": [],
        "people_also_searched": [],
        "related_topics": [],
    }
    if not isinstance(data, dict):
        return result
    seen = {k: set() for k in result}

    def _add(key, items):
        for it in items:
            uid = it.get("item_id") or it.get("title")
            if uid and uid not in seen[key]:
                seen[key].add(uid)
                result[key].append(it)

    def _terms(container) -> List[str]:
        v = container if isinstance(container, list) else (
            (container or {}).get("terms") or (container or {}).get("queries")
            or (container or {}).get("suggestions") or [])
        out = []
        for t in v if isinstance(v, list) else []:
            term = (t.get("displayName") or t.get("query") or t.get("term")
                    or t.get("name")) if isinstance(t, dict) else t
            term = str(term or "").strip()
            if term:
                out.append(term)
        return out

    # A) 真实：按模块 type
    for sub in _walk(data):
        mtype = sub.get("type")
        if isinstance(mtype, str) and mtype in _RELATED_TYPES:
            key = _RELATED_TYPES[mtype]
            cfg = sub.get("configs") if isinstance(sub.get("configs"), dict) else {}
            if key == "people_also_searched":
                for t in _terms(cfg.get("relatedSearch") or cfg or sub):
                    if t not in result[key]:
                        result[key].append(t)
            else:
                items = _items_in_module(sub)
                if items:
                    _add(key, items)
            # 相关主题链接（真实存在于 ItemRelatedShelves.configs.seoItemRelmData.relm）
            relm = (cfg.get("seoItemRelmData") or {}).get("relm") if isinstance(cfg, dict) else None
            if isinstance(relm, list):
                for r in relm:
                    name = str((r or {}).get("name") or "").strip() if isinstance(r, dict) else ""
                    if name and name not in result["related_topics"]:
                        result["related_topics"].append(name)

    # B) 兼容：按 dict key 名
    for sub in _walk(data):
        for k, v in sub.items():
            if not isinstance(k, str):
                continue
            kl = k.lower()
            if "frequentlyboughttogether" in kl or kl == "fbt":
                _add("frequently_bought_together", _items_from(v))
            elif "similaritems" in kl or "similarproducts" in kl:
                _add("similar_items", _items_from(v))
            elif "sponsored" in kl or "carousel" in kl:
                got = _items_from(v)
                _add("sponsored", [x for x in got if x.get("sponsored")] or got)
            elif "customersalsoviewed" in kl or "alsoviewed" in kl:
                _add("customers_also_viewed", _items_from(v))
            elif "peoplealsosearched" in kl or "relatedsearches" in kl:
                for t in _terms(v):
                    if t not in result["people_also_searched"]:
                        result["people_also_searched"].append(t)
    return result


def _items_in_module(module: dict) -> List[dict]:
    """模块内收集商品：优先 itemStacks[*].items，再退到 items / products / configs.items。"""
    out: List[dict] = []
    cfg = module.get("configs") if isinstance(module.get("configs"), dict) else module
    stacks = cfg.get("itemStacks")
    if isinstance(stacks, list):
        for st in stacks:
            if isinstance(st, dict):
                out.extend(_items_from(st))
    if not out:
        for key in ("items", "itemsV2", "products"):
            if cfg.get(key):
                out.extend(_items_from(cfg))
                if out:
                    break
    if not out and isinstance(module.get("items"), list):
        out.extend(_items_from(module))
    return out


# ---------------------------------------------------------------- 联想词
def extract_suggestions(payload: Any) -> List[str]:
    """解析 typeahead JSON 或搜索页联想模块，返回去重保序的联想词。"""
    terms: List[str] = []
    seen = set()

    def _push(t):
        t = str(t).strip()
        if t and t not in seen:
            seen.add(t)
            terms.append(t)

    if isinstance(payload, str):
        _push(payload)
        return terms
    if isinstance(payload, list):
        for x in payload:
            if isinstance(x, dict):
                _push(x.get("displayName") or x.get("query") or x.get("term") or x.get("name") or "")
            else:
                _push(x)
        return terms
    if isinstance(payload, dict):
        for key in ("queries", "suggestions", "results", "terms", "completions"):
            v = payload.get(key)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict):
                        _push(x.get("displayName") or x.get("query") or x.get("term") or x.get("name") or "")
                    else:
                        _push(x)
        if not terms:
            for sub in _walk(payload):
                for k, v in sub.items():
                    if "alsosearched" in k.lower() or "relatedsearch" in k.lower():
                        if isinstance(v, list):
                            for x in v:
                                _push(x.get("query") or x.get("term") if isinstance(x, dict) else x)
    return terms
