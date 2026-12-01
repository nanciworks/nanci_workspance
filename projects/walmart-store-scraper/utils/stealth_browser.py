"""
反检测浏览器管理器（2026-07-30 新增）
基于真实 Chrome + CDP 连接 + playwright-stealth，替代 Playwright 自带 Chromium + 手写反检测脚本。

核心改进:
    1. 使用真实 Chrome（C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe），指纹更真实
    2. 通过 --remote-debugging-port + connect_over_cdp 连接
    3. 反检测由 playwright-stealth 包在 JS 层完成（30+ 项 evasions）
    4. 添加 --disable-blink-features=AutomationControlled 隐藏 navigator.webdriver（当前为真实 Chrome + CDP 模式，非 Selenium ChromeDriver，该 flag 与 playwright-stealth 的 JS 层反检测互补，不会被检测）
    5. 持久化用户数据目录（保留 Cookies / localStorage / 登录态）
    6. 代理在 Chrome 启动时通过 --proxy-server 指定，切换代理时重启 Chrome
"""
import json
import os
import subprocess
import time
import threading
import urllib.request
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright, Browser, BrowserContext, Page
from playwright_stealth import Stealth

from utils.logger import get_logger

logger = get_logger(__name__)

# 本项目使用的浏览器 profile 目录名 + CDP 端口（只查杀这些特征，不误伤用户自己的 Chrome）
_PROJECT_PROFILE_MARKERS = (
    "browser_profile_walmart",
)
_PROJECT_CDP_PORTS = (9222, 9223, 9224, 9225, 9226, 9227, 9228, 9229, 9230)


def kill_all_project_chrome() -> int:
    """启动前清理：结束所有带本项目 profile / CDP 端口特征的 Chrome.exe 进程。

    实现：通过 wmic 读取每个 chrome.exe 的完整命令行，匹配以下任一特征才 kill：
      1) --user-data-dir 路径包含 browser_profile*（本项目目录）
      2) --remote-debugging-port 命中 9222-9230 区间（本项目 CDP 端口范围）
    不使用 taskkill /IM chrome.exe（会误杀用户自己的浏览器窗口）。
    返回杀掉的进程数。
    """
    import subprocess as _sp
    killed = 0
    try:
        # wmic 输出 UTF-16，需 decode；PowerShell Get-CimInstance 更稳定，但 wmic 兼容性更好
        cp = _sp.run(
            ["wmic", "process", "where", "name='chrome.exe'", "get", "ProcessId,CommandLine",
             "/format:list"],
            capture_output=True, timeout=20
        )
        raw = (cp.stdout or b"").decode("utf-16-le", errors="ignore")
    except Exception as _e:
        logger.debug(f"[Browser] 全局 Chrome 清理：wmic 查询跳过: {_e}")
        return 0

    pid_targets = []
    cur_block = {}
    for line in raw.splitlines():
        line = line.rstrip()
        if not line:
            if cur_block:
                pid_targets.append(cur_block)
                cur_block = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cur_block[k.strip()] = v.strip()
    if cur_block:
        pid_targets.append(cur_block)

    for blk in pid_targets:
        pid_str = blk.get("ProcessId", "")
        cmd = blk.get("CommandLine", "") or ""
        if not pid_str or not cmd:
            continue
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        hit = False
        # A) profile 目录特征（大小写不敏感）
        cmd_lower = cmd.lower().replace("\\", "/")
        for mk in _PROJECT_PROFILE_MARKERS:
            if mk in cmd_lower:
                hit = True
                break
        # B) CDP 端口特征
        if not hit:
            for p in _PROJECT_CDP_PORTS:
                if f"--remote-debugging-port={p}" in cmd_lower:
                    hit = True
                    break
        if not hit:
            continue
        try:
            logger.warning(f"[Browser] 启动前清理残留 Chrome：PID={pid} cmd={cmd[:160]}")
            _sp.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10)
            killed += 1
        except Exception as _ke:
            logger.debug(f"[Browser] 清理 Chrome PID={pid} 异常: {_ke}")

    if killed > 0:
        # 给进程退出留时间，避免 profile LOCK 文件还占着
        import time as _t
        _t.sleep(2.0)
        logger.info(f"[Browser] 启动前清理完成：共清理 {killed} 个残留 Chrome 进程")
    return killed


def kill_all_chrome() -> int:
    """启动前强杀本机全部 Chrome 进程（含用户自己的浏览器窗口）。

    2026-08-12 用户要求：启动时先杀掉全部的 chrome 浏览器。
    用途：彻底释放 profile LOCK / CDP 端口 / 残留渲染进程，保证采集浏览器以
    "全新干净实例"启动，避免上一会话的进程级指纹残留影响 1688/Walmart 风控。
    注意：会同时关闭用户当前打开的所有 Chrome 窗口（用户已明确接受）。
    """
    import subprocess as _sp
    killed = 0
    try:
        _sp.run(["taskkill", "/IM", "chrome.exe", "/F", "/T"],
                capture_output=True, timeout=30)
        killed = 1  # taskkill 无精确计数，非 0 即代表已执行
        import time as _t
        _t.sleep(2.0)
        logger.info("[Browser] 已强杀全部 Chrome 进程（taskkill /IM chrome.exe /F /T）")
    except Exception as _e:
        logger.debug(f"[Browser] 强杀全部 Chrome 跳过: {_e}")
    return killed


# 启动参数统一从 config 加载（与 walmart_config.BROWSER_LAUNCH_ARGS 保持一致）
try:
    from config.walmart_config import BROWSER_LAUNCH_ARGS as _CONFIG_BROWSER_ARGS
except Exception:  # noqa: BLE001
    _CONFIG_BROWSER_ARGS = None

# ============================================================================
# 常量
# ============================================================================
# Chrome 路径查找：统一从 config.walmart_config 读取（与 1688 worker 复用同一份配置）
try:
    from config.walmart_config import CHROME_PATH_CANDIDATES as _CHROME_PATH_CANDIDATES
except Exception:
    # 兜底：config 不可用时使用本地列表
    _CHROME_PATH_CANDIDATES = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path.home() / "AppData/Local/Google/Chrome/Application/chrome.exe"),
        r"C:\Users\Administrator\AppData\Local\Google\Chrome\Application\chrome.exe",
    ]
