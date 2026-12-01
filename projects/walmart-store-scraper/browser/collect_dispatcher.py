"""采集调度器：engine=auto|http|browser 的统一入口与回落逻辑。

auto：HTTP 引擎优先（快、省资源）；遇到 captcha/bot wall/blocked/解析失败/
代理失败时回落浏览器引擎（真实 Chrome + 验证码处理）。POOL_EXHAUSTED /
INVALID_INPUT / CANCELLED 不回落，直接返回。
"""
from __future__ import annotations

from typing import Optional

from config.settings import settings
from core.errors import CollectCancelled, CollectError, ErrorCode
from core.filters import apply_custom_filters
from core.models import CollectOutcome
from utils.logger import get_logger

logger = get_logger("dispatcher")

_FALLBACK_CODES = {
    ErrorCode.CAPTCHA_FAILED, ErrorCode.BOT_WALL, ErrorCode.BLOCKED,
    ErrorCode.EXTRACT_FAILED, ErrorCode.PROXY_FAILED, ErrorCode.PAGE_TIMEOUT,
    ErrorCode.INTERNAL,
}

# 风控类失败：换 IP 快重试，不回落浏览器（浏览器 60s+/页，且验证码基本过不了）
_RISK_CODES = {ErrorCode.CAPTCHA_FAILED, ErrorCode.BOT_WALL, ErrorCode.BLOCKED}


def _fallback_codes() -> set:
    codes = set(_FALLBACK_CODES)
    if not settings.captcha_solve:
        codes -= _RISK_CODES
    return codes


def _failure(code: ErrorCode, reason: str, products=None, missing=None) -> CollectOutcome:
    return CollectOutcome(products=products or [], ok=False, reason=reason,
                          error_code=code, partial=bool(products),
                          missing_pages=missing or [])


def run_collect(
    store_input: str,
    mode: str = "all",
    exclude_clothing: bool = False,
    max_pages: Optional[int] = None,
    download_images: bool = False,
    page_wait: Optional[float] = None,
    instance_cfg: Optional[dict] = None,
    cancel_check=None,
    progress_cb=None,
    engine: Optional[str] = None,
    custom: Optional[dict] = None,
    prefer_ip: Optional[str] = None,
    segment: Optional[str] = None,
    exclude_ips: Optional[list] = None,
    strategy: Optional[str] = None,
    country: Optional[str] = None,
    resume_page: int = 1,
) -> CollectOutcome:
    from browser.walmart_store import run_store_collect
    from engines.http_engine import run_http_collect

    engine = (engine or settings.default_engine or "auto").lower()
    common = dict(
        mode=mode, exclude_clothing=exclude_clothing, max_pages=max_pages,
        page_wait=page_wait, instance_cfg=instance_cfg,
        cancel_check=cancel_check, progress_cb=progress_cb,
    )

    if engine in ("auto", "http"):
        try:
            outcome = run_http_collect(
                store_input, custom=custom,
                prefer_ip=prefer_ip, segment=segment, exclude_ips=exclude_ips,
                strategy=strategy, country=country,
                resume_page=resume_page, **common)
            if download_images and outcome.products:
                from browser.product_extractor import download_product_images
                ok_n, fail_n = download_product_images(outcome.products)
                logger.info(f"[Dispatcher] HTTP 结果图片下载 ok={ok_n} fail={fail_n}")
            return outcome
        except CollectCancelled as e:
            return CollectOutcome(products=e.partial_products, ok=False,
                                  cancelled=True, partial=True,
                                  missing_pages=e.missing_pages,
                                  error_code=ErrorCode.CANCELLED, reason="cancelled")
        except CollectError as e:
            if engine == "http" or e.code not in _fallback_codes():
                return _failure(e.code, e.detail, e.partial_products, e.missing_pages)
            logger.warning(f"[Dispatcher] HTTP 引擎 {e.code.value} → 回落浏览器: {e.detail}")

    # 浏览器引擎
    try:
        outcome = run_store_collect(
            store_input, download_images=download_images,
            prefer_ip=prefer_ip, segment=segment, exclude_ips=exclude_ips,
            strategy=strategy, country=country, resume_page=resume_page, **common)
    except CollectCancelled as e:
        return CollectOutcome(products=e.partial_products, ok=False, cancelled=True,
                              partial=True, missing_pages=e.missing_pages,
                              error_code=ErrorCode.CANCELLED, reason="cancelled")
    if custom and outcome.products:
        outcome.products = apply_custom_filters(outcome.products, **custom)
        outcome.partial = outcome.partial or False
    return outcome
