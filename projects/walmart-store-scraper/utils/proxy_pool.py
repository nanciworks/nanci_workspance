"""
IP 代理池管理模块（2026-07-30 新增）
支持从文件加载代理、按策略选取、失败计数与自动剔除。
代理格式（proxies.txt 每行一条）:
    ss://method:password@ip:port      ← Shadowsocks 代理（代码级连接）
    ip:port                           ← HTTP 代理
    ip:port:user:pass                 ← 带认证的 HTTP 代理
    protocol://user:pass@ip:port      ← 标准 URI 格式

IP 冷却机制（参考 walmartBot）：
- 普通失败：默认冷却 30 分钟
- 验证码失败：冷却 2 小时
- "Please try again"：冷却 3 小时
- bot wall 拦截页（纯文案风控页）：冷却 4 小时
- 冷却期满后 IP 可重新使用（不需要重启 SS 进程）
"""
import random
import threading
import time
from pathlib import Path
from typing import Optional, List, Dict, Union

from config.walmart_config import (
    PROXY_POOL_FILE,
    ALL_IPS_FILE,
    PROXY_POOL_FILES,
    PROXY_STRATEGY,
    PROXY_FAIL_THRESHOLD,
    PROXY_ENABLED,
    PROXY_BAN_SECONDS,
    PROXY_BAN_SECONDS_AFTER_CAPTCHA,
    PROXY_BAN_SECONDS_AFTER_TRY_AGAIN,
    PROXY_BAN_SECONDS_AFTER_BOT_WALL,
)
from utils.logger import get_logger
from utils.ss_proxy_manager import SSProxyManager, SSProxyInfo, parse_ss_uri, _rest_filter

logger = get_logger(__name__)


class ProxyInfo:
    """HTTP/SOCKS 代理的健康状态"""

    __slots__ = ("raw", "proxy_dict", "fail_count", "success_count", "last_used", "banned_until")

    def __init__(self, raw: str):
        self.raw: str = raw.strip()
        self.proxy_dict: Dict[str, str] = self._parse(self.raw)
        self.fail_count: int = 0
        self.success_count: int = 0
        self.last_used: float = 0.0
        self.banned_until: float = 0.0

    @staticmethod
    def _parse(line: str) -> Dict[str, str]:
        """解析 HTTP/SOCKS 代理字符串 → Playwright proxy dict"""
        line = line.strip()
        if not line or line.startswith("#"):
            return {}
        if "://" in line:
            proto, rest = line.split("://", 1)
            return {"server": f"{proto}://{rest}"}
        parts = line.split(":")
        if len(parts) == 2:
            return {"server": f"http://{parts[0]}:{parts[1]}"}
        if len(parts) == 4:
            ip, port, user, pwd = parts
            return {
                "server": f"http://{ip}:{port}",
                "username": user,
                "password": pwd,
            }
        return {"server": f"http://{line}"}

    def is_available(self) -> bool:
        return self.banned_until <= time.time() and bool(self.proxy_dict)

    def mark_success(self):
        self.fail_count = 0
        self.success_count += 1
        self.last_used = time.time()

    def mark_fail(self, ban_seconds: Optional[float] = None):
        """
        标记代理失败。
        Args:
            ban_seconds: 冷却时长，None 则使用 PROXY_BAN_SECONDS 默认值
        """
        self.fail_count += 1
        self.last_used = time.time()
        # 区分冷却场景：根据失败原因设置冷却时长
        if ban_seconds is None:
            ban_seconds = PROXY_BAN_SECONDS
        if self.fail_count >= PROXY_FAIL_THRESHOLD:
            # 如果已在冷却中，保留更长的冷却时间
            new_until = time.time() + ban_seconds
            if new_until > self.banned_until:
                self.banned_until = new_until
            logger.warning(
                f"[Proxy] 代理 {self.raw} 连续失败 {self.fail_count} 次，"
                f"冷却至 {self._format_remaining()}"
            )

    def mark_fail_captcha(self):
        """验证码失败：冷却 2 小时（高于默认值）"""
        self.mark_fail(PROXY_BAN_SECONDS_AFTER_CAPTCHA)

    def mark_fail_try_again(self):
        """'Please try again' 提示：冷却 3 小时（高优先级冷却）"""
        self.mark_fail(PROXY_BAN_SECONDS_AFTER_TRY_AGAIN)

    def mark_fail_bot_wall(self):
        """bot wall 拦截页（"hang on you're so close to the season's..."）：冷却 4 小时"""
        self.mark_fail(PROXY_BAN_SECONDS_AFTER_BOT_WALL)

    def _format_remaining(self) -> str:
        """格式化剩余冷却时间"""
        remaining = max(0.0, self.banned_until - time.time())
        if remaining > 3600:
            return f"{remaining / 3600:.1f} 小时后"
        if remaining > 60:
            return f"{remaining / 60:.1f} 分钟后"
        return f"{remaining:.0f} 秒后"

    def status_line(self) -> str:
        """返回当前代理状态单行（用于日志）"""
        remain = self._format_remaining()
        return (
            f"代理={self.raw}  成功={self.success_count}  失败={self.fail_count}  "
            f"冷却={'是' if self.banned_until > time.time() else '否'} ({remain})"
        )

    def to_playwright(self) -> Dict[str, str]:
        return dict(self.proxy_dict)


