"""代理 IP 地区标签（GeoIP）与时区联动。

作用：
- 为代理池 IP 批量查询归属地（国家/州/城市/时区），结果缓存到
  data/proxy_geo.json（离线可用，避免每次启动都查询）。
- 采集时按当前代理 IP 的时区联动浏览器（CDP Emulation.setTimezoneOverride），
  配合强制 en-US 语言，消除"美国 IP + 中国时区/语言"的画像矛盾。

数据源：ip-api.com 批量接口（免费，100 IP/请求，限 15 请求/分钟）。
查询走直连（绕过系统代理），失败不影响主流程。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from config.walmart_config import DATA_DIR
from utils.logger import get_logger

logger = get_logger("proxy_geo")

GEO_FILE: Path = DATA_DIR / "proxy_geo.json"
FIELDS = "status,country,countryCode,regionName,region,city,timezone,query"
BATCH_SIZE = 100
BATCH_INTERVAL = 4.8          # ip-api 免费额度 15 次/分钟 → 每 4.8s 一批
_CACHE_TTL_DAYS = 30          # 归属地缓存有效期

_lock = threading.RLock()
_cache: Dict[str, dict] = {}
_cache_loaded = False


def _load() -> None:
    global _cache, _cache_loaded
    with _lock:
        if _cache_loaded:
            return
        _cache_loaded = True
        try:
            if GEO_FILE.exists():
                raw = json.loads(GEO_FILE.read_text(encoding="utf-8"))
                _cache = raw.get("ips") or {}
                logger.info(f"[Geo] 已加载归属地缓存: {len(_cache)} 个 IP")
        except Exception as e:
            logger.warning(f"[Geo] 缓存读取失败: {e}")
            _cache = {}


def _save() -> None:
    with _lock:
        try:
            GEO_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = GEO_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "ips": _cache},
                ensure_ascii=False,
            ), encoding="utf-8")
            tmp.replace(GEO_FILE)
        except Exception as e:
            logger.warning(f"[Geo] 缓存写入失败: {e}")


def _fetch_batch(ips: List[str]) -> List[Optional[dict]]:
    """调用 ip-api 批量接口；失败返回 None 列表。直连（绕过系统代理）。"""
    payload = json.dumps(ips).encode()
    req = urllib.request.Request(
        f"http://ip-api.com/batch?fields={FIELDS}",
        data=payload, method="POST",
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return [None] * len(ips)
    out: List[Optional[dict]] = []
    for item in data:
        if isinstance(item, dict) and item.get("status") == "success":
            out.append({
                "ip": item.get("query"),
                "country": item.get("country", ""),
                "country_code": item.get("countryCode", ""),
                "region": item.get("regionName", ""),
                "region_code": item.get("region", ""),
                "city": item.get("city", ""),
                "timezone": item.get("timezone", ""),
                "checked_at": time.time(),
            })
        else:
            out.append(None)
    return out


def _fetch_batch_safe(ips: List[str], depth: int = 0) -> List[Optional[dict]]:
    """批量查询；失败自动对半拆分重试（大请求偶发超时）。"""
    try:
        return _fetch_batch(ips)
    except Exception as e:
        if depth >= 3 or len(ips) <= 10:
            logger.debug(f"[Geo] 批次失败（{len(ips)} IP）: {type(e).__name__}: {e}")
            return [None] * len(ips)
        mid = max(1, len(ips) // 2)
        time.sleep(1.2)
        return _fetch_batch_safe(ips[:mid], depth + 1) + _fetch_batch_safe(ips[mid:], depth + 1)


def ensure_geo(ips: Iterable[str], only_missing: bool = True) -> Dict[str, int]:
    """为给定 IP 补齐归属地缓存。返回统计 {total, known, added, failed}。"""
    _load()
    ips = sorted({str(ip).strip() for ip in ips if str(ip).strip()})
    now = time.time()
    ttl = _CACHE_TTL_DAYS * 86400
    todo = []
    known = 0
    for ip in ips:
        info = _cache.get(ip)
        if info and (not info.get("checked_at") or now - info["checked_at"] < ttl):
            known += 1
            if only_missing:
                continue
        todo.append(ip)

    added = failed = 0
    for i in range(0, len(todo), BATCH_SIZE):
        batch = todo[i:i + BATCH_SIZE]
        try:
            results = _fetch_batch_safe(batch)
            for ip, info in zip(batch, results):
                if info:
                    with _lock:
                        _cache[ip] = info
                    added += 1
                else:
                    failed += 1
            _save()
            logger.info(f"[Geo] 批次 {i // BATCH_SIZE + 1}: {len(batch)} 个 IP，"
                        f"成功 {sum(1 for r in results if r)}")
        except Exception as e:
            failed += len(batch)
            logger.warning(f"[Geo] 批次查询失败: {type(e).__name__}: {e}")
        if i + BATCH_SIZE < len(todo):
            time.sleep(BATCH_INTERVAL)
    return {"total": len(ips), "known": known, "added": added, "failed": failed}


def get_geo(ip: str) -> Optional[dict]:
    _load()
    with _lock:
        return _cache.get(ip)


def timezone_for(ip: str) -> Optional[str]:
    info = get_geo(ip)
    return (info or {}).get("timezone") or None


def country_code_for(ip: str) -> Optional[str]:
    """该 IP 的归属国家码（US/DE/GB…），缓存未命中返回 None。"""
    info = get_geo(ip) or {}
    cc = (info.get("country_code") or "").strip().upper()
    return cc or None


def region_label(ip: str) -> str:
    info = get_geo(ip) or {}
    if not info:
        return ""
    cc = info.get("country_code") or ""
    region = info.get("region_code") or info.get("region") or ""
    return f"{cc}-{region}" if region else cc


def summarize(ips: Iterable[str]) -> Dict[str, int]:
    """按国家统计，便于快速判断池子是否都是美国 IP。"""
    _load()
    out: Dict[str, int] = {}
    for ip in ips:
        info = _cache.get(str(ip).strip())
        key = (info or {}).get("country_code") or "UNKNOWN"
        out[key] = out.get(key, 0) + 1
    return out
