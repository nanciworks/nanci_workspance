"""封禁 IP 早期探针。

风控冷却（验证码 2h / bot wall 4h）是保守值，很多 IP 几分钟后其实已恢复。
本探针在冷却期内、封禁满 ``WALMART_COOLDOWN_PROBE_MIN_AGE_SECONDS`` 后，
用一次廉价的首页请求验证；干净则提前解封，失败则保留原冷却（绝不延长）。

安全约束（避免折损 IP）：
- 只探「已封禁且未被租借」的 IP，不碰在用 IP；
- 严格小时预算（``WALMART_COOLDOWN_PROBE_MAX_PER_HOUR``，默认 20）；
- 探测失败不改冷却、不加失败计数；
- 串行执行，两次探测之间留间隔。
"""
from __future__ import annotations

import threading
import time

from config.settings import settings
from utils.logger import get_logger

logger = get_logger("cooldown_prober")

PROBE_URL = "https://www.walmart.com/"
PROBE_GAP_SECONDS = 2.0
_BLOCK_MARKERS = (
    "robot or human", "verify you are human", "captcha",
    "so close to the season", "you're so close", "access denied",
)


class CooldownProber(threading.Thread):
    """每 interval 秒扫一次冷却池，按预算抽检并提前解封。"""

    def __init__(self, stop_event: threading.Event):
        super().__init__(daemon=True, name="cooldown-prober")
        self._stop = stop_event
        self._budget: list[float] = []

    def run(self) -> None:
        interval = max(30.0, float(settings.cooldown_probe_interval_seconds))
        logger.info(
            f"[Probe] 冷却探针启动：间隔 {interval:.0f}s，"
            f"封禁满 {settings.cooldown_probe_min_age_seconds:.0f}s 才探，"
            f"预算 {settings.cooldown_probe_max_per_hour}/h"
        )
        while not self._stop.wait(interval):
            try:
                self._tick()
            except Exception as e:  # 探针永不拖垮 worker
                logger.debug(f"[Probe] tick 异常（忽略）: {e}")

    # ------------------------------------------------------------------
    def _tick(self) -> None:
        from utils.ss_proxy_manager import SSProxyManager

        allowed = int(settings.cooldown_probe_max_per_hour)
        if allowed <= 0:
            return
        now = time.time()
        self._budget = [t for t in self._budget if t > now - 3600]
        remain = allowed - len(self._budget)
        if remain <= 0:
            return

        mgr = SSProxyManager.get()
        candidates = mgr.cooldown_candidates(
            min_age_seconds=float(settings.cooldown_probe_min_age_seconds),
            limit=remain,
        )
        if not candidates:
            return
        logger.info(f"[Probe] 本轮抽检 {len(candidates)} 个冷却 IP")
        for info in candidates:
            if self._stop.is_set():
                break
            self._budget.append(time.time())
            if self._probe(mgr, info):
                mgr.unban(info)
            if self._stop.wait(PROBE_GAP_SECONDS):
                break

    def _probe(self, mgr, info) -> bool:
        """单请求验证：返回 True 表示该 IP 已干净，可提前解封。"""
        try:
            if not mgr.ensure_started(info):
                return False
            from engines.http_engine import _HttpSession

            try:
                from utils.fingerprint import impersonate_for_ip
                imp = impersonate_for_ip(getattr(info, "remote_ip", "") or "")
            except Exception:
                imp = "chrome152"

            server = (info.to_playwright() or {}).get("server") or ""
            sess = _HttpSession(server, impersonate=imp)
            try:
                resp = sess.get(PROBE_URL)
                if resp.status_code != 200:
                    return False
                html = (resp.text or "")[:20000].lower()
                if any(k in html for k in _BLOCK_MARKERS):
                    return False
                return True
            finally:
                sess.close()
        except Exception as e:
            logger.debug(
                f"[Probe] {getattr(info, 'remote_ip', '?')} 探测失败（保留冷却）: {e}")
            return False