# 去重 + 取第一个存在的；全不存在时回退到第一个（启动时报错会给出清晰提示）
CHROME_PATH_CANDIDATES = list(dict.fromkeys(_CHROME_PATH_CANDIDATES))
CHROME_PATH = next((p for p in CHROME_PATH_CANDIDATES if Path(p).exists()), CHROME_PATH_CANDIDATES[0])

# 浏览器启动后端：'uc' = undetected-chromedriver（Hybrid），'subprocess' = 旧 subprocess 方式
# 浏览器启动后端：
#   'uc'        = undetected-chromedriver Hybrid（旧默认；注意 uc 3.5.x 启动的 Chrome
#                 会剥离 --remote-debugging-port，本机 CDP 永远无法就绪，必然降级）
#   'subprocess'= 纯 subprocess 启动（推荐：秒级启动，CDP 端口可靠监听）
BROWSER_BACKEND = os.environ.get("WALMART_BROWSER_BACKEND", "subprocess").strip().lower() or "subprocess"

CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
# 持久化用户数据目录（放在项目目录内，保留 Cookies / localStorage / 登录态）
# 与 config.walmart_config.BROWSER_PROFILE_DIR 保持一致：browser_profile_walmart_a（非隐藏目录，便于排查）
PROFILE_DIR = str(Path(__file__).resolve().parent.parent / "browser_profile_walmart_a")

# playwright-stealth 实例（全局单例）
# 注意：不覆写 WebGL vendor/renderer —— 真实 Chrome 必须暴露本机真实 ANGLE 串，
# 手写 "Intel Iris OpenGL Engine" 会与 navigator.gpu / 驱动信息矛盾，闸门必挂。
STEALTH = Stealth(
    navigator_languages_override=["en-US", "en"],
    navigator_platform_override="Win32",
    # 关闭 playwright-stealth 的 WebGL 伪装：其默认值 "Intel Iris OpenGL Engine"
    # 既不是 ANGLE 也不是本机真实串，与 navigator.gpu/驱动信息矛盾，闸门必挂。
    webgl_vendor=False,
    script_logging=False,
)

# Chrome 启动参数：统一从 config.walmart_config.BROWSER_LAUNCH_ARGS 加载
#   —— 与 Walmart / 1688 两侧保持同一份配置，避免"一处改另一处漏"导致两边指纹不一致。
#   _CONFIG_BROWSER_ARGS 为 None 时回退精简兜底列表（仅反自动化核心项）。
if _CONFIG_BROWSER_ARGS:
    BASE_ARGS = list(_CONFIG_BROWSER_ARGS)
else:
    BASE_ARGS = [
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        # 核心反自动化三件套
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--exclude-switches=enable-automation",
        # flag-switches 包裹（真实 Chrome chrome://flags 开关格式）
        "--flag-switches-begin",
        "--disable-features=IsolateOrigins,site-per-process,AutomationControlled",
        "--flag-switches-end",
        # 基础运行参数（与普通用户一致）
        "--start-maximized",
        "--no-first-run",
        "--no-default-browser-check",
        "--lang=en-US,en",
        "--disable-infobars",
    ]
# 注：以下参数已从 BASE_ARGS 删除（2026-08-11 · 强指纹项）：
#   --window-size=1920,1080   : 与 --start-maximized 冲突，真实用户不同时传
#   --disable-extensions      : 让 chrome.management 对象缺失 → 被 nocaptcha 检测
#   --password-store=basic / --disable-popup-blocking / --disable-notifications /
#   --disable-sync / --disable-translate : 组合出现即命中自动化"标准参数包"
#   --disable-hang-monitor / --disable-background-timer-throttling / --disable-domain-reliability 等：
#       真实 Chrome 默认不会关这些，关掉反而成为指纹


# ============================================================================
# uc 驱动 Popen 兼容包装（供 _start_chrome / _kill_chrome 复用既有逻辑）
# ============================================================================
def _pid_alive(pid) -> bool:
    """Windows 下探测进程 PID 是否存活（OpenProcess + GetExitCodeProcess）。"""
    if not pid:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        # 探测失败时保守视为存活，避免误判"进程提前退出"
        return True


class _PopenCompat:
    """
    undetected-chromedriver 驱动的 subprocess.Popen 兼容包装：
    提供 .pid / .returncode / .poll() / .wait() / .terminate() / .kill()，
    使 _start_chrome / _kill_chrome / _bring_chrome_to_front 的既有逻辑无需改动即可复用。

    terminate()/kill() → driver.quit()（uc 的 quit 会优雅关闭 Chrome），
    quit 异常时退回 driver.service.stop()。
    """

    def __init__(self, pid, driver):
        self.pid = pid
        self.returncode = None
        self._driver = driver

    def poll(self):
        """返回 None 表示仍在运行；否则返回 returncode（已退出）。"""
        if self.returncode is not None:
            return self.returncode
        try:
            if self.pid:
                if _pid_alive(self.pid):
                    return None
                self.returncode = 1
                return self.returncode
            # 无 pid 时退回探测 chromedriver 内部 Popen
            proc = getattr(getattr(self._driver, "service", None), "process", None)
            if proc is not None:
                rc = proc.poll()
                if rc is not None:
                    self.returncode = rc
                    return rc
            return None
        except Exception:
            return None

    def wait(self, timeout=None):
        """阻塞等待进程退出（轮询 poll）；超时返回 None（调用方均有 try/except 兜底）。"""
        deadline = time.monotonic() + (timeout if timeout is not None else 30.0)
        while True:
            rc = self.poll()
            if rc is not None:
                return rc
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.2)

    def terminate(self):
        self._shutdown_driver()

    def kill(self):
        self._shutdown_driver()

    def _shutdown_driver(self):
        """关闭 uc 驱动（driver.quit 会连带关闭 Chrome）；quit 异常时退回 service.stop()。"""
        if self._driver is None:
            return
        driver, self._driver = self._driver, None
        try:
            driver.quit()
            return
        except Exception:
            pass
        try:
            driver.service.stop()
        except Exception:
            pass


