"""
SS 代理管理器（2026-07-30 新增）
基于 pyss_client/ssproxy 包实现代码级 Shadowsocks 代理连接。
- 单例：一个 asyncio 事件循环线程管理所有 SS 客户端实例
- 按需启动：为每个远程 IP 分配本地 SOCKS5 端口
- 提供 Playwright 可用的 socks5://127.0.0.1:port 代理地址
- 失败计数与临时封禁，避免反复使用坏代理
"""
import asyncio
import hashlib
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

from config.walmart_config import (
    BASE_DIR,
    PROXY_FAIL_THRESHOLD,
    PROXY_BAN_SECONDS,
    PROXY_BAN_SECONDS_AFTER_CAPTCHA,
    PROXY_BAN_SECONDS_AFTER_TRY_AGAIN,
    PROXY_BAN_SECONDS_AFTER_BOT_WALL,
    PROXY_BAN_SECONDS_AFTER_PRECHECK,
    PROXY_BAN_SECONDS_AFTER_TUNNEL_CHECK,
)
from utils.logger import get_logger

logger = get_logger("ss_proxy")

# IP 冷却状态持久化文件（绝对路径，不受 CWD / 启动目录影响；测试用 env 隔离）
PROXY_STATE_FILE = Path(os.environ.get(
    "WALMART_PROXY_STATE_FILE", str(BASE_DIR / "data" / "proxy_state.json")))

# 引入 pyss_client 的 ssproxy 包
import sys
_ssproxy_path = str(BASE_DIR / "pyss_client")
if _ssproxy_path not in sys.path:
    sys.path.insert(0, _ssproxy_path)

from ssproxy.client import ShadowsocksLocal  # noqa: E402

# ============================================================================
# 常量
# ============================================================================
LOCAL_HOST = "127.0.0.1"
# 本地 SOCKS5 起始端口。避开 v2rayN/sing-box 常用端口段（10807-10810、7890 等）
# 与本机系统代理监听（如 10808/10813），只占用 20801+ 的非惯例区间。
LOCAL_PORT_START = 20801
BAN_SECONDS = 300.0               # 临时封禁时长（5分钟）


def _rest_filter(cands: list, now: float, min_interval_seconds: float) -> list:
    """只保留「休息够」的候选；全部没休息够时退回原集合（避免饿死 worker）。"""
    if min_interval_seconds <= 0:
        return cands
    rested = [
        i for i in cands
        if not getattr(i, "last_used", 0.0)
        or now - float(getattr(i, "last_used", 0.0)) >= min_interval_seconds
    ]
    return rested or cands

# 健康检查（TCP connect 到远程 SS 服务器）参数
HEALTH_CHECK_TIMEOUT = 5.0        # 单次 TCP 握手超时（秒）
HEALTH_CHECK_TTL = 60.0           # 健康检查结果缓存时长（秒）：近期已验证的代理不重复探测
# 连接级失败（服务器不可达）的立即冷却时长（秒）。不等阈值，避免死服务器浪费 60s 页面超时。
PROXY_BAN_SECONDS_CONNECTION = 600.0


# ============================================================================
# asyncio 事件循环异常处理器：抑制 Windows Proactor 的无害噪声
# ============================================================================
def _ss_loop_exception_handler(loop, context):
    """
    SS 事件循环自定义异常处理器。
    Windows asyncio Proactor 在连接被对端重置时，_ProactorBasePipeTransport._call_connection_lost
    里执行 socket.shutdown(SHUT_RDWR) 会抛 ConnectionResetError(10054)/ConnectionAbortedError，
    属已知无害噪声（连接已关闭再 shutdown）。将其降为 debug，避免以 ERROR 刷屏掩盖真实问题。
    """
    exc = context.get("exception")
    message = context.get("message", "") or ""
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
        logger.debug(
            f"[SSProxy] asyncio 连接重置噪声已忽略: {type(exc).__name__}: {exc} ({message})"
        )
        return
    # 其余异常走默认处理
    loop.default_exception_handler(context)


# ============================================================================
# SS 代理信息
# ============================================================================
def _emit_proxy_event(event: str, info: "SSProxyInfo", **fields):
    """代理生命周期事件（失败/恢复），供 SSE/面板实时展示。"""
    try:
        from utils.event_bus import emit
        emit({"event": event, "ip": info.remote_ip, "port": info.remote_port, **fields})
    except Exception:
        pass


