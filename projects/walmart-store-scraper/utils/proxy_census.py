"""限速代理池普查（主动验证，严格节流）。

策略：默认每段抽 1 个、全池每小时最多 CENSUS_MAX_PER_HOUR 个；
逐个启动 SS 中继 → 请求 https://www.walmart.com/（10s 超时）→
成功 report_success / 失败 report_fail_connection，然后 2~5s 间隔。
禁止并发扫描，避免触发 GFW 对段的阻断。
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from config.settings import settings
from utils.logger import get_logger

logger = get_logger("proxy_census")

_running = threading.Event()
_last_result: dict = {"started_ts": 0, "finished_ts": 0, "tested": 0,
                      "ok": 0, "fail": 0, "running": False}


def census_status() -> dict:
    return dict(_last_result)


def start_census(max_ips: Optional[int] = None, per_segment: int = 1) -> dict:
    if _running.is_set():
        return {"started": False, "reason": "census already running",
                **census_status()}
    limit = int(max_ips or settings.census_max_per_hour)
    limit = max(1, min(limit, int(settings.census_max_per_hour) or 1))
    _running.set()
    _last_result.update({"started_ts": time.time(), "finished_ts": 0,
                         "tested": 0, "ok": 0, "fail": 0, "running": True})
    threading.Thread(target=_run, args=(limit, max(1, per_segment)),
                     daemon=True, name="proxy-census").start()
    return {"started": True, "limit": limit, "per_segment": per_segment}


def _run(limit: int, per_segment: int) -> None:
    from curl_cffi import requests as cr
    from utils.ss_proxy_manager import SSProxyManager

    mgr = SSProxyManager.get()
    infos = [i for i in mgr.infos() if i.banned_until <= time.time()]
    by_seg: dict = {}
    for i in infos:
        seg = ".".join(i.remote_ip.split(".")[:3])
        by_seg.setdefault(seg, []).append(i)
    picks = []
    for seg, lst in by_seg.items():
        lst.sort(key=lambda x: (x.fail_count, x.success_count))
        picks.extend(lst[:per_segment])
    picks = picks[:limit]
    logger.info(f"[Census] 开始：候选 {len(picks)} 个（上限 {limit}/小时）")
    try:
        for info in picks:
            if not _running.is_set():
                break
            if not mgr.ensure_started(info):
                _last_result["fail"] += 1
                continue
            proxy = info.local_proxy
            ok = False
            try:
                from utils.fingerprint import impersonate_for_ip as _imp_for
                r = cr.get("https://www.walmart.com/", impersonate=_imp_for(info.remote_ip),
                           proxies={"http": proxy, "https": proxy}, timeout=10)
                ok = r.status_code == 200
            except Exception:
                ok = False
            if ok:
                mgr.report_success(info)
                _last_result["ok"] += 1
            else:
                mgr.report_fail_connection(info)
                _last_result["fail"] += 1
            _last_result["tested"] += 1
            time.sleep(2.5)
    except Exception as e:
        logger.warning(f"[Census] 异常中止: {type(e).__name__}: {e}")
    finally:
        _running.clear()
        _last_result.update({"running": False, "finished_ts": time.time()})
        logger.info(f"[Census] 完成：tested={_last_result['tested']} "
                    f"ok={_last_result['ok']} fail={_last_result['fail']}")