# ============================================================================
# 修补 Chrome Preferences：避免"Chrome 未正确关闭"恢复弹窗
# ============================================================================
def _patch_session_crashed(profile_dir: str):
    """
    Chrome 被 terminate/kill 强制关闭后，下次启动会弹出"恢复页面"信息栏。
    在启动前将 Preferences 中 exit_type 改为 Normal、exited_cleanly 改为 true，
    使 Chrome 认为上次是正常退出，从而不弹恢复弹窗。
    """
    prefs_path = Path(profile_dir) / "Default" / "Preferences"
    if not prefs_path.exists():
        return
    try:
        prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
        profile = prefs.setdefault("profile", {})
        profile["exit_type"] = "Normal"
        profile["exited_cleanly"] = True
        # 强制英文语言：老 profile 可能继承 zh-CN，导致 navigator.languages=['zh-CN',...]
        # 与美国代理 IP 明显不一致（风控画像可识别的特征）
        prefs.setdefault("intl", {})["accept_languages"] = "en-US,en"
        prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
        logger.debug("[Browser] Preferences 已修补（exit_type/cleaned/accepted_languages=en-US）")
    except Exception as e:
        logger.debug(f"[Browser] Preferences 修补跳过: {e}")


# ============================================================================
# 贝塞尔曲线鼠标移动（模拟人手自然移动）
# ============================================================================
def _bezier(p0, p1, p2, p3, t):
    x = (1 - t) ** 3 * p0[0] + 3 * (1 - t) ** 2 * t * p1[0] + 3 * (1 - t) * t ** 2 * p2[0] + t ** 3 * p3[0]
    y = (1 - t) ** 3 * p0[1] + 3 * (1 - t) ** 2 * t * p1[1] + 3 * (1 - t) * t ** 2 * p2[1] + t ** 3 * p3[1]
    return x, y


def _gen_control_points(start, end):
    mid_x = (start[0] + end[0]) / 2
    mid_y = (start[1] + end[1]) / 2
    ox = random.uniform(-80, 80)
    oy = random.uniform(-80, 80)
    c1 = (start[0] + (mid_x - start[0]) * 0.3 + ox * 0.3,
          start[1] + (mid_y - start[1]) * 0.3 + oy * 0.3)
    c2 = (end[0] - (end[0] - mid_x) * 0.3 + ox * 0.3,
          end[1] - (end[1] - mid_y) * 0.3 + oy * 0.3)
    return c1, c2


import random


def human_mouse_move(page: Page, target_x: float, target_y: float):
    """
    贝塞尔曲线 + ease-out 缓动 + 微抖动，模拟人手自然移动到目标点。
    """
    try:
        current = page.evaluate("() => ({ x: window.lastMouseX || 500, y: window.lastMouseY || 300 })")
        start = (current["x"], current["y"])
    except Exception:
        start = (500.0, 300.0)

    end = (target_x, target_y)
    c1, c2 = _gen_control_points(start, end)
    dist = ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5
    duration = max(0.4, min(1.5, dist / 800 + random.uniform(0.2, 0.5)))
    steps = max(20, int(duration * 80))

    for i in range(steps + 1):
        t = i / steps
        t_eased = 1 - (1 - t) ** 2.2  # ease-out
        x, y = _bezier(start, c1, c2, end, t_eased)
        jx = random.uniform(-1.5, 1.5) * (1 - t * 0.6)
        jy = random.uniform(-1.5, 1.5) * (1 - t * 0.6)
        page.mouse.move(x + jx, y + jy)
        time.sleep(duration / steps)

    # 收尾微调
    for _ in range(random.randint(1, 3)):
        page.mouse.move(
            target_x + random.uniform(-0.8, 0.8),
            target_y + random.uniform(-0.8, 0.8),
        )
        time.sleep(random.uniform(0.03, 0.08))
    page.mouse.move(target_x, target_y)
    try:
        page.evaluate(f"() => {{ window.lastMouseX = {target_x}; window.lastMouseY = {target_y}; }}")
    except Exception:
        pass


def human_click(page: Page, element, offset_xy=(0.0, 0.0)) -> bool:
    """
    模拟人类单击:
        1. 贝塞尔移动到目标附近（悬停）
        2. 精细移动到精确位置
        3. 悬停微抖
        4. mousedown → 短暂保持(80-180ms) → mouseup
    返回 True 表示成功。
    """
    try:
        box = element.bounding_box()
    except Exception:
        box = None
    if not box or box["width"] == 0 or box["height"] == 0:
        try:
            element.scroll_into_view_if_needed()
            time.sleep(0.3)
            box = element.bounding_box()
        except Exception:
            pass
    if not box or box["width"] == 0:
        return False

    cx = box["x"] + box["width"] / 2 + offset_xy[0]
    cy = box["y"] + box["height"] / 2 + offset_xy[1]

    # 1. 悬停到目标附近
    hover_x = cx + random.uniform(-box["width"] / 4, box["width"] / 4)
    hover_y = cy + random.uniform(-box["height"] / 4, box["height"] / 4)
    human_mouse_move(page, hover_x, hover_y)
    time.sleep(random.uniform(0.3, 0.8))

    # 2. 精细移动
    human_mouse_move(page, cx, cy)

    # 3. 悬停微抖
    for _ in range(random.randint(3, 5)):
        page.mouse.move(cx + random.uniform(-1.2, 1.2), cy + random.uniform(-1.2, 1.2))
        time.sleep(random.uniform(0.04, 0.10))
    page.mouse.move(cx, cy)
    time.sleep(random.uniform(0.08, 0.18))

    # 4. 单击（短暂保持）
    page.mouse.down()
    hold_ms = random.uniform(0.08, 0.18)
    for _ in range(3):
        time.sleep(hold_ms / 3)
        page.mouse.move(cx + random.uniform(-0.5, 0.5), cy + random.uniform(-0.5, 0.5))
    page.mouse.up()
    logger.info(f"[Mouse] 单击 @ ({cx:.1f}, {cy:.1f})  按压 {hold_ms * 1000:.0f}ms")
    return True


