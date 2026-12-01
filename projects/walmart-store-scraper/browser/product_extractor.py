"""
沃尔玛店铺页商品提取模块

用途：
    从沃尔玛店铺页（https://www.walmart.com/seller/{seller_id}/cp/shopall）提取
    商品主图与标题，支持两种模式：
    - mode="all"   : 全量商品（不限标签、不限品类）→ 商品图片链接收集用
    - mode="tagged": 仅带促销标签（Clearance / Best seller / Reduced Price /
      Rollback / Popular pick / In N+ people's carts）的商品

设计要点：
    - 通过 Playwright 的 page.evaluate() 一次性在浏览器侧执行 JS，
      完成卡片定位、标签识别、目标标签匹配、主图与标题提取，
      返回 JSON 数组，避免多次 round-trip 的 query_selector 调用。
    - JS 内部对单个卡片做 try-catch，单卡失败不影响其他卡片。
    - Python 侧只补充元数据（seller_id / page / extracted_at）并做错误兜底。
    - 目标标签与购物车正则源码均传入 JS，匹配逻辑集中在 JS 内。

公开接口：
    extract_products(page, seller_id, page_num, mode, exclude_clothing) -> List[dict]
    extract_tagged_products(page, seller_id, page_num) -> List[dict]  # 兼容包装
"""
import hashlib
import json
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from config.walmart_config import (
    CART_TAG_PATTERN,
    PRODUCT_IMAGES_DIR,
    PRODUCT_IMAGE_DOWNLOAD_MAX_RETRIES,
    PRODUCT_IMAGE_DOWNLOAD_RETRY_BACKOFF,
    PRODUCT_IMAGE_DOWNLOAD_TIMEOUT,
    TARGET_TAGS,
)
from utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================================
# 服装类商品过滤
# ----------------------------------------------------------------------------
# 用户要求：跳过服装类产品（不采集、不入库、不推送 1688）。
# 判定规则：将商品标题按非字母数字字符拆分为单词，逐词小写后与关键词集合
# 做“相等”比较（不区分大小写）。命中任意一个关键词即视为服装类，跳过。
# ============================================================================
CLOTHING_KEYWORDS = frozenset({
    "hoodie", "hoodies", "shirt", "shirts", "tees", "tshirt",
    "shorts", "pants", "sweatshirt", "sweatshirts",
    "tops", "blouses", "skirt", "skirts", "leggings", "tunic", "tunics",
    "dress", "dresses", "joggers", "sweatpant",
    "sweater", "sweaters", "jacket", "jackets", "coats",
    "outerwear", "vest", "vests", "trousers",
    "bikini", "bandeau",
    "nightie", "nightdress",
    # 用户要求新增过滤词（2026-08-11）
    "jumpsuit", "jumpsuits", "romper", "rompers",
    "swimsuit", "swimsuits", "brief", "briefs",
    "shoe", "shoes",
    # 下装复数类：牛仔/卡其/七分裤
    "jeans", "khakis", "capris",
    # 上衣类复数：T恤衬衫开衫
    "polos", "blazers", "cardigan", "cardigans",
    "pullover", "pullovers",
})

# 预编译拆词正则：按任意非字母数字字符拆分
_WORD_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")


def is_clothing_product(title: str) -> bool:
    """
    判断商品标题是否属于服装类。

    规则：标题按非字母数字字符拆分成单词，每个单词小写后与
    CLOTHING_KEYWORDS 做“相等”比较；命中任意一个即返回 True。
    """
    if not title:
        return False
    for w in _WORD_SPLIT_RE.split(title):
        if not w:
            continue
        if w.lower() in CLOTHING_KEYWORDS:
            return True
    return False


# ============================================================================
# 提取策略链：SSR __NEXT_DATA__（主） → DOM JS（兜底）
# ----------------------------------------------------------------------------
# 实测（2026-11-12，真实 seller 101078127）：
#   __NEXT_DATA__.props.pageProps.initialData.contentLayout.modules[*]
#     .configs.itemStacks.itemStacks[*].items  ← 每页 40 条完整商品
#   字段：name / canonicalUrl / imageInfo.thumbnailUrl / price / priceInfo /
#         badges / catalogSellerId / usItemId … count 为店铺商品总数
# SSR JSON 不依赖易变的 CSS class，是本项目抗改版的主策略；DOM 仅作兜底。
# ============================================================================
class ProductList(list):
    """带元数据的商品列表（仍是 list，兼容旧调用）。

    raw_count  : 策略原始命中的商品条数（过滤前）
    total_count: 店铺商品总数（SSR count，用于提前结束翻页）
    strategy   : next_data / dom
    """

    def __init__(self, items=None, strategy: str = "dom",
                 total_count: int = 0, raw_count: int = 0):
        super().__init__(items or [])
        self.strategy = strategy
        self.total_count = int(total_count or 0)
        self.raw_count = int(raw_count if raw_count is not None else len(self))


def _price_text(item: dict) -> str:
    info = item.get("priceInfo") or {}
    for key in ("linePriceDisplay", "linePrice"):
        v = (info.get(key) or "").strip()
        if v:
            return v
    price = item.get("price")
    if isinstance(price, (int, float)) and price > 0:
        return f"${price:.2f}"
    v = (info.get("priceRangeString") or "").strip()
    return v or ""