class SSProxyInfo:
    """单个 SS 代理实例的状态"""

    __slots__ = ("remote_ip", "remote_port", "method", "password",
                 "local_port", "local_proxy", "client", "fail_count",
                 "success_count", "banned_until", "started", "first_used_at",
                 "last_used", "country", "use_times")

    def __init__(self, remote_ip: str, remote_port: int, method: str, password: str,
                 local_port: int):
        self.remote_ip: str = remote_ip
        self.remote_port: int = remote_port
        self.method: str = method
        self.password: str = password
        self.local_port: int = local_port
        self.local_proxy: str = f"socks5://{LOCAL_HOST}:{local_port}"
        self.client: Optional[ShadowsocksLocal] = None
        self.fail_count: int = 0
        self.success_count: int = 0
        self.banned_until: float = 0.0
        self.started: bool = False
        self.first_used_at: float = 0.0
        self.last_used: float = 0.0
        self.country: str = ""
        self.use_times: list = []      # 最近使用时间戳（滑动窗口限次）

    def reassign_local_port(self, new_port: int):
        """端口冲突时重新分配本地端口（更新 local_port 和 local_proxy）"""
        self.local_port = new_port
        self.local_proxy = f"socks5://{LOCAL_HOST}:{new_port}"

    def is_available(self) -> bool:
        return self.banned_until <= time.time() and self.started

    def mark_success(self):
        was_unhealthy = self.fail_count > 0
        self.fail_count = 0
        self.success_count += 1
        if was_unhealthy:
            _emit_proxy_event("proxy.recovered", self, success_count=self.success_count)

    def mark_fail(self, ban_seconds: Optional[float] = None):
        """
        标记失败，按失败原因设置不同的冷却时长。
        """
        self.fail_count += 1
        if ban_seconds is None:
            ban_seconds = BAN_SECONDS
        if self.fail_count >= PROXY_FAIL_THRESHOLD:
            new_until = time.time() + ban_seconds
            if new_until > self.banned_until:
                self.banned_until = new_until
            logger.warning(
                f"[SSProxy] {self.remote_ip} 连续失败 {self.fail_count} 次，"
                f"冷却至 {self._format_remaining()}"
            )
            _emit_proxy_event("proxy.banned", self, reason="fail_threshold",
                              seconds=int(ban_seconds))

    def mark_fail_captcha(self):
        """验证码失败：立即冷却 2 小时（不等待 3 次阈值）"""
        self.fail_count += 1
        new_until = time.time() + PROXY_BAN_SECONDS_AFTER_CAPTCHA
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} CAPTCHA 失败，"
            f"冷却至 {self._format_remaining()}"
        )
        _emit_proxy_event("proxy.banned", self, reason="captcha",
                          seconds=int(PROXY_BAN_SECONDS_AFTER_CAPTCHA))

    def mark_fail_try_again(self):
        """Please try again：立即冷却 3 小时（不等待 3 次阈值）"""
        self.fail_count += 1
        new_until = time.time() + PROXY_BAN_SECONDS_AFTER_TRY_AGAIN
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} 'Please try again' 失败，"
            f"冷却至 {self._format_remaining()}"
        )
        _emit_proxy_event("proxy.banned", self, reason="try_again",
                          seconds=int(PROXY_BAN_SECONDS_AFTER_TRY_AGAIN))

    def mark_fail_bot_wall(self):
        """bot wall 拦截页（"hang on you're so close to the season's..."）：立即冷却 4 小时（不等待阈值）"""
        self.fail_count += 1
        new_until = time.time() + PROXY_BAN_SECONDS_AFTER_BOT_WALL
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} bot wall 拦截，"
            f"冷却至 {self._format_remaining()}"
        )
        _emit_proxy_event("proxy.banned", self, reason="bot_wall",
                          seconds=int(PROXY_BAN_SECONDS_AFTER_BOT_WALL))

    def mark_fail_connection(self, ban_seconds: float = PROXY_BAN_SECONDS_CONNECTION):
        """
        连接级失败（SS 服务器不可达：WinError 121 超时 / 10054 重置等）。
        立即冷却，不等待 PROXY_FAIL_THRESHOLD 阈值——死服务器多浪费一次就要多等 60s 页面超时。
        """
        self.fail_count += 1
        new_until = time.time() + ban_seconds
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} 连接不可达，立即冷却 "
            f"{ban_seconds / 60:.0f} 分钟（至 {self._format_remaining()}）"
        )
        _emit_proxy_event("proxy.banned", self, reason="connection",
                          seconds=int(ban_seconds))

    def mark_fail_precheck(self, ban_seconds: float = PROXY_BAN_SECONDS_AFTER_PRECHECK):
        """
        TCP 预检失败（SS 服务器 TCP 不可达）：4 小时冷却。
        fail_count 累加使该 IP 恢复后排在队列末尾（get_proxy 优先选 fail_count 低的）。
        """
        self.fail_count += 1
        new_until = time.time() + ban_seconds
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} TCP 预检失败，冷却 "
            f"{ban_seconds / 3600:.1f} 小时（至 {self._format_remaining()}），"
            f"恢复后排队列末尾"
        )
        _emit_proxy_event("proxy.banned", self, reason="precheck",
                          seconds=int(ban_seconds))

    def mark_fail_tunnel(self, ban_seconds: float = PROXY_BAN_SECONDS_AFTER_TUNNEL_CHECK):
        """
        Google 443 连通性校验失败（TCP 通但隧道不可用/节点被限）：
        默认 30 分钟冷却（比 TCP 预检短：可能是临时抖动）。
        """
        self.fail_count += 1
        new_until = time.time() + ban_seconds
        if new_until > self.banned_until:
            self.banned_until = new_until
        logger.warning(
            f"[SSProxy] {self.remote_ip} Google 443 校验失败，冷却 "
            f"{ban_seconds / 60:.0f} 分钟（至 {self._format_remaining()}）"
        )
        _emit_proxy_event("proxy.banned", self, reason="tunnel",
                          seconds=int(ban_seconds))

    def _format_remaining(self) -> str:
        remaining = max(0.0, self.banned_until - time.time())
        if remaining > 3600:
            return f"{remaining / 3600:.1f} 小时后"
        if remaining > 60:
            return f"{remaining / 60:.1f} 分钟后"
        return f"{remaining:.0f} 秒后"

    def status_line(self) -> str:
        remain = self._format_remaining()
        first = time.strftime("%m-%d %H:%M", time.localtime(self.first_used_at)) if self.first_used_at else "未使用"
        return (
            f"SS代理 {self.remote_ip}:{self.remote_port} → 本地 {self.local_proxy}  "
            f"成功={self.success_count}  失败={self.fail_count}  "
            f"冷却={'是' if self.banned_until > time.time() else '否'} ({remain})  "
            f"首次使用={first}"
        )

    def to_playwright(self) -> Dict[str, str]:
        """返回 Playwright proxy 配置"""
        return {"server": self.local_proxy}