class ProxyPool:
    """
    线程安全的代理池，统一管理 SS 代理与 HTTP/SOCKS 代理。

    策略:
        - round_robin: 轮询
        - random:     随机
        - on_fail:    按顺序，失败 N 次后切换
    """

    def __init__(self, source: Optional[Path] = None, enabled: bool = PROXY_ENABLED):
        self.enabled = enabled
        self._lock = threading.Lock()
        self._proxies: List[ProxyInfo] = []       # HTTP/SOCKS 代理
        self._ss_uris: List[str] = []             # SS 代理 URI
        self._ss_mgr: Optional[SSProxyManager] = None
        self._index = 0
        if source is None:
            try:
                from config.settings import settings as _s
                wanted = {c.strip().upper() for c in
                          (getattr(_s, "proxy_countries", "US,DE,GB") or "US,DE,GB").split(",")
                          if c.strip()}
            except Exception:
                wanted = {"US", "DE", "GB"}
            packs = [(c, p) for c, p in PROXY_POOL_FILES
                     if c in wanted and p.exists()]
            if packs:
                for code, path in packs:
                    self._load_from_file(path, country=code)
                return
            source = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE
        self._load_from_file(source)

    # ------------------------------------------------------------------ 选取
    def get(self, holder: Optional[str] = None, prefer_ip: Optional[str] = None,
            segment: Optional[str] = None, exclude_ips: Optional[list] = None,
            strategy: Optional[str] = None,
            min_interval_seconds: float = 0.0,
            country: Optional[str] = None) -> Optional[Union[ProxyInfo, SSProxyInfo]]:
        """
        根据策略返回一个可用代理。
        优先返回 SS 代理（若有），否则返回 HTTP/SOCKS 代理。
        holder: 浏览器实例标识（传入时独占租借该 IP）。
        prefer_ip/segment/exclude_ips: 自由选 IP；strategy 覆盖全局策略。
        min_interval_seconds: 同一 IP 两次任务的最小间隔（换 IP 不等待）。
        country: US/DE/GB 指定国家池；None/any 按轮询分配。
        未启用或无代理则返回 None（走直连）。
        """
        if not self.enabled:
            return None

        # 1) 优先用 SS 代理池
        if self._ss_mgr is not None and self._ss_mgr.size() > 0:
            proxy = self._ss_mgr.get_proxy(
                strategy=strategy or PROXY_STRATEGY, holder=holder,
                prefer_ip=prefer_ip, segment=segment, exclude_ips=exclude_ips,
                min_interval_seconds=min_interval_seconds, country=country)
            if proxy is not None:
                return proxy

        # 2) 退回到 HTTP/SOCKS 代理池
        with self._lock:
            available = [p for p in self._proxies if p.is_available()]
            available = _rest_filter(available, time.time(), min_interval_seconds)
            if not available:
                return None
            if PROXY_STRATEGY == "random":
                return random.choice(available)
            for _ in range(len(self._proxies)):
                p = self._proxies[self._index % len(self._proxies)]
                self._index += 1
                if p.is_available():
                    return p
            return random.choice(available)

    def report_success(self, proxy):
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_success(proxy)
        else:
            with self._lock:
                proxy.mark_success()

    def report_fail(self, proxy):
        """普通失败上报"""
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail(proxy)
        else:
            with self._lock:
                proxy.mark_fail()

    def report_fail_captcha(self, proxy):
        """验证码失败：长冷却（2 小时）+ 全局验证码率统计"""
        if proxy is None:
            return
        try:
            from utils.captcha_brake import get_brake
            get_brake().record_captcha()
        except Exception:
            pass
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail_captcha(proxy)
        else:
            with self._lock:
                proxy.mark_fail_captcha()

    def report_fail_try_again(self, proxy):
        """'Please try again' 失败：最长冷却（3 小时）"""
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail_try_again(proxy)
        else:
            with self._lock:
                proxy.mark_fail_try_again()

    def report_fail_bot_wall(self, proxy):
        """bot wall 拦截页失败：专用最长冷却（4 小时）"""
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail_bot_wall(proxy)
        else:
            with self._lock:
                proxy.mark_fail_bot_wall()

    def report_fail_connection(self, proxy):
        """
        连接级失败（SS 服务器不可达：WinError 121/10054、ERR_SOCKS_CONNECTION_FAILED）。
        立即冷却，不等待阈值——避免死代理反复浪费 60s 页面超时。
        """
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail_connection(proxy)
        else:
            with self._lock:
                proxy.mark_fail(PROXY_BAN_SECONDS)

    def report_fail_precheck(self, proxy):
        """TCP 预检失败：4 小时冷却，恢复后排队列末尾"""
        if proxy is None:
            return
        if isinstance(proxy, SSProxyInfo):
            self._ss_mgr.report_fail_precheck(proxy)
        else:
            with self._lock:
                proxy.mark_fail(PROXY_BAN_SECONDS)

    def available_count(self) -> int:
        """返回当前可用代理数量（未在冷却期内）"""
        with self._lock:
            n = sum(1 for p in self._proxies if p.is_available())
        ss_n = self._ss_mgr.available_count() if self._ss_mgr else 0
        return n + ss_n

    # ------------------------------------------------------------------ 租借
    def release_by_holder(self, holder: Optional[str]) -> Optional[str]:
        """释放某个浏览器实例持有的 SS IP（实例关闭/换 IP 时调用）。"""
        if self._ss_mgr is None or not holder:
            return None
        return self._ss_mgr.release_by_holder(holder)

    def earliest_recovery_seconds(self) -> float:
        """最早解封等待秒数（供任务延迟回队使用）；0 表示当前可用。"""
        if self._ss_mgr is not None:
            return self._ss_mgr.earliest_recovery_seconds()
        with self._lock:
            available = [p for p in self._proxies if p.is_available()]
            if available or not self._proxies:
                return 0.0
            return max(1.0, min(p.banned_until for p in self._proxies) - time.time())

    # ------------------------------------------------------------------ 统计
    def size(self) -> int:
        ss_n = self._ss_mgr.size() if self._ss_mgr else 0
        return ss_n + len(self._proxies)

    def add(self, raw: str):
        """添加代理（自动区分 SS 与 HTTP/SOCKS）"""
        raw = raw.strip()
        if raw.startswith("ss://"):
            self._ss_uris.append(raw)
        else:
            info = ProxyInfo(raw)
            if info.proxy_dict:
                with self._lock:
                    self._proxies.append(info)
                logger.info(f"[Proxy] 添加 HTTP/SOCKS 代理: {raw}")

    # ------------------------------------------------------------------ I/O
    def _load_from_file(self, path: Path, country: str = "US"):
        if not path or not path.exists():
            logger.info(f"[Proxy] 代理文件不存在: {path}（将走直连）")
            return
        try:
            new_uris: List[str] = []
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        if line.startswith("ss://"):
                            self._ss_uris.append(line)
                            new_uris.append(line)
                        else:
                            info = ProxyInfo(line)
                            if info.proxy_dict:
                                with self._lock:
                                    self._proxies.append(info)

            # 初始化 SS 代理管理器（按国家归池，供轮询调度）
            if new_uris:
                if self._ss_mgr is None:
                    self._ss_mgr = SSProxyManager.get()
                self._ss_mgr.load_from_uris(new_uris, country=country)

            logger.info(
                f"[Proxy] 加载完成: {country} SS代理={len(new_uris)} "
                f"HTTP/SOCKS代理={len(self._proxies)} from {path}"
            )
        except Exception as e:
            logger.error(f"[Proxy] 读取代理文件失败: {e}")


# ----------------------------------------------------------------- 单例
_singleton: Optional[ProxyPool] = None
_singleton_lock = threading.Lock()


def get_proxy_pool() -> ProxyPool:
    """获取全局唯一的代理池实例"""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = ProxyPool()
        return _singleton