_MONEY_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")


def _parse_money(text: str) -> Optional[float]:
    """从展示串提取第一个美元金额（'Now $29.24' / '$38.99' / '29.24' → float）。"""
    if not text:
        return None
    s = str(text).strip()
    m = _MONEY_RE.search(s)
    if not m:
        try:  # 纯数字串（无 $ 符号）
            v = float(s.replace(",", ""))
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None
    try:
        v = float(m.group(1).replace(",", ""))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _price_value(item: dict) -> tuple:
    """返回 (price_value: float|None, currency: str|None)。

    优先 SSR 结构化现价（priceInfo.currentPrice.price），其次数值 price 字段，
    最后从展示串正则提取。展示串 price 字段保持原样，不受影响。
    """
    info = item.get("priceInfo") or {}
    cur = info.get("currentPrice")
    if isinstance(cur, dict):
        raw = cur.get("price")
        currency = (cur.get("currencyCode") or "").strip()
    else:  # SSR 里也见过直接给数字/字符串的形态
        raw = cur
        currency = ""
    value: Optional[float] = None
    if raw not in (None, ""):
        try:
            value = float(str(raw).replace("$", "").replace(",", ""))
        except (TypeError, ValueError):
            value = _parse_money(str(raw))
    if value is None:
        p = item.get("price")
        if isinstance(p, (int, float)) and p > 0:
            value = float(p)
    if value is None:
        value = _parse_money(_price_text(item))
        if value is not None:
            # 展示串兜底时 linePriceDisplay 可能含促销前缀/区间，取现价优先
            for key in ("currentPrice", "priceRangeString", "linePriceDisplay"):
                v2 = _parse_money(str((info.get(key) or "")))
                if v2 is not None and (value is None or v2 <= value):
                    value = v2
    currency = currency or ("USD" if value else None)
    return value, currency


# 送达/物流类徽章（不是促销标签）：arrives/shipping/days/星期+日期
_DELIVERY_TAG_RE = re.compile(
    r"(shipping|arrives?|deliver|pickup|free returns?"
    r"|\bin \d+\+? ?(business )?days?\b"
    r"|^(mon|tue|wed|thu|fri|sat|sun)[a-z]*, [a-z]{3} \d+)",
    re.IGNORECASE)
# 促销/营销类徽章
_PROMO_TAG_RE = re.compile(
    r"(rollback|clearance|reduced|deal|\bsave\b|save with|special buy"
    r"|everyday low|black friday|cyber|flash sale|best ?seller|popular pick"
    r"|people's carts|closeout|liquidation|new arrival|low price"
    r"|2 ?for|buy \d get|gift|clear the shelf)",
    re.IGNORECASE)


def classify_badges(tags: List[str]) -> Tuple[List[str], List[str]]:
    """把混合 tags 拆成 (promo_tags, delivery_badges)。

    判据：先剔除送达/物流文案（含 'Mon, Nov 16' 这类送达日期），
    其余命中促销文案的进 promo_tags；两边都保留原始大小写。
    """
    promo: List[str] = []
    delivery: List[str] = []
    for t in tags or []:
        t = (t or "").strip()
        if not t:
            continue
        if _DELIVERY_TAG_RE.search(t):
            if t not in delivery:
                delivery.append(t)
        elif _PROMO_TAG_RE.search(t):
            if t not in promo:
                promo.append(t)
    return promo, delivery


