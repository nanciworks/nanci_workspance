"""IP 身份档案：每个代理 IP 绑定一套固定环境（指纹 / 时区 / 语言 / Cookie 罐）。

为什么需要：
- 同一 IP 每次出场如果指纹、时区、语言都在变，等于告诉风控"这里是机器"；
- Cookie 全局共用会把 IP A 养出来的 _pxhd/_pxvid 令牌串到 IP B，令牌-IP 不匹配
  反而更容易触发验证码。

做法：
- 首次使用某个 IP 时生成一份固定档案（设备指纹 + 时区 + 语言），持久化到
  data/ip_identities.json，之后该 IP 永远复用同一份"人设"；
- 每个 IP 一个独立 Cookie 罐 data/ip_cookies/{ip}.json，成功采集后写回自己的罐，
  下次该 IP 从冷却中恢复时带着自己的令牌回来；
- 时区优先取 GeoIP 真实归属地（utils.proxy_geo），查不到时按 IP 哈希稳定兜底。

对外接口：
    get_identity(ip)            -> dict | None   获取/按需创建档案
    stealth_opts_for(ip)        -> dict          浏览器指纹注入参数
    cookie_path(ip)             -> Path          该 IP 的 Cookie 罐路径
    record_result(ip, ok)       记录成功/失败次数
    reset_identity(ip)          重置指纹 + 清空该 IP 的 Cookie 罐
    snapshot()                  -> list[dict]    面板展示用
    prune(valid_ips)            清理已不在代理池里的档案与 Cookie
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from config.walmart_config import DATA_DIR
from utils.logger import get_logger

logger = get_logger("ip_identity")

IDENTITY_FILE: Path = DATA_DIR / "ip_identities.json"
COOKIE_DIR: Path = DATA_DIR / "ip_cookies"

# 美国 IP 场景下合理的设备画像池（vendor / renderer / 核心数）
# 注意：renderer 必须是真实 GPU ANGLE 串；SwiftShader/Basic Render/llvmpipe
# 只会出现在无头/软渲染，是闸门必查项，有头实跑必须产出真实 ANGLE 串。
_DEVICES: List[dict] = [
    {"vendor": "Intel Inc.", "renderer": "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 4},
    {"vendor": "Intel Inc.", "renderer": "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 8},
    {"vendor": "NVIDIA Corporation", "renderer": "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 12},
    {"vendor": "NVIDIA Corporation", "renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 16},
    {"vendor": "Advanced Micro Devices, Inc.", "renderer": "ANGLE (AMD, AMD Radeon Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 8},
    {"vendor": "Intel Inc.", "renderer": "ANGLE (Intel, Intel(R) Iris(R) Plus Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 8},
    {"vendor": "NVIDIA Corporation", "renderer": "ANGLE (NVIDIA, NVIDIA GeForce MX350 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 6},
    {"vendor": "Intel Inc.", "renderer": "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 4},
    {"vendor": "NVIDIA Corporation", "renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 2070 Direct3D11 vs_5_0 ps_5_0, D3D11)", "hardware_concurrency": 16},
    {"vendor": "Google Inc.", "renderer": "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), Vulkan)", "hardware_concurrency": 8},
]
_US_TIMEZONES = ["America/New_York", "America/Chicago", "America/Los_Angeles", "America/Denver"]

# 国家 → (locale, languages, 默认时区)。多国池 persona 对齐，避免地区矛盾。
_COUNTRY_PROFILE = {
    "US": ("en-US", ["en-US", "en"], "America/Los_Angeles"),
    "GB": ("en-GB", ["en-GB", "en"], "Europe/London"),
    "DE": ("de-DE", ["de-DE", "en"], "Europe/Berlin"),
}

_lock = threading.RLock()
_cache: Dict[str, dict] = {}
_loaded = False


# ------------------------------------------------------------------ 存取
def _load() -> None:
    global _cache, _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
        try:
            if IDENTITY_FILE.exists():
                raw = json.loads(IDENTITY_FILE.read_text(encoding="utf-8"))
                _cache = raw.get("ips") or {}
                logger.info(f"[Identity] 已加载 {len(_cache)} 个 IP 身份档案")
        except Exception as e:
            logger.warning(f"[Identity] 档案读取失败: {e}")
            _cache = {}


def _save() -> None:
    with _lock:
        try:
            IDENTITY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = IDENTITY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "ips": _cache},
                ensure_ascii=False,
            ), encoding="utf-8")
            os.replace(str(tmp), str(IDENTITY_FILE))
        except Exception as e:
            logger.warning(f"[Identity] 档案保存失败: {e}")


# ------------------------------------------------------------------ 构建档案
def _geo_timezone(ip: str) -> Optional[str]:
    """GeoIP 真实时区；查询失败/无缓存返回 None（不触发网络查询）。"""
    try:
        from utils.proxy_geo import timezone_for
        return timezone_for(ip)
    except Exception:
        return None


def _geo_country(ip: str) -> Optional[str]:
    """GeoIP 国家码；缓存未命中返回 None（由池归属兜底）。"""
    try:
        from utils.proxy_geo import country_code_for
        return country_code_for(ip)
    except Exception:
        return None


def _region(ip: str) -> str:
    try:
        from utils.proxy_geo import region_label
        return region_label(ip)
    except Exception:
        return ""


def _build_identity(ip: str, country: Optional[str] = None) -> dict:
    """按 IP 稳定地生成一份档案（同一 IP 无论何时重建结果一致）。

    persona×引擎硬绑定字段：
    - ua_major: 本机真实 Chrome 大版本（与 sec-ch-ua / User-Agent 同源）
    - curl_impersonate: 同会话 HTTP 引擎必须使用的 curl_cffi 档位；
      混用=换设备，直接进设备图谱。curl_cffi 0.17 最高 chrome152，
      真机 157 时取 min(157,152)=152 就近匹配。
    - seed: canvas/audio 噪声派生种子，同 persona 稳定，L3 换 persona 才轮转。

    country: 池归属（US/DE/GB）。决定语言/时区默认值，避免"德国 IP + en-US"矛盾。
    """
    rnd = random.Random(f"walmart-ip:{ip}")
    device = dict(rnd.choice(_DEVICES))
    cc = (country or _geo_country(ip) or "US").strip().upper()
    if cc not in _COUNTRY_PROFILE:
        cc = "US"
    locale, languages, default_tz = _COUNTRY_PROFILE[cc]
    tz = _geo_timezone(ip) or default_tz
    if cc == "US" and not _geo_timezone(ip):
        tz = rnd.choice(_US_TIMEZONES)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        from config.walmart_config import CHROME_MAJOR as _major
        ua_major = int(_major or 157)
    except Exception:
        ua_major = 157
    try:
        from utils.fingerprint import resolve_impersonate
        impersonate = resolve_impersonate(ua_major)
    except Exception:
        impersonate = "chrome152"
    seed = rnd.randint(10000, 99999)
    return {
        "ip": ip,
        "created_at": now,
        "updated_at": now,
        "fingerprint": {
            "vendor": device["vendor"],
            "renderer": device["renderer"],
            "hardware_concurrency": device["hardware_concurrency"],
            "languages": languages,
            "platform": "Win32",
        },
        "timezone": tz,
        "locale": locale,
        "country": cc,
        "region": _region(ip),
        "ua_major": ua_major,
        "curl_impersonate": impersonate,
        "seed": seed,
        "success_count": 0,
        "fail_count": 0,
        "last_used": 0.0,
    }


def get_identity(ip: str, create: bool = True, country: Optional[str] = None) -> Optional[dict]:
    """获取 IP 档案；不存在且 create=True 时按需创建并持久化。

    country: 池归属提示（US/DE/GB），仅在新建档案时生效；已存在档案保持不变
    （同一 IP 的 persona 必须稳定，不随调用方变化）。
    """
    ip = (ip or "").strip()
    if not ip:
        return None
    _load()
    created = False
    with _lock:
        ident = _cache.get(ip)
        if ident is None and create:
            ident = _build_identity(ip, country=country)
            _cache[ip] = ident
            created = True
    if created:
        _save()
        logger.info(
            f"[Identity] 新建 IP 档案 {ip}（{ident.get('country')}）→ "
            f"{ident['fingerprint']['renderer']} @{ident['timezone']}"
        )
    return ident


def locale_for_ip(ip: str, country: Optional[str] = None) -> str:
    """该 IP persona 的 locale（en-US / en-GB / de-DE），供 HTTP Accept-Language 使用。"""
    ident = get_identity(ip, country=country) or {}
    return ident.get("locale") or "en-US"


def stealth_opts_for(ip: str, country: Optional[str] = None) -> dict:
    """返回 browser_stealth.apply_stealth 可直接使用的指纹参数。"""
    ident = get_identity(ip, country=country) or {}
    fp = ident.get("fingerprint") or {}
    return {
        "languages": tuple(fp.get("languages") or ("en-US", "en")),
        "vendor": fp.get("vendor") or "Intel Inc.",
        "renderer": fp.get("renderer") or "Intel(R) UHD Graphics 630",
        "hardware_concurrency": int(fp.get("hardware_concurrency") or 8),
        "timezone": ident.get("timezone"),
        "seed": int(ident.get("seed") or 10000),
        "ua_major": int(ident.get("ua_major") or 157),
        "curl_impersonate": ident.get("curl_impersonate") or "chrome152",
        "webgl_override": _webgl_override_enabled(),
    }


def _webgl_override_enabled() -> bool:
    """T1+ 默认不覆写 WebGL（真机 ANGLE 串才自洽）；仅调试画像时开启。"""
    try:
        from config.settings import settings
        return bool(getattr(settings, "stealth_webgl_override", False))
    except Exception:
        return False


def record_gate(ip: str, ok: bool, renderer: Optional[str],
                failures: Optional[List[str]] = None) -> None:
    """把闸门实测结果写进 persona 档案（真实渲染器 / 是否过门 / 失败项）。"""
    ident = get_identity(ip)
    if not ident:
        return
    with _lock:
        ident["last_gate"] = {
            "ok": bool(ok),
            "renderer": (renderer or "")[:200],
            "failures": list(failures or [])[:8],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        ident["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _save()


def persona_summary(ip: str) -> dict:
    """persona×引擎绑定摘要（面板/日志用：UA 大版本 + curl 档位 + seed）。"""
    ident = get_identity(ip) or {}
    return {
        "ip": ip,
        "ua_major": ident.get("ua_major"),
        "curl_impersonate": ident.get("curl_impersonate"),
        "seed": ident.get("seed"),
        "timezone": ident.get("timezone"),
    }


# ------------------------------------------------------------------ Cookie 罐
def cookie_path(ip: str) -> Path:
    """该 IP 专属 Cookie 罐路径（目录按需创建）。"""
    COOKIE_DIR.mkdir(parents=True, exist_ok=True)
    safe = (ip or "unknown").strip() or "unknown"
    return COOKIE_DIR / f"{safe}.json"


def has_warm_cookies(ip: str) -> bool:
    try:
        p = cookie_path(ip)
        return p.exists() and p.stat().st_size > 2
    except Exception:
        return False


# ------------------------------------------------------------------ 统计 / 重置 / 清理
def record_result(ip: str, ok: bool) -> None:
    ident = get_identity(ip)
    if not ident:
        return
    with _lock:
        if ok:
            ident["success_count"] = int(ident.get("success_count", 0)) + 1
        else:
            ident["fail_count"] = int(ident.get("fail_count", 0)) + 1
        ident["last_used"] = time.time()
        ident["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _save()


def reset_identity(ip: str) -> bool:
    """重置该 IP 的指纹并清空 Cookie 罐（下个任务以"新身份"出现）。"""
    ip = (ip or "").strip()
    if not ip:
        return False
    _load()
    with _lock:
        _cache[ip] = _build_identity(ip)
    _save()
    try:
        cookie_path(ip).unlink(missing_ok=True)
    except Exception as e:
        logger.warning(f"[Identity] 清理 Cookie 罐失败 {ip}: {e}")
    logger.info(f"[Identity] 已重置 IP 身份: {ip}")
    return True


def snapshot() -> List[dict]:
    """面板展示用快照（含是否已有热 Cookie）。"""
    _load()
    with _lock:
        items = []
        for ip, ident in _cache.items():
            fp = ident.get("fingerprint") or {}
            try:
                from utils.ladder import persona_frozen as _frozen
                frozen = bool(_frozen(ip))
            except Exception:
                frozen = False
            items.append({
                "ip": ip,
                "region": ident.get("region") or "",
                "timezone": ident.get("timezone") or "",
                "renderer": fp.get("renderer") or "",
                "hardware_concurrency": fp.get("hardware_concurrency"),
                "ua_major": ident.get("ua_major"),
                "curl_impersonate": ident.get("curl_impersonate") or "",
                "seed": ident.get("seed"),
                "frozen": frozen,
                "success": int(ident.get("success_count", 0)),
                "fail": int(ident.get("fail_count", 0)),
                "warm_cookie": has_warm_cookies(ip),
                "last_used": ident.get("last_used") or 0.0,
            })
        return items


def prune(valid_ips: Iterable[str], remove_cookies: bool = True) -> int:
    """删除不在有效 IP 集合中的档案（可选同时删 Cookie 罐）。返回清理条数。"""
    _load()
    valid = {str(x).strip() for x in valid_ips if str(x).strip()}
    removed = 0
    with _lock:
        for ip in list(_cache.keys()):
            if ip in valid:
                continue
            _cache.pop(ip, None)
            removed += 1
            if remove_cookies:
                try:
                    cookie_path(ip).unlink(missing_ok=True)
                except Exception:
                    pass
    if removed:
        _save()
        logger.info(f"[Identity] 已清理 {removed} 个失效 IP 档案")
    return removed
