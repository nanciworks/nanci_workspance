"""persona×引擎硬绑定：TLS/UA 同源解析。

混用=换设备，直接进设备图谱：
- 同一 persona 的浏览器 UA 大版本与 curl_cffi impersonate 必须同源；
- curl_cffi 0.17 最高 chrome152，真机 157 时就近匹配 chrome152；
- settings.curl_impersonate 非 auto 时强制用该档（调试/钉版本用）。
"""
from __future__ import annotations

import re


def available_chrome_impersonates() -> list:
    try:
        from curl_cffi import BrowserTypeLiteral
        import typing
        return [a for a in typing.get_args(BrowserTypeLiteral)
                if isinstance(a, str) and a.startswith("chrome")]
    except Exception:
        return ["chrome146", "chrome152", "chrome"]


def _chrome_major_of(tag: str) -> int:
    m = re.search(r"(\d+)", tag or "")
    return int(m.group(1)) if m else 0


def resolve_impersonate(ua_major: int | str = 157) -> str:
    """按 UA 大版本就近匹配 curl_cffi chrome 档。"""
    try:
        from config.settings import settings
        forced = (getattr(settings, "curl_impersonate", "auto") or "auto").strip()
        if forced.lower() != "auto":
            return forced
    except Exception:
        pass
    try:
        want = int(str(ua_major).strip())
    except Exception:
        want = 157
    cands = available_chrome_impersonates()
    majors = sorted({_chrome_major_of(c) for c in cands if _chrome_major_of(c) > 0})
    if not majors:
        return "chrome152"
    best = min(majors, key=lambda m: (0 if m <= want else 1000, abs(m - want)))
    return f"chrome{best}"


def impersonate_for_ip(ip: str, country: str | None = None) -> str:
    """该 IP persona 的 curl 档位（档案缺失时按真机版本就近匹配）。"""
    try:
        from utils.ip_identity import get_identity
        ident = (get_identity(ip, create=False)
                 or get_identity(ip, country=country) or {})
        saved = (ident.get("curl_impersonate") or "").strip()
        if saved:
            return saved
        return resolve_impersonate(ident.get("ua_major", 157))
    except Exception:
        return resolve_impersonate(157)