def _normalize_image(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    url = url.replace("odnHeight=180", "odnHeight=576").replace(
        "odnWidth=180", "odnWidth=576")
    if "odnHeight=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}odnHeight=576&odnWidth=576&odnBg=FFFFFF"
    return url


def _badge_texts(item: dict) -> List[str]:
    out: List[str] = []
    badges = item.get("badges") or {}
    for t in badges.get("tags") or []:
        if isinstance(t, str) and t.strip():
            out.append(t.strip())
    for group in badges.get("groupsV2") or []:
        for member in group.get("members") or []:
            for content in member.get("content") or []:
                if content.get("type") == "TEXT" and content.get("value"):
                    val = str(content["value"]).strip()
                    if val:
                        out.append(val)
    badge = item.get("badge") or {}
    if isinstance(badge, dict) and badge.get("text"):
        out.append(str(badge["text"]).strip())
    if item.get("flag"):
        out.append(str(item["flag"]).strip())
    # 去重保序
    seen, norm = set(), []
    for t in out:
        if t and t not in seen:
            seen.add(t)
            norm.append(t)
    return norm


def _matches_target_tags(tags: List[str]) -> bool:
    joined = " | ".join(tags)
    low = joined.lower()
    for target in TARGET_TAGS:
        if target.lower() in low:
            return True
    return bool(CART_TAG_PATTERN.search(joined))


def _find_item_stacks(node: Any, out: List[dict], depth: int = 0) -> None:
    """递归找出所有 itemStack（含 items/itemsV2 + count）。"""
    if depth > 12:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "itemStacks":
                if isinstance(value, list):
                    for st in value:
                        if isinstance(st, dict):
                            out.append(st)
                elif isinstance(value, dict):
                    _find_item_stacks(value, out, depth + 1)
                continue
            if isinstance(value, (dict, list)):
                _find_item_stacks(value, out, depth + 1)
    elif isinstance(node, list):
        for value in node:
            if isinstance(value, (dict, list)):
                _find_item_stacks(value, out, depth + 1)


def _parse_next_data(page: Any) -> Optional[dict]:
    try:
        raw = page.evaluate(
            "() => { const el = document.getElementById('__NEXT_DATA__');"
            " return el ? el.textContent : null; }")
    except Exception as e:
        logger.debug(f"[Extractor] __NEXT_DATA__ 读取失败: {type(e).__name__}: {e}")
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        logger.debug(f"[Extractor] __NEXT_DATA__ 解析失败: {type(e).__name__}: {e}")
        return None


def _map_next_data_items(raw_items: List[dict], seller_id: str, page_num: int,
                         mode: str, exclude_clothing: bool) -> ProductList:
    extracted_at = datetime.now().isoformat(timespec="seconds")
    products: List[dict] = []
    seen: set = set()
    skipped_clothing = 0
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            title = (item.get("name") or "").strip()
            image_url = _normalize_image(
                (item.get("imageInfo") or {}).get("thumbnailUrl")
                or item.get("image") or "")
            product_url = (item.get("canonicalUrl") or "").strip()
            if product_url.startswith("/"):
                product_url = "https://www.walmart.com" + product_url
            if not title or not image_url:
                continue
            item_seller = str(item.get("catalogSellerId")
                              or item.get("sellerId") or "")
            if seller_id and item_seller and item_seller != str(seller_id):
                continue
            if exclude_clothing and is_clothing_product(title):
                skipped_clothing += 1
                continue
            tags = _badge_texts(item)
            if mode == "tagged" and not _matches_target_tags(tags):
                continue
            key = (title, image_url)
            if key in seen:
                continue
            seen.add(key)
            category = item.get("departmentName") or ""
            if not category and isinstance(item.get("category"), dict):
                category = item["category"].get("name") or ""
            price_value, price_currency = _price_value(item)
            promo_tags, delivery_badges = classify_badges(tags)
            products.append({
                "seller_id": seller_id,
                "title": title,
                "image_url": image_url,
                "product_url": product_url,
                "price": _price_text(item) or None,
                "price_value": price_value,
                "currency": price_currency,
                "tags": tags,
                "promo_tags": promo_tags,
                "delivery_badges": delivery_badges,
                "category": category,
                "sponsored": bool(item.get("isSponsoredFlag"))
                             or isinstance(item.get("sponsoredProduct"), dict),
                "page": page_num,
                "extracted_at": extracted_at,
            })
        except Exception as e:
            logger.debug(f"[Extractor][next_data] 单条整理失败: {type(e).__name__}: {e}")
            continue
    if skipped_clothing:
        logger.info(f"[Extractor] next_data 跳过服装类 {skipped_clothing} 件")
    return ProductList(products, strategy="next_data", raw_count=len(raw_items))


def extract_products_from_next_data(page: Any, seller_id: str, page_num: int,
                                    mode: str = "all",
                                    exclude_clothing: bool = False) -> ProductList:
    """从 SSR __NEXT_DATA__ 提取商品（主策略）。返回带 total_count 的 ProductList。"""
    data = _parse_next_data(page)
    if not data:
        return ProductList([], strategy="next_data", raw_count=0)
    return extract_products_from_data(data, seller_id, page_num, mode,
                                      exclude_clothing)


def parse_next_data_html(html: str) -> Optional[dict]:
    """从 HTML 文本解析 __NEXT_DATA__（HTTP 引擎用，无需浏览器）。"""
    if not html:
        return None
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def html_page_state(html: str) -> tuple:
    """纯文本风控判定（HTTP 引擎用）：返回 (ok|captcha|blocked, snippet)。

    注意：不能对整页 HTML 做 "captcha" 子串匹配——正常页面的 JS bundle 里
    也包含该词（会误判）。只认标题文案 + 强 DOM 标记。
    """
    low = (html or "").lower()
    if not low:
        return "blocked", ""
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip().lower()
    strong_captcha_titles = ("robot or human", "pardon our interruption",
                             "verify you are human", "are you a human")
    if any(k in title for k in strong_captcha_titles):
        return "captcha", title[:120]
    markers = ('id="px-captcha"', "class=\"px-captcha\"", "px-captcha",
               "activate and hold the button", "press &amp; hold",
               "press & hold", "hcaptcha", "captcha-container",
               "challenge-form", "robot-check")
    for marker in markers:
        if marker in low:
            return "captcha", marker
    head = low[:5000]
    if "access denied" in title or "access denied" in head or "forbidden" in title:
        return "blocked", (title or "access denied")[:120]
    if "there are no results in this store" in low:
        return "ok", "empty_store"
    return "ok", ""


def extract_products_from_data(data: dict, seller_id: str, page_num: int,
                               mode: str = "all",
                               exclude_clothing: bool = False) -> ProductList:
    """从已解析的 __NEXT_DATA__ dict 提取商品（浏览器/HTTP 共用）。"""
    stacks: List[dict] = []
    _find_item_stacks(data, stacks)
    raw_items: List[dict] = []
    total = 0
    for st in stacks:
        try:
            items = st.get("items") or st.get("itemsV2") or []
            if isinstance(items, list):
                raw_items.extend([x for x in items if isinstance(x, dict)])
            for key in ("count", "aggregatedCount"):
                try:
                    total = max(total, int(st.get(key) or 0))
                except (TypeError, ValueError):
                    pass
            disp = str(st.get("totalItemCountDisplay") or "")
            digits = re.sub(r"\D", "", disp)
            if digits:
                total = max(total, int(digits))
        except Exception:
            continue
    dedup, seen = [], set()
    for item in raw_items:
        key = item.get("usItemId") or item.get("id")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        dedup.append(item)
    products = _map_next_data_items(dedup, seller_id, page_num, mode,
                                    exclude_clothing)
    products.strategy = "next_data"
    products.total_count = total
    products.raw_count = len(dedup)
    logger.info(
        f"[Extractor] seller={seller_id} page={page_num} strategy=next_data "
        f"raw={len(dedup)} 商品={len(products)} total={total} mode={mode}")
    return products


# ============================================================================
# 浏览器侧提取 JS
# ----------------------------------------------------------------------------
# 作为一个箭头函数表达式字符串传给 page.evaluate。
# 接收单个参数 params = { targetTags: [str], cartPattern: str }。
# 返回数组：[{ title, image_url, tags: [str, ...] }, ...]
# 仅包含“至少命中一个目标标签 / 购物车标签”且“有主图 + 有标题”的商品。
# ============================================================================
_EXTRACT_JS = r"""
(params) => {
    const targetTags = params.targetTags || [];
    const cartPatternSrc = params.cartPattern || "";
    // requireTags=true：仅保留命中目标标签的商品（tagged 模式）
    // requireTags=false：全量商品（all 模式），标签作为附加信息原样返回
    const requireTags = params.requireTags !== undefined ? !!params.requireTags : true;
    const results = [];

    const targetSet = targetTags.map(t => String(t).toLowerCase());
    let cartRe = null;
    try { cartRe = new RegExp(cartPatternSrc, "i"); } catch (e) { cartRe = null; }
    const placeholderRe = /placeholder|1x1|transparent/i;
    const priceRe = /(?:(?:US\s*)?\$|€|£|¥|Rs\.|₹)\s*\d{1,3}(?:[,\s]\d{3})*(?:\.\d{1,4})?|\d{1,3}(?:[,\s]\d{3})*(?:\.\d{1,4})?\s*(?:USD|US|EUR|GBP|JPY|CNY|RMB|元|美元|欧元|英镑|日元)/i;
    // 含小数点的完整价格正则（强制要求 .XX，避免把 $846 误判为完整价格）
    const priceWithDecimalRe = /\$\s*\d{1,3}(?:[,\s]\d{3})*\.\d{1,4}/;
    function _extractPrice(card) {
        // 1. 优先从屏幕阅读器专用文本提取
        //    Walmart 把 $ / 整数 / 小数 拆成多个 span，可见 innerText 会丢失小数点（"$846"），
        //    但通常有一个非 aria-hidden 的 span 包含完整价格文本 "current price Now $8.46, Was $23.28"。
        //    遍历价格容器后代，跳过 aria-hidden=true 的纯视觉展示元素，找带小数点的 $X.XX。
        const priceContainer = card.querySelector(
            '[data-test-id="gpt-price-flex-container"], [data-automation-id="product-price"]'
        );
        if (priceContainer) {
            const descendants = priceContainer.querySelectorAll('*');
            for (const el of descendants) {
                if (el.getAttribute('aria-hidden') === 'true') continue;
                const txt = (el.textContent || "").replace(/\s+/g, " ").trim();
                if (!txt) continue;
                const m = txt.match(priceWithDecimalRe);
                if (m) return m[0].replace(/\s+/g, "");
            }
        }

        // 2. 从结构化 span 重建价格（$ + 整数 + 小数）
        //    gpt-main-price-display 把价格拆成 ["Now", "$", "8", "46"]，可见文本无小数点，
        //    需手动把 $ 后第一个纯数字作整数、最后一个纯数字作小数，中间加 "."。
        const mainDisplay = card.querySelector('[data-test-id="gpt-main-price-display"]');
        if (mainDisplay) {
            const spans = mainDisplay.querySelectorAll('span');
            const parts = [];
            for (const sp of spans) {
                const t = (sp.textContent || "").trim();
                if (t) parts.push(t);
            }
            let dollarIdx = -1;
            for (let i = 0; i < parts.length; i++) {
                if (parts[i].indexOf("$") !== -1) { dollarIdx = i; break; }
            }
            if (dollarIdx !== -1) {
                const nums = [];
                for (let i = dollarIdx; i < parts.length; i++) {
                    const cleaned = parts[i].replace(/[$\s]/g, "");
                    if (/^\d+$/.test(cleaned)) nums.push(cleaned);
                }
                if (nums.length >= 2) {
                    const decPart = nums.pop();
                    const intPart = nums.join("");
                    return `$${intPart}.${decPart}`;
                } else if (nums.length === 1) {
                    return `$${nums[0]}`;
                }
            }
        }

        // 3. 兜底：原有候选元素扫描（处理其他价格布局，优先匹配带小数的价格）
        const candidates = card.querySelectorAll(
            '[data-automation-id="product-price"], [data-testid="price"], [class*="price"]'
        );
        for (const el of candidates) {
            if (!el) continue;
            const txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
            if (!txt || txt.length > 80) continue;
            // 优先匹配带小数点的价格，避免漏 "."
            let m = txt.match(priceWithDecimalRe);
            if (m) return m[0].replace(/\s+/g, "");
            m = txt.match(priceRe);
            if (m) return m[0].trim();
        }
        // 整张卡片兜底：同样优先匹配带小数的价格
        const whole = (card.innerText || card.textContent || "").replace(/\s+/g, " ").trim();
        if (whole && whole.length < 4000) {
            let m2 = whole.match(priceWithDecimalRe);
            if (m2) return m2[0].replace(/\s+/g, "");
            m2 = whole.match(priceRe);
            if (m2) return m2[0].trim();
        }
        return "";
    }

    const rawCards = document.querySelectorAll(
        '[data-item-id], ' +
        'section[data-testid="list-view"] > div, ' +
        'div[class*="searchResult"], ' +
        'div[class*="productCard"], ' +
        'article'
    );

    const cardList = Array.from(rawCards);
    const topCards = cardList.filter(c =>
        !cardList.some(other => other !== c && other.contains(c))
    );

    for (const card of topCards) {
        try {
            // 标签检测：多选择器组合，兼容沃尔玛 HTML/CSS 改版
            // 1. 精确选择器（原）
            // 2. 宽松 class 匹配（Tag/badge/label 前缀变体）
            // 3. data 属性匹配（automation-id/testid 含 tag/badge）
            const tagSpans = card.querySelectorAll(
                'span[class*="Tag_tag__"], ' +
                'span[class*="Tag_"], ' +
                'span[class*="tag-"], ' +
                'div[class*="Tag_tag__"], ' +
                'div[class*="Badge"], ' +
                'span[class*="Badge"], ' +
                'span[class*="badge-"], ' +
                '[data-automation-id*="tag" i], ' +
                '[data-automation-id*="badge" i], ' +
                '[data-testid*="tag" i], ' +
                '[data-testid*="badge" i]'
            );
            const matchedTags = [];
            const allTags = [];   // all 模式：卡片上所有类标签文案（附加信息，不过滤）
            for (const span of tagSpans) {
                const txt = (span.textContent || "").trim();
                if (!txt || txt.length > 60) continue;  // 标签文案通常 <= 60 字符
                if (allTags.indexOf(txt) === -1) allTags.push(txt);
                const lower = txt.toLowerCase();
                const hit = targetSet.indexOf(lower) !== -1 ||
                            (cartRe !== null && cartRe.test(txt));
                if (hit && matchedTags.indexOf(txt) === -1) {
                    matchedTags.push(txt);
                }
            }
            // 兜底：如果精确选择器没命中，扫描卡片内所有小文本元素
            // （沃尔玛可能用全新的标签容器，只要文案匹配就视为标签）
            if (matchedTags.length === 0) {
                const smallTextEls = card.querySelectorAll(
                    'span, div, p, li'
                );
                for (const el of smallTextEls) {
                    // 只看直接文本（排除子元素文本过长的容器）
                    const directTxt = (el.childNodes.length === 1 &&
                                       el.childNodes[0].nodeType === 3)
                        ? el.textContent.trim()
                        : "";
                    const txt = directTxt || (el.textContent || "").trim();
                    if (!txt || txt.length > 60) continue;
                    const lower = txt.toLowerCase();
                    const hit = targetSet.indexOf(lower) !== -1 ||
                                (cartRe !== null && cartRe.test(txt));
                    if (hit && matchedTags.indexOf(txt) === -1) {
                        matchedTags.push(txt);
                    }
                }
            }
            if (requireTags && matchedTags.length === 0) continue;

            let imageUrl = "";
            const imgs = card.querySelectorAll("img");
            for (const img of imgs) {
                let candidate = img.getAttribute("src") || "";
                if (!candidate) {
                    const srcset = img.getAttribute("srcset") || "";
                    if (srcset) candidate = srcset.split(",")[0].trim().split(/\s+/)[0];
                }
                if (!candidate) candidate = img.getAttribute("data-src") || "";
                if (!candidate) candidate = img.getAttribute("data-image-src") || "";
                if (candidate && !placeholderRe.test(candidate)) {
                    imageUrl = candidate;
                    break;
                }
            }
            if (!imageUrl) continue;

            let title = "";
            for (const img of imgs) {
                const alt = (img.getAttribute("alt") || "").trim();
                if (alt) { title = alt; break; }
            }
            if (!title) {
                const titleEl = card.querySelector(
                    '[data-automation-id="product-title"], ' +
                    'h3, ' +
                    'span[class*="title"], ' +
                    'a[class*="product-title"]'
                );
                if (titleEl) title = (titleEl.textContent || "").trim();
            }
            if (!title) continue;

            let productUrl = "";
            const itemIdEl = card.closest('[data-item-id]');
            const itemId = itemIdEl ? (itemIdEl.getAttribute('data-item-id') || '').trim() : '';

            const ipLinks = card.querySelectorAll('a[href*="/ip/"]');
            for (const a of ipLinks) {
                const href = (a.getAttribute("href") || "").trim();
                if (href) { productUrl = href; break; }
            }
            if (!productUrl) {
                const titleLink = card.querySelector(
                    'a[data-automation-id="product-title"], ' +
                    'a[class*="product-title"], ' +
                    'h3 a, ' +
                    'a[link-identifier]'
                );
                if (titleLink) productUrl = (titleLink.getAttribute("href") || "").trim();
            }
            if (!productUrl) {
                let ancestor = card;
                while (ancestor && ancestor !== document.body) {
                    if (ancestor.tagName === 'A') {
                        productUrl = (ancestor.getAttribute("href") || "").trim();
                        break;
                    }
                    ancestor = ancestor.parentElement;
                }
            }
            if (!productUrl && itemId) {
                productUrl = 'https://www.walmart.com/ip/' + encodeURIComponent(itemId);
            }
            if (productUrl && productUrl.startsWith('/')) {
                productUrl = 'https://www.walmart.com' + productUrl;
            }
            if (productUrl && !productUrl.startsWith('http')) {
                productUrl = '';
            }

            const price = _extractPrice(card);
            // 全量模式去重兜底：同一卡片可能同时命中多个卡片选择器，
            // 用 product_url+image_url 标记，Python 侧再做最终去重
            results.push({
                title: title,
                image_url: imageUrl,
                product_url: productUrl,
                price: price,
                tags: requireTags ? matchedTags : allTags,
            });
        } catch (e) {
            // 单卡失败不影响其他卡片
        }
    }
    return results;
}
"""


# ============================================================================
# 诊断 JS：未提取到带标签商品时，探查页面实际结构
# 返回：cards(候选卡片数)、tagSpans(Tag_tag__ span 数)、tagLikeSpans(class 含 Tag 的 span 数)、
#       bodyLen(body 文本长度)、sampleClasses(前 5 张卡片的 class 样本)、
#       sampleTagTexts(class 含 Tag 的 span 文本样本，用于发现新标签文案)
# ============================================================================
_DIAG_JS = r"""
() => {
    const result = {
        cards: 0, tagSpans: 0, tagLikeSpans: 0, bodyLen: 0,
        sampleClasses: [], sampleTagTexts: [], url: location.href,
    };
    try {
        result.bodyLen = (document.body && document.body.innerText || "").length;
    } catch (e) {}
    const rawCards = document.querySelectorAll(
        '[data-item-id], ' +
        'section[data-testid="list-view"] > div, ' +
        'div[class*="searchResult"], ' +
        'div[class*="productCard"], ' +
        'article'
    );
    const cardList = Array.from(rawCards);
    const topCards = cardList.filter(c =>
        !cardList.some(other => other !== c && other.contains(c))
    );
    result.cards = topCards.length;
    // 采样前 5 张卡片的 class 名（定位沃尔玛是否改了卡片结构）
    for (let i = 0; i < topCards.length && i < 5; i++) {
        const cls = topCards[i].className || "";
        result.sampleClasses.push(String(cls).slice(0, 120));
    }
    // 统计 span[class*="Tag_tag__"]（当前选择器）
    result.tagSpans = document.querySelectorAll('span[class*="Tag_tag__"]').length;
    // 统计所有 class 含 "Tag" 的 span（发现沃尔玛是否改了类名前缀）
    const tagLike = document.querySelectorAll('span[class*="Tag"]');
    result.tagLikeSpans = tagLike.length;
    for (let i = 0; i < tagLike.length && i < 8; i++) {
        const t = (tagLike[i].textContent || "").trim();
        if (t) result.sampleTagTexts.push(t.slice(0, 60));
    }
    return result;
}
"""


def extract_products(
    page: Any,
    seller_id: str,
    page_num: int,
    mode: str = "all",
    exclude_clothing: bool = False,
) -> List[Dict[str, Any]]:
    """
    从当前已加载的沃尔玛店铺页提取商品。

    参数:
        page: Playwright 的 Page 对象（需已导航到店铺页）
        seller_id: 店铺 ID（用于结果归属）
        page_num: 当前页码（写入结果的 page 字段）
        mode:
            - "all"   : 全量商品，不按标签过滤（tags 字段为卡片上的类标签文案，可能为空）
            - "tagged": 仅提取命中目标标签（Clearance / Best seller / ...）的商品
        exclude_clothing: 是否跳过服装类商品（标题关键词判定）

    返回:
        List[dict]，每个 dict 含：
            seller_id     : str           店铺 ID
            title         : str           商品标题
            image_url     : str           商品主图 URL
            product_url   : str           商品详情页 URL（可能为空）
            price         : str|None      价格文本（可能为空）
            tags          : List[str]     标签文本列表
            page          : int           页码
            extracted_at  : str           提取时间（ISO 8601）

        若 page.evaluate 失败或无匹配商品，返回空列表。
    """
    # 策略链（优化计划书 P3）：
    #   mode=all    → SSR __NEXT_DATA__ 优先（抗改版），无数据时走 DOM
    #   mode=tagged → DOM 优先（标签 span 识别成熟），DOM 空则 JSON 兜底
    if mode == "all":
        json_products = extract_products_from_next_data(
            page, seller_id, page_num, mode, exclude_clothing)
        if json_products.raw_count > 0:
            return json_products

    # 传给 JS 的参数：目标标签 + 购物车正则源码 + 是否要求标签命中
    # CART_TAG_PATTERN.pattern 形如 "In \d+(?:[KMkm])?\+ people's carts"，
    # 经 Playwright JSON 序列化后，JS 仍得到含字面反斜杠的字符串，
    # new RegExp(...) 能正确解释 \d 与 \+ 及 (?:...)。
    js_params = {
        "targetTags": TARGET_TAGS,
        "cartPattern": CART_TAG_PATTERN.pattern,
        "requireTags": mode == "tagged",
    }

    try:
        raw_items = page.evaluate(_EXTRACT_JS, js_params)
    except Exception as e:
        logger.error(
            f"[Extractor] seller={seller_id} page={page_num} "
            f"page.evaluate 失败: {type(e).__name__}: {e}"
        )
        return []

    if not raw_items or not isinstance(raw_items, list):
        if mode == "tagged":
            json_products = extract_products_from_next_data(
                page, seller_id, page_num, mode, exclude_clothing)
            if json_products.raw_count > 0:
                return json_products
        logger.info(
            f"[Extractor] seller={seller_id} page={page_num} 未提取到商品(mode={mode})"
        )
        # 诊断：未提取到商品时，探查页面实际结构，定位是页面未渲染/软封禁/HTML改版
        try:
            diag = page.evaluate(_DIAG_JS)
            logger.warning(
                f"[Extractor][Diag] seller={seller_id} page={page_num} "
                f"cards={diag.get('cards')} tagSpans={diag.get('tagSpans')} "
                f"tagLikeSpans={diag.get('tagLikeSpans')} bodyLen={diag.get('bodyLen')} "
                f"sampleClasses={diag.get('sampleClasses')} "
                f"sampleTagTexts={diag.get('sampleTagTexts')} "
                f"url={diag.get('url')}"
            )
        except Exception as diag_e:
            logger.warning(
                f"[Extractor][Diag] seller={seller_id} page={page_num} 诊断失败: "
                f"{type(diag_e).__name__}: {diag_e}"
            )
        return []

    extracted_at = datetime.now().isoformat(timespec="seconds")
    products: List[Dict[str, Any]] = []
    skipped_clothing = 0
    seen_keys: set = set()
    for item in raw_items:
        try:
            title = (item.get("title") or "").strip()
            image_url = (item.get("image_url") or "").strip()
            product_url = (item.get("product_url") or "").strip()
            price_raw = (item.get("price") or "").strip() or None
            tags = item.get("tags") or []
            if not title or not image_url:
                continue
            # 服装类商品跳过：标题拆词后与关键词集合做大小写不敏感相等比较
            if exclude_clothing and is_clothing_product(title):
                skipped_clothing += 1
                continue
            norm_tags: List[str] = []
            for t in tags:
                t = (t or "").strip()
                if t and t not in norm_tags:
                    norm_tags.append(t)
            # tagged 模式必须有标签；all 模式允许空标签
            if mode == "tagged" and not norm_tags:
                continue

            # 页内去重（JS 侧多选择器可能命中同一卡片）
            key = (title, image_url)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            _promo, _delivery = classify_badges(norm_tags)
            products.append({
                "seller_id": seller_id,
                "title": title,
                "image_url": image_url,
                "product_url": product_url,
                "price": price_raw,
                "price_value": _parse_money(price_raw or ""),
                "currency": "USD" if price_raw else None,
                "tags": norm_tags,
                "promo_tags": _promo,
                "delivery_badges": _delivery,
                "page": page_num,
                "extracted_at": extracted_at,
            })
        except Exception as e:
            logger.warning(
                f"[Extractor] seller={seller_id} page={page_num} "
                f"单条数据整理失败，已跳过: {type(e).__name__}: {e}"
            )
            continue

    logger.info(
        f"[Extractor] seller={seller_id} page={page_num} mode={mode} "
        f"提取到商品 {len(products)} 件"
        + (f"（服装类跳过 {skipped_clothing} 件）" if skipped_clothing else "")
    )
    if mode == "tagged" and not products:
        json_products = extract_products_from_next_data(
            page, seller_id, page_num, mode, exclude_clothing)
        if json_products.raw_count > 0:
            return json_products
    return ProductList(products, strategy="dom", raw_count=len(raw_items))


def extract_tagged_products(page: Any, seller_id: str, page_num: int) -> List[Dict[str, Any]]:
    """
    【兼容包装】提取带目标标签的商品（等价于 extract_products(mode="tagged")）。
    老行为保留：同时跳过服装类商品。
    """
    return extract_products(
        page, seller_id, page_num, mode="tagged", exclude_clothing=True,
    )


# ============================================================================
# 图片下载
# ============================================================================
def _sanitize_filename(name: str, max_len: int = 120) -> str:
    """Windows 文件名清洗：去掉非法字符，处理超长（保留 stem 末段 + hash + 扩展名）。"""
    if not name:
        return "unnamed.jpg"
    # Windows 非法字符: \ / : * ? " < > |
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", name).strip().strip(".")
    if not cleaned:
        cleaned = "unnamed"
    if len(cleaned) <= max_len:
        return cleaned
    p = Path(cleaned)
    stem = p.stem
    ext = p.suffix
    # 保留文件名末段（通常含唯一 hash），再拼接短 hash 避免冲突
    keep_tail = min(60, max(20, len(stem) // 2))
    tail = stem[-keep_tail:] if len(stem) > keep_tail else stem
    short_hash = hashlib.md5(stem.encode("utf-8")).hexdigest()[:8]
    new_stem = f"{tail}_{short_hash}"
    # 扩展名过长（>20）就直接丢了，避免极端情况
    if len(ext) > 20:
        ext = ""
    result = new_stem + ext
    if len(result) > max_len:
        result = result[:max_len]
    return result or "unnamed.jpg"


def _download_image(
    url: str,
    local_path: Path,
    timeout: int = PRODUCT_IMAGE_DOWNLOAD_TIMEOUT,
    max_retries: int = PRODUCT_IMAGE_DOWNLOAD_MAX_RETRIES,
) -> bool:
    """
    将单张图片下载到本地路径。
    使用 requests 流式下载，支持重试与更长超时。
    返回 True 表示成功，False 表示失败。
    """
    if not url:
        return False

    # 先清洗文件名，避免 Windows 非法字符 / 超长路径 导致 Errno 2
    try:
        sanitized_name = _sanitize_filename(local_path.name)
        if sanitized_name != local_path.name:
            local_path = local_path.with_name(sanitized_name)
    except Exception:
        pass
    try:
        parent = Path(local_path).parent
        if parent:
            parent.mkdir(parents=True, exist_ok=True)
    except Exception as mk_e:
        logger.warning(f"[Image] 无法创建目录 {local_path.parent}: {mk_e}")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.walmart.com/",
    }

    for attempt in range(max_retries + 1):
        try:
            with requests.get(
                url, headers=headers, timeout=(10, timeout), stream=True
            ) as resp:
                resp.raise_for_status()
                with open(local_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
            return True
        except Exception as e:
            logger.warning(
                f"[Image] 下载失败（尝试 {attempt + 1}/{max_retries + 1}）"
                f" {url[:80]} → {e}"
            )
            if attempt < max_retries:
                sleep_sec = PRODUCT_IMAGE_DOWNLOAD_RETRY_BACKOFF ** attempt
                time.sleep(sleep_sec)
    return False


def _url_to_filename(url: str) -> str:
    """从 URL 提取合法文件名（含扩展名），截断到 100 字符避免 Windows 路径超限"""
    try:
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        name = Path(path).name
        if "." in name and len(name) > 4:
            # 截断文件名主体部分（保留扩展名）
            stem = Path(name).stem
            ext = Path(name).suffix
            if len(stem) > 90:
                h = hashlib.md5(stem.encode()).hexdigest()[:12]
                stem = stem[:70] + "_" + h
            return stem + ext
        ext = ""
        if "image/webp" in url or "/webp/" in url:
            ext = ".webp"
        elif "/jpeg/" in url or "/jpg/" in url:
            ext = ".jpg"
        elif "/png/" in url:
            ext = ".png"
        else:
            ext = ".jpg"
        h = hashlib.md5(url.encode()).hexdigest()[:12]
        return f"{h}{ext}"
    except Exception:
        h = hashlib.md5(url.encode()).hexdigest()[:12]
        return f"{h}.jpg"


def download_product_images(
    products: List[Dict[str, Any]],
    skip_existing: bool = True,
) -> Tuple[int, int]:
    """
    批量下载商品主图到本地 PRODUCT_IMAGES_DIR/{seller_id}/ 目录。

    行为增强（保证"图片一定过得去"）：
      1) 下载成功立即把 {key=local_image_path, value=绝对正斜杠路径} 写回 **原 product dict**，
         后续 1688 入队/Excel 写入都直接复用这条稳定路径，避免跨 CWD/跨用户再次拼路径。
      2) 失败单独计入 fail（不阻断后续），且保证不会把一个"不存在路径"推到 1688 队列。
      3) 每个失败项重试 3 次（_download_image 内 max_retries 已启用），仍失败才 fail。

    返回:
        (成功数, 失败数)
    """
    PRODUCT_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    ok, fail = 0, 0
    for p in products:
        seller_id = p.get("seller_id", "unknown")
        image_url = (p.get("image_url") or "").strip()
        if not image_url:
            fail += 1
            continue

        filename = _url_to_filename(image_url)
        seller_dir = PRODUCT_IMAGES_DIR / str(seller_id)
        seller_dir.mkdir(parents=True, exist_ok=True)
        local_path = (seller_dir / filename).resolve()

        # 跳过已存在（大小 > 0），并把稳定 key 写回 dict
        if skip_existing and local_path.exists() and local_path.stat().st_size > 0:
            logger.debug(f"[Image] 跳过（已存在）{local_path.name}")
            p["local_image_path"] = str(local_path).replace("\\", "/")
            ok += 1
            continue

        if _download_image(image_url, local_path):
            # 下载成功：二次校验存在 + 非 0 字节，再写回 dict
            if local_path.exists() and local_path.stat().st_size > 0:
                p["local_image_path"] = str(local_path).replace("\\", "/")
                logger.info(f"[Image] ✅ 下载成功 {Path(p['local_image_path']).name}")
                ok += 1
                continue
            # 文件损坏（0字节）→ 走失败分支，删掉坏文件
            try:
                local_path.unlink(missing_ok=True)
            except Exception:
                pass
        logger.warning(f"[Image] ❌ 下载失败（重试已用尽）{image_url[:80]}")
        # 失败了也要保留下载 URL，方便一键补推脚本下次重新拉
        p.setdefault("download_fail_image_url", image_url)
        fail += 1

    logger.info(f"[Image] 批量下载完成：成功 {ok}，失败 {fail}")
    return ok, fail

