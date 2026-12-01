"""HTTP 采集引擎：SS 中继 + curl_cffi 直取 SSR __NEXT_DATA__，无需 Chrome。

实测依据（2026-11-12）：通过 SS 隧道请求 shopall 与 ?page=2 均 200，
SSR JSON 含完整商品（40/页，count=总数）。本引擎把单页成本从
「Chrome 渲染 20~35s + 翻页等待」降到「一次 HTTP 2~4s + 自适应节奏」。

风控回落：captcha / bot wall / blocked / 解析失败 → 抛 CollectError，
由 dispatcher（engine=auto）回落到浏览器引擎；IP 按既有冷却语义上报。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

from browser.product_extractor import (
    extract_products_from_data,
    html_page_state,
    parse_next_data_html,
)
from config.settings import settings
from config.walmart_config import MAX_PAGES_PER_SHOP, WALMART_SHOP_URL
from core.errors import CollectCancelled, CollectError, ErrorCode
from core.filters import apply_custom_filters
from core.models import CollectOutcome
from core.pacing import Pacer
from utils.logger import get_logger
from utils.proxy_pool import get_proxy_pool
from utils.ss_proxy_manager import SSProxyManager

logger = get_logger("http_engine")

_sessions: Dict[str, dict] = {}
_lock = threading.Lock()


class _HttpSession:
    def __init__(self, proxy_server: str, impersonate: str = "chrome152",
                 locale: str = "en-US"):
        from curl_cffi import requests as cr
        self.proxy = proxy_server
        self.impersonate = impersonate or "chrome152"
        self.locale = locale or "en-US"
        self.session = cr.Session(
            impersonate=self.impersonate,
            proxies={"http": proxy_server, "https": proxy_server},
            timeout=30,
        )
        self.warmed = False

    def _accept_language(self) -> str:
        lang = self.locale.split("-")[0] or "en"
        if lang == "en":
            return f"{self.locale},en;q=0.9"
        return f"{self.locale},{lang};q=0.9,en;q=0.8"

    def warm(self) -> None:
        if self.warmed:
            return
        try:
            self.session.get("https://www.walmart.com/",
                             headers={"Accept-Language": self._accept_language()})
        except Exception as e:
            logger.debug(f"[HTTP] 预热失败（忽略）: {type(e).__name__}: {e}")
        self.warmed = True

    def get(self, url: str, referer: Optional[str] = None):
        headers = {"Accept-Language": self._accept_language()}
        if referer:
            headers["Referer"] = referer
        return self.session.get(url, headers=headers)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


def _acquire(instance_id: str, prefer_ip: Optional[str], segment: Optional[str],
             exclude_ips: Optional[list], strategy: Optional[str],
             country: Optional[str] = None) -> dict:
    pool = get_proxy_pool()
    ss = SSProxyManager.get()
    min_rest = float(settings.ip_reuse_interval_seconds)
    now = time.time()
    with _lock:
        st = _sessions.get(instance_id)
    if st is not None and not prefer_ip:
        info = st["info"]
        rested = (now - float(st.get("last_end") or st["since"])) >= min_rest
        if (rested and info.is_available() and ss.is_leased_to(info, instance_id)
                and st["tasks"] < settings.sticky_max_tasks
                and (now - st["since"]) < settings.sticky_ttl_seconds
                and (not country or (getattr(info, "country", "") or "").upper()
                     in (country.upper(),))):
            return st
    info = pool.get(holder=instance_id, prefer_ip=prefer_ip, segment=segment,
                    exclude_ips=exclude_ips, strategy=strategy,
                    min_interval_seconds=min_rest, country=country)
    if info is None:
        raise CollectError(ErrorCode.POOL_EXHAUSTED, "代理池无可用 IP（HTTP 引擎）")
    server = (info.to_playwright() or {}).get("server") or ""
    info_country = getattr(info, "country", "") or country
    try:
        from utils.fingerprint import impersonate_for_ip
        imp = impersonate_for_ip(getattr(info, "remote_ip", "") or "",
                                 country=info_country)
    except Exception:
        imp = "chrome152"
    try:
        from utils.ip_identity import locale_for_ip
        locale = locale_for_ip(getattr(info, "remote_ip", "") or "",
                               country=info_country)
    except Exception:
        locale = "en-US"
    sess = _HttpSession(server, impersonate=imp, locale=locale)
    sess.warm()
    st = {"info": info, "session": sess, "since": time.time(), "tasks": 0,
          "last_end": 0.0}
    with _lock:
        _sessions[instance_id] = st
    logger.info(f"[HTTP] instance={instance_id} 出口={getattr(info,'remote_ip',server)} "
                f"池={info_country or '?'} locale={locale}")
    return st


def _drop(instance_id: str) -> None:
    with _lock:
        st = _sessions.pop(instance_id, None)
    if st:
        st["session"].close()


def _interruptible_wait(seconds: float, cancel_check) -> bool:
    end = time.time() + max(0.0, seconds)
    while True:
        if cancel_check and cancel_check():
            return False
        remain = end - time.time()
        if remain <= 0:
            return True
        time.sleep(min(1.0, remain))


def run_http_collect(
    store_input: str,
    mode: str = "all",
    exclude_clothing: bool = False,
    max_pages: Optional[int] = None,
    page_wait: Optional[float] = None,
    instance_cfg: Optional[dict] = None,
    cancel_check=None,
    progress_cb=None,
    custom: Optional[dict] = None,
    prefer_ip: Optional[str] = None,
    segment: Optional[str] = None,
    exclude_ips: Optional[list] = None,
    strategy: Optional[str] = None,
    country: Optional[str] = None,
    resume_page: int = 1,
) -> CollectOutcome:
    from browser.walmart_store import parse_store_input

    seller_id = parse_store_input(store_input)
    cfg = instance_cfg or {"instance_id": "http_default"}
    iid = cfg.get("instance_id", "http_default")
    started = time.time()
    pool = get_proxy_pool()
    st = _acquire(iid, prefer_ip, segment, exclude_ips, strategy, country=country)
    info = st["info"]
    sess: _HttpSession = st["session"]
    pacer = Pacer(base=page_wait, adaptive=settings.adaptive_pacing)
    exit_ip = getattr(info, "remote_ip", "") or ""
    # 熔断前置：已弃组合 / 已弃目标直接停，不浪费请求
    try:
        from utils.ladder import is_quarantined, target_quit
        if target_quit(seller_id):
            raise CollectError(ErrorCode.BLOCKED,
                               f"target quit by ladder: {seller_id}")
        if exit_ip and is_quarantined(seller_id, exit_ip):
            pool.report_fail(info)
            _drop(iid)
            raise CollectError(ErrorCode.BLOCKED,
                               f"combo quarantined: {seller_id}@{exit_ip}")
    except CollectError:
        raise
    except Exception:
        pass

    effective_max = max_pages if (max_pages and max_pages > 0) else MAX_PAGES_PER_SHOP
    all_products: List[dict] = []
    seen: set = set()
    missing: List[int] = []
    empty_store = False
    total_hint = 0
    no_new = 0
    pages_done = 0
    base_url = WALMART_SHOP_URL.format(seller_id=seller_id)
    from utils.session import SessionBudget
    budget = SessionBudget.new()

    try:
        for page_num in range(max(1, resume_page), effective_max + 1):
            if cancel_check and cancel_check():
                raise CollectCancelled(all_products, missing)
            if budget.exhausted():
                logger.info(f"[Session] HTTP 会话预算用尽（{budget.reason()}），"
                            f"保留已采 {len(all_products)} 条")
                break
            if page_num > max(1, resume_page):
                if not _interruptible_wait(pacer.next_wait(), cancel_check):
                    raise CollectCancelled(all_products, missing)
            url = base_url if page_num == 1 else f"{base_url}?page={page_num}"
            try:
                resp = sess.get(url)
            except Exception as e:
                pool.report_fail_connection(info)
                _drop(iid)
                raise CollectError(ErrorCode.PROXY_FAILED,
                                   f"{type(e).__name__}: {str(e)[:150]}") from e
            html = resp.text or ""
            if resp.status_code in (404, 410):
                # 店铺不存在：不是 IP 问题 → 不惩罚代理、不重试
                _drop(iid)
                raise CollectError(ErrorCode.INVALID_INPUT,
                                   f"store not found (HTTP {resp.status_code})")
            if resp.status_code == 429:
                pool.report_fail(info)
                _drop(iid)
                raise CollectError(ErrorCode.BLOCKED, "HTTP 429 rate limited")
            if resp.status_code >= 400:
                pool.report_fail(info)
                _drop(iid)
                raise CollectError(ErrorCode.BLOCKED, f"HTTP {resp.status_code}")
            state, snippet = html_page_state(html)
            if state in ("captcha", "blocked"):
                low_snip = f"{snippet} {html[:20000]}".lower()
                if any(k in low_snip for k in ("arkose", "funcaptcha", "recaptcha",
                                               "account locked", "account suspended")):
                    try:
                        from utils.ladder import note_outcome as _ln
                        _ln(seller_id, exit_ip, ok=False, code="HARD_STOP",
                            snippet=snippet)
                    except Exception:
                        pass
                    pool.report_fail_captcha(info)
                    _drop(iid)
                    raise CollectError(ErrorCode.HARD_STOP,
                                       f"hard stop: {snippet[:120]}")
            try:
                from utils.ladder import note_outcome as _ladder_note
                if state in ("captcha", "blocked"):
                    _ladder_note(seller_id, exit_ip, ok=False,
                                 code=state, snippet=snippet)
                elif resp.status_code == 429:
                    _ladder_note(seller_id, exit_ip, ok=False,
                                 code="429", snippet="")
            except Exception:
                pass
            if state == "captcha":
                pool.report_fail_captcha(info)
                _drop(iid)
                raise CollectError(ErrorCode.CAPTCHA_FAILED, f"captcha: {snippet}")
            if state == "blocked":
                low = html.lower()
                if any(k in low for k in ("so close to the season", "you're so close")):
                    pool.report_fail_bot_wall(info)
                    _drop(iid)
                    raise CollectError(ErrorCode.BOT_WALL, f"bot wall: {snippet}")
                pool.report_fail(info)
                _drop(iid)
                raise CollectError(ErrorCode.BLOCKED, f"blocked: {snippet}")

            if "there are no results in this store" in html.lower():
                empty_store = True
                pages_done = page_num
                break

            data = parse_next_data_html(html)
            if data is None:
                pacer.observe(ok=True, soft=True)
                missing.append(page_num)
                pages_done = page_num
                continue
            products = extract_products_from_data(data, seller_id, page_num,
                                                  mode="all",
                                                  exclude_clothing=exclude_clothing)
            total_hint = max(total_hint, products.total_count)
            if custom:
                products = apply_custom_filters(products, **custom)
            new = [p for p in products
                   if (p.get("title"), p.get("image_url")) not in seen]
            for p in new:
                seen.add((p.get("title"), p.get("image_url")))
            all_products.extend(new)
            pages_done = page_num
            budget.tick(1)
            no_new = 0 if new else no_new + 1
            pacer.observe(ok=True, soft=(len(products) == 0))
            if progress_cb:
                try:
                    progress_cb(page_num, len(all_products), total_hint or None)
                except Exception:
                    pass
            if total_hint and len(all_products) >= total_hint:
                break
            if no_new >= 2:
                break
        # tagged / custom 标签过滤在提取后统一做（all 提取保证不漏）
        if mode == "tagged":
            from browser.product_extractor import _matches_target_tags
            all_products = [p for p in all_products
                            if _matches_target_tags(p.get("tags") or [])]
        # 0 商品且没有官方空店标记：不能当作成功（会静默丢数据）。
        # 抛 EXTRACT_FAILED 让 auto 回落浏览器（浏览器能识别空店态），
        # 纯 http 模式则如实失败。
        if (not all_products and not empty_store and mode == "all"
                and not exclude_clothing):
            raise CollectError(ErrorCode.EXTRACT_FAILED,
                               "0 products without empty-store marker")
        pool.report_success(info)
        st["tasks"] += 1
        try:
            from utils.ladder import note_outcome as _ladder_ok
            _ladder_ok(seller_id, exit_ip, ok=True, code="ok")
        except Exception:
            pass
        return CollectOutcome(
            products=all_products, ok=True, reason="ok",
            partial=bool(missing), missing_pages=missing,
            empty_store=empty_store, pages_done=pages_done,
            cost_seconds=round(time.time() - started, 1),
        )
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
        # 任务结束即开始计时「同一 IP 休息间隔」；换 IP 的下一任务无需等待
        st["last_end"] = time.time()
        try:
            SSProxyManager.get().mark_used(info)
        except Exception:
            pass