# ============================================================================
# 浏览器管理器（单例，当前唯一 Chrome 实例）
# ============================================================================
class StealthBrowserManager:
    """
    管理真实 Chrome 进程 + CDP 连接 + playwright-stealth。
    切换代理时重启 Chrome（关闭旧的，启动新的），保证同时只有一个实例。
    """

    _instance: Optional["StealthBrowserManager"] = None

    def __init__(self, cdp_port: int = 9222, profile_dir: Optional[str] = None, instance_id: str = "default"):
        self._proc: Optional[subprocess.Popen] = None
        self._pw = None
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._current_proxy: Optional[str] = None
        self._last_stealth_opts = None
        self._context_identity_ip: Optional[str] = None
        self.cdp_port = cdp_port
        self.profile_dir = profile_dir or PROFILE_DIR
        self.instance_id = instance_id
        self.cdp_url = f"http://127.0.0.1:{cdp_port}"

    @classmethod
    def get(cls) -> "StealthBrowserManager":
        if cls._instance is None:
            cls._instance = StealthBrowserManager()
        return cls._instance

    _instances: Optional[dict] = None
    _instances_lock = threading.Lock()

    @classmethod
    def get_instance(cls, cdp_port: int, profile_dir: str, instance_id: str) -> "StealthBrowserManager":
        """按 instance_id 获取/创建独立浏览器实例（双开浏览器用）。"""
        if cls._instances is None:
            cls._instances = {}
        with cls._instances_lock:
            if instance_id not in cls._instances:
                cls._instances[instance_id] = cls(
                    cdp_port=cdp_port, profile_dir=profile_dir, instance_id=instance_id
                )
            return cls._instances[instance_id]

    # ------------------------------------------------------------------ 启动
    def ensure_chrome(self, proxy: Optional[str] = None, start_url: str = "about:blank"):
        """
        确保 Chrome 以 debug 模式运行。
        若代理变化，重启 Chrome 并重置 CDP 连接。
        Task 5 新增：支持 start_url 参数（与 _start_chrome 对齐）。
        """
        # 代理变化 → 重启
        if self._current_proxy != proxy:
            if self._current_proxy is not None:
                logger.info(f"[Browser] 代理变化 {self._current_proxy} → {proxy}，重启 Chrome")
                self._kill_chrome()
                self._reset_cdp_connection()
            self._current_proxy = proxy
            self._start_chrome(proxy, start_url=start_url)
        else:
            # 检查 Chrome 是否在运行
            if not self._is_chrome_running():
                self._start_chrome(proxy, start_url=start_url)
                self._reset_cdp_connection()

    def _reset_cdp_connection(self):
        """重启 Chrome 后重置 CDP 连接（旧连接已失效）"""
        self.close()  # 同时关闭 browser 与 playwright 实例
        logger.info("[Browser] CDP 连接已重置（将在下次 connect 时重新连接）")

    def _is_chrome_running(self) -> bool:
        try:
            # 重要：绕过系统/环境代理（v2rayN 等开系统代理时，urlopen 默认会把
            # 127.0.0.1 的 CDP 探测请求绕给代理，导致每次探测拖 4s+ 甚至失败）
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(self.cdp_url + "/json/version", timeout=2).read()
            return True
        except Exception:
            return False

    def _is_cdp_port_in_use(self) -> bool:
        """检查当前 CDP 端口是否被其他进程占用（非本管理器启动的 Chrome）"""
        import socket
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                return s.connect_ex(("127.0.0.1", self.cdp_port)) == 0
        except Exception:
            return False

    def _free_cdp_port(self):
        """释放被占用的 CDP 端口：杀掉监听该端口的进程"""
        try:
            # netstat 查 PID
            res = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True, timeout=10
            )
            target_pid = None
            for line in (res.stdout or "").splitlines():
                parts = line.split()
                if len(parts) >= 5 and f":{self.cdp_port}" in parts[1] and parts[3] == "LISTENING":
                    try:
                        target_pid = int(parts[4])
                        break
                    except (ValueError, IndexError):
                        continue
            if target_pid:
                # 确保不是系统进程
                if target_pid > 10:
                    logger.warning(f"[Browser] CDP 端口 {self.cdp_port} 被 PID={target_pid} 占用，强制释放")
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(target_pid)],
                        capture_output=True, timeout=10
                    )
                    time.sleep(1.0)
        except Exception as e:
            logger.debug(f"[Browser] 释放 CDP 端口跳过: {e}")

    def _start_chrome(self, proxy: Optional[str], start_url: str = "about:blank"):
        # 优先使用 config 中的 BROWSER_LAUNCH_ARGS（统一源），
        # 回退到本文件内置的 BASE_ARGS，避免重复维护
        chrome_args = list(_CONFIG_BROWSER_ARGS) if _CONFIG_BROWSER_ARGS else list(BASE_ARGS)

        # 按实例覆盖 CDP 端口与用户数据目录（支持双开浏览器）
        chrome_args = [
            (f"--remote-debugging-port={self.cdp_port}" if a.startswith("--remote-debugging-port=") else a)
            for a in chrome_args
        ]
        chrome_args = [
            (f"--user-data-dir={self.profile_dir}" if a.startswith("--user-data-dir=") else a)
            for a in chrome_args
        ]

        # --- 修复 1：启动前释放 CDP 端口（避免上次未干净关闭导致新 Chrome 无法监听）---
        if self._is_cdp_port_in_use():
            logger.warning(f"[Browser] CDP 端口 {self.cdp_port} 被占用，尝试清理后启动")
            self._free_cdp_port()
            # 二次确认
            for _w in range(5):
                if not self._is_cdp_port_in_use():
                    break
                time.sleep(0.4)

        if self._last_stealth_opts and self._last_stealth_opts.get("languages"):
            _lang_str = ",".join(self._last_stealth_opts["languages"])
            chrome_args = [
                (f"--lang={_lang_str}" if a.startswith("--lang=") else a)
                for a in chrome_args
            ]

        # 无头模式（WALMART_HEADLESS=1）：需通过 headless A/B 风控门槛后再默认启用
        try:
            from config.settings import settings as _settings
            _want_headless = bool(_settings.headless)
            # 有头铁律：T1+ 且闸门开启时，无头必然产出 HeadlessChrome UA + 软渲染串，
            # 闸门必 fail。直接拒绝无头，避免把脏指纹送到目标前。
            if _want_headless and bool(getattr(_settings, "gate_required", True)):
                logger.error(
                    "[Browser] 拒绝无头：gate_required=True 时有头铁律生效"
                    "（无头=HeadlessChrome UA+软渲染，必被风控识别）")
                _want_headless = False
            if _want_headless:
                chrome_args = [a for a in chrome_args
                               if not a.startswith("--start-maximized")]
                if "--headless=new" not in chrome_args:
                    chrome_args.append("--headless=new")
        except Exception:
            pass

        args = [CHROME_PATH] + chrome_args
        # --- uc 启动后端（Hybrid 模式）：优先用 undetected-chromedriver 启动，
        #     失败（未安装 / 启动异常）时自动降级回下方 subprocess 逻辑 ---
        if BROWSER_BACKEND == "uc":
            try:
                self._start_chrome_via_uc(proxy, start_url)
                return  # uc 启动成功，返回（CDP 就绪等待在内部完成）
            except Exception as _uc_e:
                logger.warning(f"[Browser] uc 启动失败，降级 subprocess: {_uc_e}")
                # ★ 关键：uc 启动的 Chrome 仍占着 user-data-dir，必须先杀掉，
                #   否则 subprocess Chrome 因 profile 被占用立即退出（exitcode=0）
                try:
                    self._kill_chrome()
                except Exception:
                    pass
                # 继续走下方 subprocess 逻辑
        if proxy:
            args.append(f"--proxy-server={proxy}")
            # 排除 localhost 不走代理（CDP 端口、IP校验等本地连接）
            args.append("--proxy-bypass-list=<-loopback>")
        else:
            # 直连诊断/无代理模式：显式禁用系统代理（v2rayN 等），
            # 否则 Chrome 继承 Windows 系统代理会 ERR_CONNECTION_CLOSED
            args.append("--no-proxy-server")
        # 启动时使用 about:blank，避免目标页面的人机验证阻止 CDP 就绪
        # 启动完成后再通过 CDP/Playwright 导航到目标 URL
        args.append(start_url)
        logger.info(
            f"[Browser] 启动真实 Chrome（代理={proxy}，参数数={len(chrome_args)+2}，起始={start_url}）"
        )
        # 打印全部参数（清晰输出，避免用户怀疑参数没传到 Chrome）
        logger.info(f"[Browser] === 实际启动参数 {len(args)} 项 ===")
        for i, a in enumerate(args):
            logger.info(f"  [{i:2d}] {a}")
        logger.info(f"[Browser] ==============================")
        # 修补 Preferences：避免 Chrome 未正确关闭的"恢复页面"弹窗
        for a in chrome_args:
            if a.startswith("--user-data-dir="):
                _patch_session_crashed(a.split("=", 1)[1])
                break
        # 创建进程：stderr 写入日志文件，避免 PIPE 缓冲区满导致 Chrome 阻塞
        stderr_path = Path(__file__).resolve().parent.parent / "logs" / "chrome_stderr.log"
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        # 轮转：超过 5MB 时把旧内容转存到 .1（覆盖旧备份），避免无限增长占用磁盘
        # （chrome_stderr.log 主要是 Chrome 内部 GCM/crashpad 噪声，无业务价值）
        try:
            if stderr_path.exists() and stderr_path.stat().st_size > 5 * 1024 * 1024:
                backup = stderr_path.parent / "chrome_stderr.log.1"
                try:
                    if backup.exists():
                        backup.unlink()
                    stderr_path.rename(backup)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            stderr_file = open(stderr_path, "a", encoding="utf-8")
        except Exception:
            stderr_file = subprocess.DEVNULL

        # --- 修复 2：Chrome 启动采用 2 轮重试策略，每轮延长等待时间 ---
        MAX_LAUNCH_ATTEMPTS = 2
        for attempt in range(1, MAX_LAUNCH_ATTEMPTS + 1):
            logger.info(f"[Browser] Chrome 启动尝试 {attempt}/{MAX_LAUNCH_ATTEMPTS}")
            # 再次清理端口
            if self._is_cdp_port_in_use():
                self._free_cdp_port()
                time.sleep(0.5)
            try:
                self._proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                )
            except Exception as e:
                logger.error(f"[Browser] Chrome 进程创建失败: {e}")
                self._proc = None
                time.sleep(2)
                continue
            logger.info(f"[Browser] Chrome PID={self._proc.pid}")

            # 等待 CDP 就绪：第 1 轮 40 秒（80 × 0.5s），第 2 轮 60 秒
            max_wait_steps = 80 if attempt == 1 else 120
            if self._wait_cdp_ready(max_wait_steps, tag=f" [attempt {attempt}]"):
                return

            # 本轮失败：kill Chrome，准备下一轮重试
            logger.warning(f"[Browser] 本轮启动超时，清理 Chrome 准备重试（attempt={attempt}）")
            self._kill_chrome()
            time.sleep(2.0)

        logger.error("[Browser] Chrome 启动超时（多轮重试后 CDP 仍未就绪）")
        self._kill_chrome()

    def _start_chrome_via_uc(self, proxy: Optional[str], start_url: str = "about:blank"):
        """
        undetected-chromedriver Hybrid 模式启动：
        uc.Chrome 拉起真实 Chrome（保留 CDP 端口 / 用户数据目录 / 代理参数），
        Playwright 通过 connect_over_cdp 的连接链路保持不变。
        import 失败或启动异常由调用方捕获并降级回 subprocess。
        """
        # undetected-chromedriver 内部会用 urllib/requests 探测或下载 chromedriver，
        # 本机 Python 证书链缺失时每次启动都报 SSL: CERTIFICATE_VERIFY_FAILED → 降级 subprocess。
        # 2026-08-12 修复：启动前临时禁用证书校验，让 uc 走完探测/下载流程，避免每次换代理都降级。
        import ssl as _ssl
        try:
            _ssl._create_default_https_context = _ssl._create_unverified_context
        except Exception:
            pass
        import undetected_chromedriver as uc  # 延迟导入：未安装时抛 ImportError，上层降级 subprocess

        # 启动前释放 CDP 端口（与 subprocess 路径一致，避免上次残留占用）
        if self._is_cdp_port_in_use():
            logger.warning(f"[Browser] CDP 端口 {self.cdp_port} 被占用，尝试清理后启动")
            self._free_cdp_port()
            # 二次确认
            for _w in range(5):
                if not self._is_cdp_port_in_use():
                    break
                time.sleep(0.4)

        options = uc.ChromeOptions()
        # 关键参数（与 BASE_ARGS 对齐，保证 CDP 端口 / 用户数据目录一致）
        _uc_args = [
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.profile_dir}",
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
            "--disable-extensions",
            "--disable-infobars",
            "--no-first-run",
            "--no-default-browser-check",
            "--lang=en-US,en",
        ]
        # 若上次指纹抽取了自定义 languages，覆盖 --lang
        if self._last_stealth_opts and self._last_stealth_opts.get("languages"):
            _uc_args.append(f"--lang={','.join(self._last_stealth_opts['languages'])}")
        for _a in _uc_args:
            options.add_argument(_a)
        # 代理：排除 localhost 不走代理（CDP 端口、IP 校验等本地连接）
        if proxy:
            options.add_argument(f"--proxy-server={proxy}")
            options.add_argument("--proxy-bypass-list=<-loopback>")
        # 使用真实 Chrome 二进制（与 subprocess 路径一致）
        if CHROME_PATH:
            options.binary_location = CHROME_PATH
        # 修补 Preferences：避免"Chrome 未正确关闭"恢复弹窗
        _patch_session_crashed(self.profile_dir)

        logger.info(f"[Browser] uc.Chrome 启动准备（代理={proxy}，CDP端口={self.cdp_port}）")
        # version_main=None 让 uc 自动匹配本机 Chrome 版本并下载对应 chromedriver
        driver = uc.Chrome(options=options, version_main=None, headless=False)

        # 记录进程句柄：_PopenCompat 包装 driver（提供 .pid/.poll()/.terminate() 等）
        _pid = getattr(driver, "browser_pid", None)  # Chrome 主进程 PID
        if not _pid:
            _svc = getattr(driver, "service", None)
            _svc_proc = getattr(_svc, "process", None) if _svc is not None else None
            if _svc_proc is not None:
                _pid = getattr(_svc_proc, "pid", None)  # 兜底：chromedriver PID
        self._proc = _PopenCompat(pid=_pid, driver=driver) if _pid else None
        if self._proc is not None:
            logger.info(f"[Browser] uc.Chrome 启动（PID={self._proc.pid}）")
        else:
            logger.warning("[Browser] uc.Chrome 启动成功但未取到 PID（_proc=None）")

        # 等待 CDP 就绪（uc 启动较慢，但 60s 未就绪应尽快降级 subprocess——
        # uc 的 Chrome 会剥离 --remote-debugging-port 走自己的管道，端口可能永远不监听）
        if not self._wait_cdp_ready(max_wait_steps=120, tag=" [uc]"):
            raise RuntimeError("uc.Chrome 启动后 CDP 未在 120s 内就绪")
        logger.info("[Browser] uc CDP 就绪")

    def _wait_cdp_ready(self, max_wait_steps: int, tag: str = "") -> bool:
        """
        等待 CDP 就绪（含 bring_to_front 与进程提前退出检查）。
        subprocess 与 uc 两条启动路径共用；CDP 就绪返回 True。

        2026-11-12 修复：按真实墙钟预算执行（原按步数计数，探測被
        连接超时拖慢时实际耗时远超预算——uc 降级曾因此拖到 18 分钟）。
        """
        deadline = time.time() + max_wait_steps * 0.5
        i = 0
        while time.time() < deadline:
            if self._is_chrome_running():
                logger.info(f"[Browser] CDP 就绪（{i * 0.5:.1f}s{tag}）")
                try:
                    self._bring_chrome_to_front()
                except Exception as e:
                    logger.warning(f"[Browser] 窗口前置失败（不影响 CDP）: {e}")
                return True
            # 进程提前退出则立即失败
            if self._proc and self._proc.poll() is not None:
                logger.error(
                    f"[Browser] Chrome 进程已提前退出，exitcode={self._proc.returncode}"
                )
                self._proc = None
                return False
            if i % 6 == 0:
                logger.info(
                    f"[Browser] 等待 CDP 就绪...({i * 0.5:.1f}s / {max_wait_steps*0.5:.0f}s){tag}"
                )
            time.sleep(0.5)
            i += 1
        return False

    def _bring_chrome_to_front(self):
        """
        把 Chrome 主窗口最大化并提到前台显示。
        用于避免用户看不到启动后的 Chrome（在多 session / 最小化 / 后台启动时）。

        强化策略:
            1. SW_SHOWNORMAL (恢复窗口正常状态)
            2. SetWindowPos 全屏覆盖 (HWND_TOP, 0,0,w,h) - 即使 SW_MAXIMIZE 失效也能强制覆盖整个屏幕
            3. BringWindowToTop + SetForegroundWindow 抢前台
            4. SetFocus 到窗口
        """
        try:
            import ctypes
            import ctypes.wintypes
            user32 = ctypes.windll.user32
            EnumWindows = user32.EnumWindows
            GetWindowThreadProcessId = user32.GetWindowThreadProcessId
            IsWindowVisible = user32.IsWindowVisible
            GetClassNameW = user32.GetClassNameW
            GetWindowRect = user32.GetWindowRect
            SetWindowPos = user32.SetWindowPos
            HWND_TOP = 0
            SWP_NOACTIVATE = 0x0010  # 不激活，避免某些 session 无法抢焦点
            SWP_FRAMECHANGED = 0x0020
            SW_SHOWNORMAL = 1
            SW_SHOWMAXIMIZED = 3
            SW_RESTORE = 9

            # 虚拟屏幕尺寸
            SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
            vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
            vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
            logger.info(f"[Browser] 屏幕尺寸: {vw}×{vh}")

            EnumWindowsProc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_int, ctypes.c_int
            )
            hwnd_holder = []

            def cb(hwnd, lparam):
                try:
                    pid = ctypes.c_ulong()
                    GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value == self._proc.pid:
                        cls_buf = ctypes.create_unicode_buffer(64)
                        GetClassNameW(hwnd, cls_buf, 64)
                        if "Chrome_WidgetWin" in cls_buf.value and IsWindowVisible(hwnd):
                            hwnd_holder.append(hwnd)
                except Exception:
                    pass
                return True

            EnumWindows(EnumWindowsProc(cb), 0)

            if not hwnd_holder:
                logger.warning("[Browser] 未找到 Chrome 顶级窗口（可能未完成渲染）")
                return False

            for hwnd in hwnd_holder:
                # 步骤 1：先恢复（避免原本是 minimized 状态）
                user32.ShowWindow(hwnd, SW_RESTORE)
                time.sleep(0.1)
                user32.ShowWindow(hwnd, SW_SHOWNORMAL)

                # 步骤 2：强制 SetWindowPos 全屏覆盖（关键 - 即使 SW_MAXIMIZE 失败也能完全显示）
                ok = SetWindowPos(
                    hwnd, HWND_TOP,
                    0, 0, vw, vh,  # 覆盖整个虚拟屏幕
                    SWP_FRAMECHANGED
                )
                logger.info(f"[Browser] SetWindowPos({vw}x{vh}): {ok}")

                # 步骤 3：再 SW_SHOWMAXIMIZED（部分 session 需要双重调用）
                user32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)

                # 步骤 4：抢到顶层 + 前台焦点
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
                user32.SetFocus(hwnd)

                # 验证窗口尺寸
                rect = ctypes.wintypes.RECT()
                try:
                    GetWindowRect(hwnd, ctypes.byref(rect))
                    actual_w = rect.right - rect.left
                    actual_h = rect.bottom - rect.top
                    logger.info(
                        f"[Browser] ✅ 窗口已最大化并前置 hwnd={hwnd} "
                        f"实际 {actual_w}×{actual_h} (要求 {vw}×{vh})"
                    )
                except Exception:
                    logger.info(f"[Browser] ✅ 窗口已最大化并前置 hwnd={hwnd}")
                return True
        except Exception as e:
            logger.warning(f"[Browser] 窗口操作异常: {e}")
        return False

    def _kill_chrome(self):
        """只关闭由本管理器启动的 Chrome 进程，避免误杀用户其他浏览器窗口。"""
        proc_pid = self._proc.pid if self._proc else None
        if self._proc:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=3)
                except Exception:
                    pass
            self._proc = None

        # 若温柔关闭失败，按 PID 强制结束（仍只针对自己的进程）
        if proc_pid:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(proc_pid)],
                    capture_output=True, timeout=10
                )
            except Exception:
                pass
            # 等待端口释放与进程退出
            for _ in range(20):
                try:
                    psutil = __import__("psutil")
                    if not psutil.pid_exists(proc_pid):
                        break
                except Exception:
                    pass
                try:
                    # 绕过系统代理探测本地 CDP（同 _is_chrome_running）
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler({})
                    )
                    opener.open(self.cdp_url + "/json/version", timeout=1).read()
                except Exception:
                    break
                time.sleep(0.2)
        self._current_proxy = None
        time.sleep(0.5)

    # ------------------------------------------------------------------ 连接
    def connect(self) -> Browser:
        """通过 CDP 连接到 Chrome，返回 Browser 对象"""
        if self._playwright is None:
            self._playwright = sync_playwright().start()
        if self._browser is None:
            try:
                self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url)
                logger.info("[Browser] CDP 连接成功")
            except Exception as e:
                logger.error(f"[Browser] CDP 连接失败: {e}")
                self.close()
                raise
        # 若旧 browser 对象已断开，重新连接
        try:
            self._browser.contexts
        except Exception:
            logger.warning("[Browser] CDP Browser 对象已失效，尝试重新连接...")
            self.close()
            self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url)
            logger.info("[Browser] CDP 重新连接成功")
        return self._browser

    def get_or_create_context(self, proxy: Optional[str] = None,
                              stealth_opts: Optional[dict] = None,
                              identity_ip: Optional[str] = None) -> BrowserContext:
        """
        获取或创建 context。
        代理在 Chrome 启动时指定，这里不重复设置。

        stealth_opts: 指定指纹参数（来自 IP 身份档案）；None 则随机抽取。
        identity_ip : 当前出口 IP，用于识别"身份切换"——切换时清掉上一个 IP
                      残留在 profile 里的 Cookie，由调用方加载本 IP 的 Cookie 罐。
        """
        from browser.browser_stealth import apply_stealth, random_stealth_opts, get_fingerprint_summary

        self.ensure_chrome(proxy)
        browser = self.connect()

        # 复用第一个仍然打开的 context，否则新建
        ctx = None
        for candidate in browser.contexts:
            try:
                # 用一个无影响的调用来检测 context 是否仍可用
                candidate.pages
                ctx = candidate
                break
            except Exception:
                continue
        if ctx is None:
            opts = self._last_stealth_opts = stealth_opts or random_stealth_opts()
            try:
                from config.settings import settings as _s
                _webrtc = (getattr(_s, "webrtc_policy", "") or "").strip()
            except Exception:
                _webrtc = ""
            ctx_kwargs: dict = {
                "no_viewport": True,
                "locale": opts["languages"][0].replace("_", "-") if opts["languages"] else "en-US",
                "timezone_id": opts["timezone"],
            }
            if _webrtc:
                ctx_kwargs["webrtc_ice_policy"] = _webrtc
            try:
                ctx = browser.new_context(**ctx_kwargs)
            except TypeError:
                ctx_kwargs.pop("webrtc_ice_policy", None)
                ctx = browser.new_context(**ctx_kwargs)
        elif stealth_opts:
            # 复用 context 时也刷新指纹参数（同一 IP → 同一档案，值不变，幂等）
            self._last_stealth_opts = stealth_opts

        # 身份切换：清掉上一个 IP 在共享 profile 里残留的 Cookie。
        # 调用方随后会用 load_cookies 加载本 IP 专属 Cookie 罐。
        if identity_ip != self._context_identity_ip:
            try:
                ctx.clear_cookies()
            except Exception:
                pass
            self._context_identity_ip = identity_ip

        # 对 context 应用 stealth（playwright-stealth 库 + 自定义反检测脚本）
        try:
            STEALTH.apply_stealth_sync(ctx)
        except Exception as e:
            logger.warning(f"[Browser] playwright-stealth 应用警告: {e}")
        # 注入自定义反检测脚本（Canvas/WebGL/AudioContext/Plugins 等深度伪装）
        try:
            from utils.anti_detect import apply_stealth as _apply_custom_stealth
            _apply_custom_stealth(ctx)
            logger.debug("[Browser] 自定义反检测脚本已注入")
        except Exception as e:
            logger.warning(f"[Browser] 自定义 stealth 注入失败: {e}")
        # 注入鼠标位置记录
        try:
            ctx.add_init_script("window.lastMouseX = 500; window.lastMouseY = 300;")
        except Exception:
            pass

        try:
            ok_w, sum_w, ms_w = apply_stealth(ctx, stealth_opts=self._last_stealth_opts)
            fp_summary = {}
            try:
                if ctx.pages:
                    fp_summary = get_fingerprint_summary(ctx.pages[0])
                else:
                    _tmp_p = ctx.new_page()
                    fp_summary = get_fingerprint_summary(_tmp_p)
                    try: _tmp_p.close()
                    except: pass
            except Exception as e:
                logger.warning(f"[Browser] 读取指纹摘要失败: {e}")
            _lang_val = (fp_summary.get('languages') or
                         ((self._last_stealth_opts or {}).get('languages') or ['N/A'])[:1])
            logger.info(
                f"[Stealth] 指纹已注入(Walmart): ok={ok_w}, elapsed={ms_w}ms | "
                f"webdriver={fp_summary.get('webdriver')}, plugins_len={fp_summary.get('plugins_len')}, "
                f"renderer={str(fp_summary.get('webgl_renderer', ''))[:40]}, "
                f"lang={_lang_val}"
            )
        except Exception as e:
            logger.warning(f"[Stealth] Walmart 第三层 stealth 注入失败: {e}")

        return ctx

    # ------------------------------------------------------------------ 关闭
    def close(self):
        """关闭 CDP 连接（不关闭 Chrome 进程，保留登录态）"""
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def shutdown(self):
        """完全关闭：CDP 连接 + Chrome 进程，并清空单例以便下次重建全新实例。"""
        self.close()
        self._kill_chrome()
        StealthBrowserManager._instance = None
        if StealthBrowserManager._instances and self.instance_id in StealthBrowserManager._instances:
            del StealthBrowserManager._instances[self.instance_id]
        logger.info(f"[Browser] Chrome 已完全关闭 (instance={self.instance_id})")

    # ------------------------------------------------------------------ Task 5 新增
    def restart_with_new_proxy_and_stealth(self, reason: str = "captcha"):
        """
        Task 5 新增：captcha 连续失败后关闭当前浏览器 + 切代理 + 刷新指纹。
        步骤：
          1) 关闭当前 CDP 连接与 browser context
          2) 关闭 Chrome 进程（杀掉旧进程）
          3) 尝试从代理池取下一个新代理（若有代理池）
          4) 用新代理启动 Chrome，保证 random_stealth_opts 被重新抽取 → 指纹刷新
          5) 获取/重建 context（带新 stealth 注入），返回新 page
        失败静默：全部 try/except，保证不抛未捕获异常。
        """
        import time as _t
        try:
            logger.warning(f"[Browser] restart_with_new_proxy_and_stealth 触发（原因={reason}）")
            # 1) 关闭当前 CDP 连接 / context（避免残留对象引用）
            try:
                self.close()
            except Exception:
                pass
            # 2) 关闭旧 Chrome 进程
            try:
                self._kill_chrome()
            except Exception:
                pass
            # 等待进程完全退出 + 端口释放
            _t.sleep(2.0)

            # 3) 从代理池取下一个新代理（若有；holder=实例 ID 独占租借）
            next_proxy = None
            next_ip = None
            next_opts = None
            try:
                from utils.proxy_pool import get_proxy_pool
                pool = get_proxy_pool()
                if pool is not None:
                    try:
                        next_proxy_info = pool.get(holder=self.instance_id)
                        if next_proxy_info is not None:
                            next_ip = getattr(next_proxy_info, "remote_ip", None)
                            if hasattr(next_proxy_info, "to_playwright"):
                                pw_dict = next_proxy_info.to_playwright()
                                next_proxy = (pw_dict or {}).get("server", None)
                            elif isinstance(next_proxy_info, dict):
                                next_proxy = next_proxy_info.get("server", None)
                            else:
                                next_proxy = getattr(next_proxy_info, "raw", None) or str(next_proxy_info)
                            if next_ip:
                                from utils.ip_identity import stealth_opts_for
                                next_opts = stealth_opts_for(next_ip)
                    except Exception:
                        next_proxy = None
            except Exception:
                next_proxy = None

            # 指纹：换了 IP → 用该 IP 的固定身份档案；无 IP → 重新随机抽取
            try:
                self._last_stealth_opts = next_opts
            except Exception:
                pass

            # 4) 用新代理启动 Chrome（无代理时也强制重启）
            try:
                self._current_proxy = None  # 强制触发 ensure_chrome 里的重启分支
                self.ensure_chrome(proxy=next_proxy, start_url="about:blank")
            except Exception:
                try:
                    self.ensure_chrome(proxy=None, start_url="about:blank")
                except Exception:
                    pass

            # 5) 获取/重建 context（按 IP 身份注入 stealth）
            new_page = None
            try:
                ctx = self.get_or_create_context(
                    proxy=next_proxy, stealth_opts=next_opts, identity_ip=next_ip,
                )
                if ctx is not None:
                    if ctx.pages:
                        new_page = ctx.pages[0]
                    else:
                        new_page = ctx.new_page()
                    logger.info(
                        f"[Browser] restart_with_new_proxy_and_stealth 成功，新代理={next_proxy}"
                    )
            except Exception as _e:
                logger.warning(f"[Browser] restart_with_new_proxy_and_stealth 获取新 page 失败: {_e}")
            return new_page
        except Exception as _e:
            logger.warning(f"[Browser] restart_with_new_proxy_and_stealth 整体异常（静默）: {_e}")
            return None

    # ------------------------------------------------------------------ Task 5 新增（兜底版本：即使没代理池也能刷新指纹）
    def ensure_chrome_force_restart(self, proxy=None):
        """
        Task 5 新增：强制关闭后重新 ensure_chrome，保证 fingerprint/random_stealth_opts 被重新抽取。
        即使没换 IP，光换指纹也有价值（用于 Walmart captcha 失败无代理池的兜底）。
        """
        import time as _t
        try:
            logger.info("[Browser] ensure_chrome_force_restart 触发：强制刷新指纹")
            try:
                self.close()
            except Exception:
                pass
            try:
                self._kill_chrome()
            except Exception:
                pass
            # 强制清空 _current_proxy 与 _last_stealth_opts，下轮启动会重新抽取
            try:
                self._current_proxy = None
                self._last_stealth_opts = None
            except Exception:
                pass
            _t.sleep(1.5)
            self.ensure_chrome(proxy=proxy)
        except Exception as _e:
            logger.warning(f"[Browser] ensure_chrome_force_restart 异常: {_e}")


# ============================================================================
# 快捷接口
# ============================================================================
def get_browser_manager() -> StealthBrowserManager:
    return StealthBrowserManager.get()