# ============================================================================
# 端口检测工具
# ============================================================================
def _is_port_available(port: int, host: str = LOCAL_HOST) -> bool:
    """
    检测本地 TCP 端口是否可用（未被占用）。
    Windows 上之前的 SS 客户端可能没完全释放，或残留监听导致 10048。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.bind((host, port))
            return True
    except OSError:
        return False


def _find_available_port(start_port: int, max_tries: int = 2000, step: int = 1) -> Optional[int]:
    """
    从 start_port 开始找第一个可用的端口。
    默认向上搜索最多 2000 个（支持 900 个代理+残留端口占用）。
    """
    for offset in range(max_tries):
        port = start_port + offset * step
        if _is_port_available(port):
            return port
    return None


# 并发启动中继时，多个线程可能同时"发现"同一个空闲端口（TOCTOU）。
# 用单调游标分配候选端口，保证同一进程内不会重复分配。
_port_cursor = LOCAL_PORT_START
_port_alloc_lock = threading.Lock()


def _alloc_port() -> Optional[int]:
    global _port_cursor
    with _port_alloc_lock:
        for _ in range(4000):
            port = _port_cursor
            _port_cursor = (_port_cursor + 1
                            if _port_cursor < LOCAL_PORT_START + 5000
                            else LOCAL_PORT_START)
            if _is_port_available(port):
                return port
    return None


# ============================================================================
# 解析 ss:// URI
# ============================================================================
def parse_ss_uri(uri: str) -> Optional[Tuple[str, int, str, str]]:
    """
    解析 ss://method:password@ip:port
    返回 (ip, port, method, password) 或 None
    """
    uri = uri.strip()
    if not uri.startswith("ss://"):
        return None
    rest = uri[5:]
    # method:password@ip:port
    if "@" not in rest:
        return None
    cred_part, host_part = rest.rsplit("@", 1)
    if ":" not in cred_part or ":" not in host_part:
        return None
    method, password = cred_part.split(":", 1)
    password = unquote(password)
    ip, port_str = host_part.split(":", 1)
    try:
        port = int(port_str)
    except ValueError:
        return None
    return ip.strip(), port, method.strip(), password.strip()


# ============================================================================
# SS 代理管理器（单例）
# ============================================================================
class SSProxyManager:
    """
    单例 SS 代理管理器。
    - 一个 asyncio 事件循环线程，管理所有 ShadowsocksLocal 实例
    - 按需启动：首次请求某代理时才启动本地 SOCKS5
    """

    _instance: Optional["SSProxyManager"] = None
    _lock = threading.Lock()

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._infos: List[SSProxyInfo] = []
        self._ip_index: Dict[str, SSProxyInfo] = {}
        self._rr_index = 0
        self._country_rr = 0          # 国家轮询游标
        self._started = False
        self._pool_lock = threading.Lock()
        # ip → 最近一次健康检查成功的时间戳（用于 HEALTH_CHECK_TTL 缓存）
        self._last_health_ok: Dict[str, float] = {}
        # IP 租借：ip → holder（通常是浏览器实例 ID），同一 IP 同时只供一个实例使用
        self._leases: Dict[str, str] = {}
        # 多机分布式租约（Redis SET NX PX；WALMART_DISTRIBUTED_LEASES=1 且队列后端 redis）
        self._redis = None
        self._redis_checked = False
        # 分段熔断：段 → 连续失败计数 / 禁用截止
        self._seg_fail: Dict[str, int] = {}
        self._seg_banned: Dict[str, float] = {}
        # 验证码按段滑动窗口：段 → 最近验证码时间戳列表
        self._seg_captcha: Dict[str, List[float]] = {}

    @classmethod
    def get(cls) -> "SSProxyManager":
        with cls._lock:
            if cls._instance is None:
                cls._instance = SSProxyManager()
            return cls._instance

    # ------------------------------------------------------------------ 初始化
    def load_from_uris(self, uris: List[str], country: str = "US"):
        """
        从 ss:// URI 列表加载代理（不立即启动，不预分配本地端口）。
        本地端口在首次使用时按需分配，彻底避免端口耗尽问题，支持全部 IP。
        country: 池归属（US/DE/GB），用于按国家轮询与地区 persona。
        """
        with self._pool_lock:
            for uri in uris:
                parsed = parse_ss_uri(uri)
                if parsed is None:
                    continue
                ip, port, method, password = parsed
                if ip in self._ip_index:
                    continue
                info = SSProxyInfo(ip, port, method, password, local_port=0)
                info.country = (country or "US").strip().upper()
                self._infos.append(info)
                self._ip_index[ip] = info
        logger.info(f"[SSProxy] 已加载 {len(self._infos)} 个 SS 代理（待按需启动）")
        # 加载持久化的冷却状态（不受项目重启影响）
        self._load_state()

    # ------------------------------------------------------------------ 状态持久化
    def _save_state(self):
        """将所有代理的冷却状态保存到 JSON 文件（不受项目重启影响）"""
        try:
            PROXY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            state = {}
            with self._pool_lock:
                for info in self._infos:
                    state[info.remote_ip] = {
                        "banned_until": info.banned_until,
                        "fail_count": info.fail_count,
                        "success_count": info.success_count,
                        "first_used_at": info.first_used_at,
                        "last_used": info.last_used,
                    }
            tmp = PROXY_STATE_FILE.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(str(tmp), str(PROXY_STATE_FILE))
        except Exception as e:
            logger.debug(f"[SSProxy] 状态保存失败: {e}")

    def _load_state(self):
        """从 JSON 文件恢复代理冷却状态"""
        try:
            if not PROXY_STATE_FILE.exists():
                return
            with open(PROXY_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            restored = 0
            with self._pool_lock:
                for info in self._infos:
                    if info.remote_ip in state:
                        s = state[info.remote_ip]
                        info.banned_until = s.get("banned_until", 0.0)
                        info.fail_count = s.get("fail_count", 0)
                        info.success_count = s.get("success_count", 0)
                        info.first_used_at = s.get("first_used_at", 0.0)
                        info.last_used = s.get("last_used", 0.0)
                        if info.banned_until > time.time():
                            restored += 1
            if restored > 0:
                logger.info(f"[SSProxy] 恢复 {restored} 个代理的冷却状态（仍在冷却中）")
        except Exception as e:
            logger.debug(f"[SSProxy] 状态加载失败: {e}")

    def _ensure_loop(self):
        """确保事件循环线程已启动"""
        if self._started:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="ss-loop")
        self._thread.start()
        self._started = True
        # 等待事件循环就绪
        while self._loop is None:
            time.sleep(0.01)

    def _run_loop(self):
        """事件循环线程入口"""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        # 安装自定义异常处理器：抑制 Windows Proactor 连接重置噪声（WinError 10054 等）
        self._loop.set_exception_handler(_ss_loop_exception_handler)
        logger.info("[SSProxy] asyncio 事件循环已启动")
        self._loop.run_forever()

    # ------------------------------------------------------------------ 选取
    def get_proxy(self, strategy: str = "on_fail", health_check: bool = False,
                  holder: Optional[str] = None, prefer_ip: Optional[str] = None,
                  segment: Optional[str] = None,
                  exclude_ips: Optional[list] = None,
                  min_interval_seconds: float = 0.0,
                  country: Optional[str] = None) -> Optional[SSProxyInfo]:
        """
        获取一个可用的 SS 代理。
        策略: round_robin / random / on_fail / score

        holder: 租借者标识（浏览器实例 ID）。传入时：
          - 先释放该 holder 之前持有的 IP（一个实例同时只用一个 IP）
          - 返回的 IP 记为 holder 独占租借，其他实例不会选中它
          - 全部 IP 冷却/被他人租走时返回 None（绝不共享同一 IP）
        prefer_ip / segment / exclude_ips: 自由选 IP（钉住 / 段偏好 / 排除）。
        min_interval_seconds: 同一 IP 两次任务的最小间隔（换 IP 不等待）。
        country: US/DE/GB 指定池；None/any 走轮询分配。
        分段熔断：某段连续失败超阈值时整段短暂禁用（避免坏段反复浪费任务）。
        """
        if not self._infos:
            return None

        self._ensure_loop()

        if holder:
            self.release_by_holder(holder)

        with self._pool_lock:
            now = time.time()
            chosen = None
            skipped: set = set()
            exclude = set(exclude_ips or ())
            # L3 冻结 persona：冻结期内不再选中（与熔断组合排除同链路）
            try:
                from utils.ladder import persona_frozen as _pf
                _frozen = {i.remote_ip for i in self._infos if _pf(i.remote_ip)}
                if _frozen:
                    exclude = set(exclude) | _frozen
            except Exception:
                pass
            base = [
                i for i in self._infos
                if i.banned_until <= now
                and self._leases.get(i.remote_ip) in (None, holder)
                and i.remote_ip not in exclude
                and (not segment or self._seg(i.remote_ip) == segment)
                and self._seg_banned.get(self._seg(i.remote_ip), 0) <= now
            ]
            if prefer_ip:
                base = [i for i in base if i.remote_ip == prefer_ip]
            # 国家轮询：显式 country 优先；否则按 rotation 游标逐国切换
            # （对所有策略生效：random=国别内随机，round_robin=国别内轮询，score=国别内择优）
            want = (country or "").strip().upper()
            if want and want not in ("ANY", "ALL"):
                by_country = [i for i in base if (i.country or "") == want]
                if by_country:
                    base = by_country
            else:
                rot = self._rotation()
                if len(rot) > 1:
                    pick = rot[self._country_rr % len(rot)]
                    self._country_rr = (self._country_rr + 1) % len(rot)
                    by_country = [i for i in base
                                  if (i.country or "") == pick]
                    if by_country:
                        base = by_country
            # 同一 IP 的休息间隔（含抖动）：有休息够的候选时优先它们，换 IP 不等待
            rested = [i for i in base if self._rest_ok(i, now, min_interval_seconds)]
            if rested:
                base = rested
            # 每 IP 滑动窗口限次（窗口内任务数达上限则本 IP 暂不可用）
            rate_ok = [i for i in base if self._rate_ok(i, now)]
            if rate_ok:
                base = rate_ok
            for _ in range(8):
                available = [i for i in base if i.remote_ip not in skipped]
                if not available:
                    # 全部冷却/在租：返回最快解封的（仅当无租借冲突）
                    contenders = [
                        i for i in self._infos
                        if self._leases.get(i.remote_ip) in (None, holder)
                        and i.remote_ip not in skipped
                        and i.remote_ip not in exclude
                        and (not segment or self._seg(i.remote_ip) == segment)
                        and (not prefer_ip or i.remote_ip == prefer_ip)
                    ]
                    if contenders:
                        logger.warning(
                            f"[SSProxy] 无可用代理（{len(self._infos)} 个冷却/在租中），"
                            "选择最快解封的"
                        )
                        chosen = sorted(contenders, key=lambda x: x.banned_until)[0]
                elif strategy == "score":
                    chosen = max(available, key=lambda i: self._score(i))
                elif strategy == "random":
                    import random
                    # 优先"新鲜"IP（从未使用过）
                    fresh = [i for i in available
                             if i.success_count == 0 and i.fail_count == 0]
                    if fresh:
                        chosen = random.choice(fresh)
                        logger.debug(f"[SSProxy] 选择新鲜IP（剩余 {len(fresh)} 个未使用）")
                    else:
                        # 无新鲜 IP：按 fail_count 升序选（失败多的排末尾）
                        chosen = sorted(
                            available, key=lambda x: (x.fail_count, -x.success_count))[0]
                else:  # round_robin / on_fail
                    start = self._rr_index
                    self._rr_index = (self._rr_index + 1) % len(self._infos)
                    available_ids = set(id(i) for i in available)
                    ordered = [
                        self._infos[(start + k) % len(self._infos)]
                        for k in range(len(self._infos))
                        if id(self._infos[(start + k) % len(self._infos)]) in available_ids
                    ]
                    chosen = ordered[0] if ordered else available[0]

                if chosen is None:
                    break
                # 多机分布式租约：被其他机器占用则跳过该 IP 重选
                if not holder or self._redis_acquire(chosen.remote_ip, holder):
                    break
                skipped.add(chosen.remote_ip)
                chosen = None

            # 登记本机租借
            if chosen is not None and holder:
                self._leases[chosen.remote_ip] = holder

        # 按需启动
        if chosen is not None and not chosen.started:
            # LRU 清理：关闭长时间不用的本地中继，避免端口/内存累积
            self._cleanup_idle_clients()
            # 按需分配本地端口（加载时不预分配，首次使用时分配）
            if chosen.local_port == 0:
                new_port = _alloc_port()
                if new_port is None:
                    logger.error(f"[SSProxy] 无可用本地端口，跳过 {chosen.remote_ip}")
                    return None
                chosen.reassign_local_port(new_port)
                logger.info(f"[SSProxy] 为 {chosen.remote_ip} 分配本地端口 {new_port}")
            self._start_instance(chosen)
            # 记录首次使用时间
            if chosen.first_used_at == 0.0:
                chosen.first_used_at = time.time()
                self._save_state()
        if chosen is not None:
            now2 = time.time()
            chosen.last_used = now2
            try:
                from config.settings import settings as _s
                _win = float(getattr(_s, "ip_rate_window_seconds", 0.0) or 0.0)
            except Exception:
                _win = 0.0
            kept = [t for t in (getattr(chosen, "use_times", None) or [])
                    if not _win or now2 - t <= _win]
            kept.append(now2)
            chosen.use_times = kept

        return chosen

    # ------------------------------------------------------------------ 调度辅助
    def _rotation(self) -> List[str]:
        """国家轮询顺序（只保留池中存在的国家；重复项即权重）。"""
        try:
            from config.settings import settings as _s
            raw = getattr(_s, "country_rotation", "") or ""
        except Exception:
            raw = ""
        order = [c.strip().upper() for c in raw.split(",") if c.strip()]
        present = {i.country for i in self._infos if i.country}
        seq = [c for c in order if c in present]
        return seq or sorted(present)

    def _rest_ok(self, info: SSProxyInfo, now: float,
                 min_interval_seconds: float) -> bool:
        """同一 IP 两次任务间隔：基准 + 确定性抖动（0~jitter_ratio）。"""
        if min_interval_seconds <= 0:
            return True
        last = float(getattr(info, "last_used", 0.0) or 0.0)
        if last <= 0:
            return True
        try:
            from config.settings import settings as _s
            ratio = float(getattr(_s, "ip_reuse_jitter_ratio", 0.0) or 0.0)
        except Exception:
            ratio = 0.0
        h = hashlib.md5(f"{info.remote_ip}:{int(last)}".encode()).digest()
        factor = 1.0 + ratio * (int.from_bytes(h[:4], "big") / 0xFFFFFFFF)
        return now - last >= min_interval_seconds * factor

    def _rate_ok(self, info: SSProxyInfo, now: float) -> bool:
        """滑动窗口限次：窗口内任务数达到上限则本 IP 暂不可用。"""
        try:
            from config.settings import settings as _s
            win = float(getattr(_s, "ip_rate_window_seconds", 0.0) or 0.0)
            cap = int(getattr(_s, "ip_rate_max_tasks", 0) or 0)
        except Exception:
            return True
        if win <= 0 or cap <= 0:
            return True
        times = getattr(info, "use_times", None) or []
        kept = [t for t in times if now - t <= win]
        if len(kept) != len(times):
            info.use_times = kept
        return len(kept) < cap

    # ------------------------------------------------------------------ 租借
    def is_leased_to(self, info: Optional[SSProxyInfo], holder: Optional[str]) -> bool:
        """该 IP 是否由 holder 持有（holder=None 时只要没被别人租走即视为可用）。

        启用分布式租约时还会校验 Redis（必要时续租），保证多机不撞同一 IP。
        """
        if info is None:
            return False
        with self._pool_lock:
            owner = self._leases.get(info.remote_ip)
        if holder is None:
            return owner is None and self.is_leased_to_remote(info, None)
        if owner != holder:
            return False
        return self.is_leased_to_remote(info, holder)

    def leased_proxy_for(self, holder: Optional[str]) -> Optional[SSProxyInfo]:
        """返回 holder 当前租借的代理（供粘滞复用）；没有则 None。"""
        if not holder:
            return None
        with self._pool_lock:
            for info in self._infos:
                if self._leases.get(info.remote_ip) == holder:
                    return info
        return None

    def release_by_holder(self, holder: Optional[str]) -> Optional[str]:
        """释放 holder 持有的 IP（含分布式租约），返回被释放的 IP（无则 None）。"""
        if not holder:
            return None
        released_ips: List[str] = []
        with self._pool_lock:
            for ip, owner in list(self._leases.items()):
                if owner == holder:
                    self._leases.pop(ip, None)
                    released_ips.append(ip)
        for ip in released_ips:
            self._redis_release(ip, holder)
        if released_ips:
            logger.debug(f"[SSProxy] 释放租借 {released_ips} (holder={holder})")
        return released_ips[0] if released_ips else None

    def lease_count(self) -> int:
        with self._pool_lock:
            return len(self._leases)

    # ------------------------------------------------------------------ 分布式租约
    @property
    def distributed_enabled(self) -> bool:
        try:
            from config.settings import settings
            return bool(settings.distributed_leases) and \
                settings.queue_backend == "redis"
        except Exception:
            return False

    def _redis_lease_client(self):
        """懒加载 Redis 租约客户端；不可用返回 None（回退本机租约）。"""
        if not self.distributed_enabled:
            return None
        if self._redis_checked:
            return self._redis
        self._redis_checked = True
        try:
            import redis
            from config.settings import settings
            client = redis.Redis.from_url(
                settings.redis_url, decode_responses=True,
                socket_timeout=2, socket_connect_timeout=2,
            )
            client.ping()
            self._redis = client
            logger.info("[SSProxy] 分布式 IP 租约已启用")
        except Exception as e:
            logger.warning(f"[SSProxy] 分布式租约不可用，回退本机租约: {e}")
            self._redis = None
        return self._redis

    def _lease_ttl_ms(self) -> int:
        from config.settings import settings
        ttl = max(300.0, float(settings.sticky_ttl_seconds) + 120.0)
        return int(ttl * 1000)

    @staticmethod
    def _lease_key(ip: str) -> str:
        return f"wmt:iplease:{ip}"

    def _redis_owner(self, ip: str) -> Optional[str]:
        client = self._redis_lease_client()
        if client is None:
            return None
        try:
            return client.get(self._lease_key(ip))
        except Exception:
            return None

    def _redis_acquire(self, ip: str, holder: str) -> bool:
        """获取/续租分布式 IP 租约。Redis 不可用时按本机租约放行。"""
        client = self._redis_lease_client()
        if client is None:
            return True
        key = self._lease_key(ip)
        ttl = self._lease_ttl_ms()
        try:
            if client.set(key, holder, nx=True, px=ttl):
                return True
            owner = client.get(key)
            if owner == holder:
                client.pexpire(key, ttl)
                return True
            return False
        except Exception as e:
            logger.warning(f"[SSProxy] 分布式租约获取失败（放行本机）: {e}")
            return True

    def _redis_release(self, ip: str, holder: Optional[str]) -> None:
        client = self._redis_lease_client()
        if client is None or not holder:
            return
        key = self._lease_key(ip)
        try:
            if client.get(key) == holder:
                client.delete(key)
        except Exception:
            pass

    def is_leased_to_remote(self, info: Optional["SSProxyInfo"],
                            holder: Optional[str]) -> bool:
        """分布式租约视角：该 IP 是否可由 holder 使用（必要时续租）。"""
        if info is None:
            return False
        if not self.distributed_enabled:
            return True
        if not holder:
            return self._redis_owner(info.remote_ip) is None
        return self._redis_acquire(info.remote_ip, holder)

    def earliest_recovery_seconds(self) -> float:
        """最早解封的 IP 还要等多少秒（全部可用/在租时返回 0）。"""
        now = time.time()
        with self._pool_lock:
            available = [
                i for i in self._infos
                if i.banned_until <= now and self._leases.get(i.remote_ip) is None
            ]
            if available:
                return 0.0
            if not self._infos:
                return 0.0
            return max(1.0, min(i.banned_until for i in self._infos) - now)

    # ------------------------------------------------------------------ 休息间隔 / 冷却探针
    def mark_used(self, info: Optional[SSProxyInfo]) -> None:
        """记录 IP 本次使用结束时间（供「同一 IP 最小复用间隔」判定）。"""
        if info is not None:
            info.last_used = time.time()

    def cooldown_candidates(self, min_age_seconds: float = 900.0,
                            limit: int = 5) -> List[SSProxyInfo]:
        """冷却中、未被租借、且封禁已满 min_age 的 IP（按最早解封排序）。"""
        now = time.time()
        with self._pool_lock:
            rows = [
                i for i in self._infos
                if i.banned_until > now
                and self._leases.get(i.remote_ip) is None
                and (now - float(i.last_used or 0.0)) >= min_age_seconds
            ]
        rows.sort(key=lambda i: i.banned_until)
        return rows[:max(0, int(limit))]

    def unban(self, info: Optional[SSProxyInfo]) -> None:
        """探针通过：清冷却（保留失败/成功统计，供评分参考）。"""
        if info is None:
            return
        with self._pool_lock:
            info.banned_until = 0.0
        self._save_state()
        _emit_proxy_event("proxy.recovered", info, reason="probe_clean")
        logger.info(f"[SSProxy] 探针通过，提前解封 {info.remote_ip}")

    MAX_ACTIVE_CLIENTS = 8        # 同时保留的本地中继上限（可被 WALMART_SS_MAX_RELAYS 覆盖）
    IDLE_CLIENT_SECONDS = 600.0   # 空闲超过 10 分钟的本地中继关闭

    def _cleanup_idle_clients(self):
        """LRU 关闭空闲中继：超出 MAX_ACTIVE_CLIENTS 或空闲超时的实例。"""
        from config.settings import settings
        max_clients = max(1, int(settings.ss_max_relays))
        now = time.time()
        with self._pool_lock:
            started = [i for i in self._infos if i.started and i.client is not None]
        if not started:
            return
        # 空闲超时优先关闭
        to_close = [i for i in started if i.last_used and now - i.last_used > self.IDLE_CLIENT_SECONDS]
        # 仍超出上限：按最久未使用关闭
        remaining = [i for i in started if i not in to_close]
        if len(remaining) > max_clients:
            remaining.sort(key=lambda x: x.last_used or x.first_used_at)
            to_close += remaining[: len(remaining) - max_clients]
        for info in to_close:
            try:
                asyncio.run_coroutine_threadsafe(
                    info.client.close(), self._loop
                ).result(timeout=3.0)
            except Exception:
                pass
            info.client = None
            info.started = False
            logger.info(
                f"[SSProxy] 关闭空闲中继 {info.remote_ip}（本地端口 {info.local_port} 释放）"
            )

    def health_check(self, info: SSProxyInfo) -> bool:
        """公开入口：对单个选中代理做一次 TCP 预检（仅在选中后调用，不主动扫描全池）。"""
        return self._run_health_check(info)

    def _run_health_check(self, info: SSProxyInfo) -> bool:
        """在事件循环线程中同步执行一次 TCP 健康检查。"""
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._async_health_check(info), self._loop
            )
            return bool(future.result(timeout=HEALTH_CHECK_TIMEOUT + 2.0))
        except Exception as e:
            logger.warning(f"[SSProxy] 健康检查调度异常 {info.remote_ip}: {e}")
            return False

    async def _async_health_check(self, info: SSProxyInfo) -> bool:
        """
        TCP 连接预检：直接连远程 SS 服务器端口，验证可达性。
        这是检测 WinError 121（信号灯超时）/ 10054（连接重置）最快的方式，
        远比让 Chrome 跑 60s 页面超时高效。
        """
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(info.remote_ip, info.remote_port),
                timeout=HEALTH_CHECK_TIMEOUT,
            )
            # 握手成功即可，立即关闭
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except asyncio.TimeoutError:
            logger.warning(
                f"[SSProxy] 健康检查超时 {info.remote_ip}:{info.remote_port} "
                f"(>{HEALTH_CHECK_TIMEOUT:.0f}s)"
            )
            return False
        except OSError as e:
            logger.warning(
                f"[SSProxy] 健康检查失败 {info.remote_ip}:{info.remote_port}: {e}"
            )
            return False

    def _start_instance(self, info: SSProxyInfo):
        """在事件循环线程中启动 SS 客户端"""
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._async_start(info), self._loop
            )
            ok = future.result(timeout=10.0)
            if ok:
                logger.debug(
                    f"[SSProxy] 启动成功: {LOCAL_HOST}:{info.local_port} "
                    f"→ {info.remote_ip}:{info.remote_port}"
                )
            else:
                logger.error(f"[SSProxy] 启动失败: {info.remote_ip}")
        except Exception as e:
            logger.error(f"[SSProxy] 启动异常 {info.remote_ip}: {e}")
            info.mark_fail()

    async def _async_start(self, info: SSProxyInfo) -> bool:
        """
        异步启动 SS 客户端（绑定本地 SOCKS5 监听）。
        修复端口冲突：如果绑定失败，自动找下一个可用端口重试 3 次。
        """
        last_exc = None
        for attempt in range(3):
            try:
                # 启动前先检测端口（捕获 Windows 10048 残留占用）
                if not _is_port_available(info.local_port):
                    new_port = _find_available_port(info.local_port + 1)
                    if new_port is None:
                        logger.warning(
                            f"[SSProxy] {info.remote_ip} 本地端口 {info.local_port} 被占，"
                            f"且找不到可用端口，尝试 {attempt + 1}/3"
                        )
                        await asyncio.sleep(1.0 + attempt)
                        continue
                    logger.warning(
                        f"[SSProxy] {info.remote_ip} 本地端口 {info.local_port} 被占，"
                        f"切换到 {new_port}（尝试 {attempt + 1}/3）"
                    )
                    info.reassign_local_port(new_port)

                client = ShadowsocksLocal(
                    server_host=info.remote_ip,
                    server_port=info.remote_port,
                    password=info.password,
                    local_host=LOCAL_HOST,
                    local_port=info.local_port,
                )
                await client.start()
                info.client = client
                info.started = True
                asyncio.ensure_future(client.serve_forever())
                return True
            except Exception as e:
                last_exc = e
                err_txt = str(e).lower()
                # 端口占用类错误 → 换端口重试
                if any(k in err_txt for k in ("10048", "address already in use", "winerror 10048")):
                    new_port = _find_available_port(info.local_port + 1)
                    if new_port:
                        logger.warning(
                            f"[SSProxy] {info.remote_ip} 端口冲突(10048)，"
                            f"{info.local_port}→{new_port}，重试 {attempt + 1}/3"
                        )
                        info.reassign_local_port(new_port)
                        await asyncio.sleep(0.5)
                        continue
                logger.error(f"[SSProxy] {info.remote_ip} 异步启动失败(尝试{attempt + 1}/3): {e}")
                await asyncio.sleep(0.8)
        # 全部尝试失败：标记冷却
        if last_exc:
            logger.error(f"[SSProxy] {info.remote_ip} 启动最终失败: {last_exc}")
        info.mark_fail_connection()
        return False

    # ------------------------------------------------------------------ 反馈
    def report_success(self, info: Optional[SSProxyInfo]):
        if info is None:
            return
        info.mark_success()
        self._note_success(info.remote_ip)
        self._save_state()

    def report_fail(self, info: Optional[SSProxyInfo]):
        if info is None:
            return
        info.mark_fail()
        self._note_fail(info.remote_ip)
        self._save_state()

    def report_fail_captcha(self, info: Optional[SSProxyInfo]):
        """标记代理因 CAPTCHA 失败（2 小时冷却）"""
        if info is None:
            return
        info.mark_fail_captcha()
        self._note_fail(info.remote_ip)
        self._note_seg_captcha(info.remote_ip)
        self._save_state()

    def report_fail_try_again(self, info: Optional[SSProxyInfo]):
        """标记代理因 'Please try again' 失败（3 小时冷却）"""
        if info is None:
            return
        info.mark_fail_try_again()
        self._note_fail(info.remote_ip)
        self._save_state()

    def report_fail_bot_wall(self, info: Optional[SSProxyInfo]):
        """标记代理因 bot wall 拦截页失败（4 小时冷却）"""
        if info is None:
            return
        info.mark_fail_bot_wall()
        self._note_fail(info.remote_ip)
        self._save_state()

    def report_fail_connection(self, info: Optional[SSProxyInfo]):
        """
        标记代理因连接级失败（SS 服务器不可达：WinError 121/10054、ERR_SOCKS_CONNECTION_FAILED）。
        立即冷却 10 分钟，不等待阈值。
        """
        if info is None:
            return
        info.mark_fail_connection()
        self._note_fail(info.remote_ip)
        self._save_state()

    def report_fail_precheck(self, info: Optional[SSProxyInfo]):
        """标记代理因 TCP 预检失败（4 小时冷却，恢复后排队列末尾）"""
        if info is None:
            return
        info.mark_fail_precheck()
        self._note_fail(info.remote_ip)
        self._save_state()

    # ------------------------------------------------------------------ 评分 / 分段熔断
    @staticmethod
    def _seg(ip: str) -> str:
        return ".".join((ip or "").split(".")[:3])

    def _score(self, info: SSProxyInfo) -> float:
        total = info.success_count + info.fail_count
        rate = (info.success_count / total) if total else 0.5
        return rate * 100.0 - info.fail_count * 2.0 + (5.0 if total == 0 else 0.0)

    def score(self, ip: str) -> Optional[float]:
        info = self._ip_index.get(ip)
        return self._score(info) if info else None

    def scores(self) -> List[dict]:
        now = time.time()
        with self._pool_lock:
            rows = [{
                "ip": i.remote_ip,
                "segment": self._seg(i.remote_ip),
                "score": round(self._score(i), 2),
                "success": i.success_count,
                "fail": i.fail_count,
                "available": i.banned_until <= now,
                "cooldown_remaining": round(max(0.0, i.banned_until - now)),
                "segment_breaker": self._seg_banned.get(self._seg(i.remote_ip), 0) > now,
            } for i in self._infos]
        return sorted(rows, key=lambda r: -r["score"])

    def _note_fail(self, ip: str) -> None:
        from config.settings import settings
        seg = self._seg(ip)
        with self._pool_lock:
            self._seg_fail[seg] = self._seg_fail.get(seg, 0) + 1
            if self._seg_fail[seg] >= settings.segment_breaker_threshold:
                self._seg_banned[seg] = time.time() + settings.segment_breaker_seconds
                self._seg_fail[seg] = 0
                logger.warning(f"[SSProxy] 段 {seg} 连续失败触发熔断 "
                               f"{settings.segment_breaker_seconds:.0f}s")
                _emit_proxy_event("proxy.segment_breaker", self._ip_index.get(ip),
                                  segment=seg)

    def _note_success(self, ip: str) -> None:
        seg = self._seg(ip)
        with self._pool_lock:
            self._seg_fail[seg] = 0

    def _note_seg_captcha(self, ip: str) -> None:
        """验证码按段滑动窗口：窗口内累计 N 次 → 整段隔离。

        与 _note_fail 的「连续失败」口径互补：一次成功会清零连续计数，
        但段级验证码声誉不会因此回落（实测封禁集中在少数段的典型场景）。
        """
        from config.settings import settings
        seg = self._seg(ip)
        now = time.time()
        window = float(settings.segment_captcha_window_seconds)
        with self._pool_lock:
            hits = [t for t in self._seg_captcha.get(seg, []) if now - t <= window]
            hits.append(now)
            self._seg_captcha[seg] = hits
            if len(hits) >= settings.segment_captcha_threshold:
                until = now + float(settings.segment_captcha_quarantine_seconds)
                if until > self._seg_banned.get(seg, 0):
                    self._seg_banned[seg] = until
                    logger.warning(
                        f"[SSProxy] 段 {seg} {window:.0f}s 内验证码 {len(hits)} 次，"
                        f"隔离 {settings.segment_captcha_quarantine_seconds:.0f}s")
                    _emit_proxy_event("proxy.segment_breaker", self._ip_index.get(ip),
                                      segment=seg, reason="captcha_window",
                                      count=len(hits))

    def size(self) -> int:
        return len(self._infos)

    def infos(self) -> List["SSProxyInfo"]:
        """公开只读快照列表（供普查/评分使用）。"""
        with self._pool_lock:
            return list(self._infos)

    def ensure_started(self, info: "SSProxyInfo") -> bool:
        """确保本地中继已启动（普查等场景复用，不改变租约）。"""
        if info is None:
            return False
        if info.started:
            return True
        try:
            self._ensure_loop()
            if info.local_port == 0:
                port = _alloc_port()
                if port is None:
                    return False
                info.reassign_local_port(port)
            self._start_instance(info)
            for _ in range(20):
                if info.started:
                    break
                time.sleep(0.2)
            return bool(info.started)
        except Exception:
            return False

    def available_count(self) -> int:
        """可用（未冷却）IP 数。中继按需启动，不能用 started 判定可用性。"""
        now = time.time()
        return sum(1 for i in self._infos if i.banned_until <= now)

    def snapshot(self) -> List[dict]:
        """返回全部代理的健康快照（供监控 API / 面板使用）。"""
        now = time.time()
        with self._pool_lock:
            return [
                {
                    "ip": i.remote_ip,
                    "port": i.remote_port,
                    "segment": ".".join(i.remote_ip.split(".")[:3]),
                    "country": getattr(i, "country", "") or "",
                    "available": i.banned_until <= now,
                    "banned_until": i.banned_until,
                    "cooldown_remaining": max(0.0, i.banned_until - now),
                    "fail_count": i.fail_count,
                    "success_count": i.success_count,
                    "leased_by": self._leases.get(i.remote_ip) or "",
                }
                for i in self._infos
            ]

    # ------------------------------------------------------------------ 关闭
    def shutdown(self):
        """关闭所有 SS 客户端与事件循环"""
        if not self._loop:
            return
        for info in self._infos:
            if info.client:
                try:
                    asyncio.run_coroutine_threadsafe(
                        info.client.close(), self._loop
                    ).result(timeout=3.0)
                except Exception:
                    pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread:
            self._thread.join(timeout=5.0)
        self._started = False
        with self._pool_lock:
            self._leases.clear()
        logger.info("[SSProxy] 已关闭所有代理")


# ============================================================================
# 快捷接口
# ============================================================================
def init_ss_proxies(uris: List[str]) -> SSProxyManager:
    """初始化 SS 代理池"""
    mgr = SSProxyManager.get()
    mgr.load_from_uris(uris)
    return mgr
