"""
沃尔玛店铺访问配置文件（2026-07-30 新增）
集中管理反爬参数：UA 池、代理池、等待时间、浏览器指纹等。
可通过环境变量覆盖，便于在不同环境中调整。
"""
import os
from pathlib import Path
from typing import List, Dict, Any

from config.settings import settings


# ============================================================================
# 路径配置
# ============================================================================
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / 'data'
LOGS_DIR = BASE_DIR / 'logs'
BROWSER_PROFILE_DIR = BASE_DIR / 'browser_profile_walmart_a'
PROXY_POOL_FILE = BASE_DIR / 'config' / 'proxies.txt'
ALL_IPS_FILE = BASE_DIR / 'config' / 'all_ips.txt'
ALL_IPS_DE_FILE = BASE_DIR / 'config' / 'all_ips_de.txt'
ALL_IPS_GB_FILE = BASE_DIR / 'config' / 'all_ips_gb.txt'
# 多国池：国家码 → 文件（顺序即默认轮询顺序）
PROXY_POOL_FILES = [
    ("US", ALL_IPS_FILE),
    ("DE", ALL_IPS_DE_FILE),
    ("GB", ALL_IPS_GB_FILE),
]
ACCOUNT_FILE = DATA_DIR / 'account.xlsx'

for _d in (LOGS_DIR, BROWSER_PROFILE_DIR, PROXY_POOL_FILE.parent):
    _d.mkdir(parents=True, exist_ok=True)


# ============================================================================
# 目标 URL 模板
# ============================================================================
WALMART_SHOP_URL = "https://www.walmart.com/seller/{seller_id}/cp/shopall"


# ============================================================================
# 反爬参数（可配置项）
# ============================================================================
# 页面加载等待时间范围（秒）—— 随机区间
WAIT_AFTER_LOAD = (3.0, 8.0)            # 页面加载后随机等待
WAIT_BETWEEN_SCROLL = (0.8, 2.5)        # 滚动间隔
WAIT_BETWEEN_MOUSE_MOVE = (0.2, 0.8)    # 鼠标移动间隔
WAIT_BEFORE_NEXT_ID = (5.0, 15.0)       # 切换店铺ID前的等待
WAIT_BETWEEN_RETRY = (10.0, 30.0)       # 重试前等待

# 页面超时（毫秒）
PAGE_LOAD_TIMEOUT_MS = 60_000
NETWORK_IDLE_TIMEOUT_MS = 20_000

# 重试策略
MAX_RETRY_PER_ID = 3                    # 每个店铺ID最大重试次数
MAX_RETRY_TOTAL = 100                   # 全局最大重试次数（防止无限循环）


# ============================================================================
# 浏览器指纹伪装 —— User-Agent 池（Chrome / Edge 真实版本）
# ============================================================================
USER_AGENT_POOL: List[str] = [
    # Chrome 130 Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    # Edge
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0",
]

# 视口尺寸池（避免固定尺寸被识别）
VIEWPORT_POOL: List[Dict[str, int]] = [
    {"width": 1920, "height": 1080},
    {"width": 1536, "height": 864},
    {"width": 1440, "height": 900},
    {"width": 1680, "height": 1050},
    {"width": 1366, "height": 768},
]

# 语言与时区
LOCALE_POOL = ["en-US", "en"]
TIMEZONE_POOL = ["America/New_York", "America/Chicago", "America/Los_Angeles", "America/Denver"]


# ============================================================================
# 浏览器启动参数（Chromium） —— 精简到用户要求的四项核心 + 参考 walmartBot
# 核心四项（用户要求）:
#   --start-maximized
#   --disable-extensions
#   --disable-infobars
#   --disable-blink-features=AutomationControlled
# 此外：excludeSwitches="enable-automation" 等价于下方的 --exclude-switches + --disable-automation
# ============================================================================
BROWSER_LAUNCH_ARGS: List[str] = [
    # ===== 实例级占位（启动时 stealth_browser 覆盖替换为实例级端口/目录）=====
    # CDP 端口（每个 Walmart / 1688 实例不同）
    "--remote-debugging-port=9222",
    # 用户数据目录（必须唯一，避免锁文件冲突导致 Chrome abort；使用 BASE_DIR 动态绝对路径）
    f"--user-data-dir={str(BROWSER_PROFILE_DIR)}",

    # ===== 核心反自动化三件套 =====
    "--disable-blink-features=AutomationControlled",
    "--disable-automation",
    "--exclude-switches=enable-automation",

    # ===== flag-switches 包裹（真实 Chrome chrome://flags 开关的"begin/end 包裹格式"——
    #       单独 --disable-features 没有 begin/end 是机器人标准指纹）=====
    "--flag-switches-begin",
    "--disable-features=IsolateOrigins,site-per-process,AutomationControlled,TranslateUI,MediaRouter,OptimizationHints,PrivacySandboxSettings4",
    "--flag-switches-end",

    # ===== 用户体验参数（与普通用户启动行为一致）=====
    "--start-maximized",
    "--no-first-run",
    "--no-default-browser-check",
    "--lang=en-US,en",
    # --disable-infobars 留着（消除"自动化软件控制"提示条），实测不改变指纹哈希
    "--disable-infobars",
]

# ===== 有头铁律配套（受配置控制）：代理下 QUIC/UDP 必须禁 =====
# Chrome 走 SOCKS5 代理时 QUIC 仍可能直连 UDP 443 → 真实出口 IP 泄漏。
# --disable-quic 强制回退 TCP，经代理走；webrtc 策略在 context 层再收紧。
if settings.disable_quic:
    BROWSER_LAUNCH_ARGS.append("--disable-quic")

# 注意：已移除以下高危指纹参数（网络共识 + 1688 nocaptcha 实测命中）：
#   --disable-extensions  → 导致 chrome.management 对象缺失，被 typeof 检测
#   --window-size=1920,1080 → 与 --start-maximized 同时传 = 自动化特征（真实用户不同时指定）
#   --password-store=basic, --disable-popup-blocking, --disable-notifications,
#   --disable-sync, --disable-translate → 组合出现时直接命中自动化"标准包"


# ============================================================================
# 代理池配置
# ============================================================================
# 启用代理（默认启用，走 SS 代理池；设 false 走直连）
PROXY_ENABLED = settings.proxy_enabled
# 代理切换策略：'round_robin' / 'random' / 'on_fail'
PROXY_STRATEGY = settings.proxy_strategy  # 随机选择，避免固定顺序
# 单个代理失败阈值（连续失败 N 次后丢弃）
PROXY_FAIL_THRESHOLD = 5


# ============================================================================
# 验证码 & 封禁检测关键词（用于错误识别）
# ============================================================================
BLOCK_INDICATORS: List[str] = [
    "Access Denied",
    "blocked",
    "Robot Check",
    "captcha",
    "are you a human",
    "verify you are a human",
    "Pardon Our Interruption",
    "Enter the characters you see below",
    "/blocked",
    "/sorry",
    "unusual traffic",
    "robot or human",                 # Walmart 常见反爬
    "activate and hold the button",   # Walmart 常见反爬
    "please confirm you are a human",
    "forbidden",
    "request rejected",
    # ---- Walmart 风控升级：纯文案 bot wall 拦截页（无验证按钮，3-4 秒后 JS 替换页面）----
    # 不添加过于宽泛的 "hang on"，避免误报
    "so close to the season",
    "season's must-haves",
    "you're so close",
]

CAPTCHA_INDICATORS: List[str] = [
    "captcha",
    "are you a human",
    "verify you are",
    "I am human",
    "challenge-form",
    "robot or human",                 # Walmart 弹出的 hCaptcha / PerimeterX
    "activate and hold the button",
    "hcaptcha",
    "px-captcha",
]


# ============================================================================
# 模拟用户行为配置
# ============================================================================
# 每次访问模拟的滚动次数
SCROLL_ACTIONS_RANGE = (3, 7)
# 每次访问模拟的鼠标移动次数
MOUSE_MOVE_ACTIONS_RANGE = (5, 12)
# 是否启用 Cookie 持久化
ENABLE_COOKIE_PERSIST = True
COOKIE_CACHE_FILE = BASE_DIR / 'config' / 'walmart_cookies.json'


# ============================================================================
# 日志配置
# ============================================================================
LOG_FILE = LOGS_DIR / 'walmart_store.log'
LOG_LEVEL = settings.log_level
LOG_JSON = settings.log_json
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_MAX_BYTES = 10 * 1024 * 1024   # 10MB
LOG_BACKUP_COUNT = 5


# ============================================================================
# 单次访问结果记录
# ============================================================================
def get_random_user_agent() -> str:
    """从 UA 池中随机选择一个"""
    import random
    return random.choice(USER_AGENT_POOL)


def get_random_viewport() -> Dict[str, int]:
    """从视口池中随机选择"""
    import random
    return random.choice(VIEWPORT_POOL)


def get_random_locale() -> str:
    import random
    return random.choice(LOCALE_POOL)


def get_random_timezone() -> str:
    import random
    return random.choice(TIMEZONE_POOL)


# ============================================================================
# 翻页采集配置（2026-07-31 新增）
# ============================================================================
# 默认最大翻页数：不传 max_pages 时"翻到空店为止"的兜底上限（200 页足够覆盖
# 任何店铺；原值为 5，会漏掉第 6 页以后的全部商品）
MAX_PAGES_PER_SHOP = 200
# 翻页之间的随机等待（秒），用户要求 90-120s
WAIT_BETWEEN_PAGES = (90.0, 120.0)


# ============================================================================
# Chrome 浏览器路径候选（统一配置，避免 walmart / 1688 worker 两处重复定义）
# ============================================================================
CHROME_PATH_CANDIDATES: List[str] = ([settings.chrome_path] if settings.chrome_path else []) + [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Users\wem\AppData\Local\Google\Chrome\Application\chrome.exe",
    r"C:\Users\Administrator\AppData\Local\Google\Chrome\Application\chrome.exe",
]


# ============================================================================
# _pxvid 令牌机制配置（基于 PerimeterX 令牌原理）
# ============================================================================
PXVID_WARMUP_SECONDS = 10                    # 验证码通过后令牌生效等待（秒，建议 10-15）
DWELL_AFTER_CAPTCHA_SECONDS = 60             # 验证码通过后页面停留时长（秒）
PXVID_COOKIE_NAMES = ["_pxhd", "_pxvid"]     # 必须保留的令牌 cookie 名称


# ============================================================================
# IP 冷却机制配置（参考 walmartBot：令牌失效后 2-5 小时恢复）
# ============================================================================
# 单个 IP 连续失败 N 次后进入冷却（冷却期内不再使用）
PROXY_BAN_SECONDS = 600.0                     # 默认 10 分钟冷却（从30分钟降低，让更多IP有机会重试）
PROXY_BAN_SECONDS_AFTER_CAPTCHA = 7200.0    # 验证码失败后的 IP 冷却：2 小时
PROXY_BAN_SECONDS_AFTER_TRY_AGAIN = 10800.0 # "Please try again" 后的 IP 冷却：3 小时
# bot wall 拦截页（"hang on you're so close to the season's"）后的 IP 冷却：4 小时
PROXY_BAN_SECONDS_AFTER_BOT_WALL = settings.bot_wall_ban_seconds
# TCP 预检失败（SS 服务器不可达）的 IP 冷却：4 小时（失败 IP 4 小时后恢复进队列末尾）
PROXY_BAN_SECONDS_AFTER_PRECHECK = settings.precheck_ban_seconds
# Google 443 连通性校验失败（TCP 通但隧道不通/节点被限）的冷却：30 分钟
PROXY_BAN_SECONDS_AFTER_TUNNEL_CHECK = settings.tunnel_ban_seconds

# CAPTCHA 失败后切换 IP 前的休息时间（秒）
COOLDOWN_REST_SECONDS = 15.0


# ============================================================================
# 验证码结果检测关键词（用于判断 "Press again" / "Please try again" / 通过）
# ============================================================================
CAPTCHA_TRY_AGAIN_INDICATORS: List[str] = [
    "please try again",         # 用户提供的红色提示 <p>Please try again</p>
    "再试一次",                  # 中文版
    "try again",
    "请重试",
]


# ============================================================================
# 产品标签提取配置
# ============================================================================
# 目标标签集合（商品卡片上的促销/特征标签）
TARGET_TAGS: List[str] = [
    "Clearance",
    "Best seller",
    "Reduced Price",
    "Rollback",
    "Popular pick",
]
# 购物车标签正则（匹配 "In 50+ people's carts" / "In 1K+ people's carts" / "In 2M+ people's carts" 等）
# 数字部分支持纯数字(50)和带千位缩写(1K/2M)，沃尔玛会根据数量级自动用 K/M 缩写显示
import re as _re
CART_TAG_REGEX = r"In \d+(?:[KMkm])?\+ people's carts"
CART_TAG_PATTERN = _re.compile(CART_TAG_REGEX, _re.IGNORECASE)


# ============================================================================
# 数据库配置
# ============================================================================
# 图片本地缓存目录（按 seller_id 分子目录）
PRODUCT_IMAGES_DIR = DATA_DIR / 'product_images'
# 采集结果外置目录（ResultStore file 后端，优化计划书 §3.4）
RESULTS_DIR = DATA_DIR / 'results'

# ============================================================================
# 产品图片下载配置
# ============================================================================
PRODUCT_IMAGE_DOWNLOAD_TIMEOUT = 30          # 单次请求读取超时（秒）
PRODUCT_IMAGE_DOWNLOAD_MAX_RETRIES = 3       # 最大重试次数
PRODUCT_IMAGE_DOWNLOAD_RETRY_BACKOFF = 2     # 重试间隔指数底数


# ============================================================================
# 采集任务 API 服务配置（server.py / worker.py / task_db.py）
# ============================================================================
TASK_DB_FILE = DATA_DIR / 'collect_tasks.db'          # 采集任务队列 SQLite

API_HOST = settings.api_host
API_PORT = settings.api_port
# 非本地（隧道/外网）访问 /api/* 需要的 token；为空时非本地一律拒绝（默认拒绝）
API_TOKEN = settings.api_token
# worker 线程数（每个线程绑定一个浏览器实例；上限为 WALMART_INSTANCES 数量）
WALMART_API_WORKERS = settings.api_workers
# worker 轮询任务表间隔（秒）
WORKER_POLL_INTERVAL = settings.worker_poll_interval
# running 任务卡死自愈阈值（分钟）；仅用于迁移期遗留行（新调度用租约过期）
WORKER_STALE_TIMEOUT_MINUTES = settings.stale_timeout_minutes
# 结果缓存：同一店铺 + 同参数在 N 小时内成功的任务，重复提交直接复用（0 次沃尔玛请求）
CACHE_HOURS = settings.cache_hours
# worker 任务间休息（秒，随机区间）：避免机器式连续节奏，降低风控画像
TASK_GAP_SECONDS = (settings.task_gap_min, settings.task_gap_max)
# 页面资源拦截：中断图片/字体/样式/媒体请求（商品提取只依赖 DOM，
# 每页网络请求数从 100+ 降到个位数，加载更快、行为暴露面更小）
BLOCK_ASSETS = settings.block_assets

# ----------------------------------------------------------------------------
# 调度：租约 / 心跳 / 重试（优化计划书 §3.1）
# ----------------------------------------------------------------------------
# running 任务的租约时长；worker 心跳按 HEARTBEAT_INTERVAL 续租。
# 崩溃后任务最多 LEASE_TTL + REAPER_INTERVAL 秒被回收（取代 90 分钟阈值）。
LEASE_TTL_SECONDS = settings.lease_ttl_seconds
HEARTBEAT_INTERVAL_SECONDS = settings.heartbeat_interval_seconds
MAX_TASK_ATTEMPTS = settings.max_attempts
REAPER_INTERVAL_SECONDS = settings.reaper_interval_seconds
WORKER_HEARTBEAT_TTL_SECONDS = settings.worker_heartbeat_ttl_seconds
# 优雅停机：等待当前任务完成/checkpoint 的上限（秒）
DRAIN_TIMEOUT_SECONDS = settings.drain_timeout_seconds
# 浏览器空闲保温时长（秒）：队列空闲超过该时长才关闭 Chrome（0=立即关）
BROWSER_IDLE_TTL_SECONDS = settings.browser_idle_ttl_seconds

# 结果存储后端与 TTL
RESULT_BACKEND = settings.result_backend
RESULT_TTL_DAYS = settings.result_ttl_days

# API 准入：提交令牌桶（次/分钟，0=不限）+ pending 深度上限（0=不限）
RATE_LIMIT_PER_MIN = settings.rate_limit_per_min
QUEUE_MAX_DEPTH = settings.queue_max_depth
METRICS_ENABLED = settings.metrics_enabled

# ----------------------------------------------------------------------------
# 调度：同一 IP 粘滞复用
# ----------------------------------------------------------------------------
# 当前 IP 健康时跨任务续用（减少 Chrome 重启与"人设"断裂）：
#   连续使用 STICKY_MAX_TASKS 个任务 或 持续 STICKY_TTL_SECONDS 秒后换 IP。
STICKY_MAX_TASKS = settings.sticky_max_tasks
STICKY_TTL_SECONDS = settings.sticky_ttl_seconds

# 代理池全熔断（无可用 IP）时任务延迟回队：最多回队次数 + 单次等待上限（秒）
TASK_MAX_REQUEUE = settings.task_max_requeue
TASK_REQUEUE_MAX_WAIT = settings.task_requeue_max_wait

# 任务完成回调（webhook）：重试次数 + 指数退避基数（秒）
CALLBACK_RETRIES = settings.callback_retries
CALLBACK_RETRY_BASE = settings.callback_retry_base
CALLBACK_SECRET = settings.callback_secret
CALLBACK_ALLOW_PRIVATE = settings.callback_allow_private
CALLBACK_TIMEOUT_SECONDS = settings.callback_timeout_seconds

# 多机：IP 租约 / 冷却状态共享（redis 后端时建议开启）
DISTRIBUTED_LEASES = settings.distributed_leases

# ----------------------------------------------------------------------------
# Phase 2：引擎 / 无头 / 自适应节奏 / 批量 / 池治理 / 进程模式
# ----------------------------------------------------------------------------
DEFAULT_ENGINE = settings.default_engine
HEADLESS = settings.headless
ADAPTIVE_PACING = settings.adaptive_pacing
HTTP_PAGE_WAIT = settings.http_page_wait
PAGE_WAIT_FLOOR = settings.page_wait_floor
PAGE_WAIT_CAP = settings.page_wait_cap
# 会话形状（对数正态 CV / sigma）+ persona×引擎绑定 + 闸门 + 阶梯熔断
PACING_CV = settings.pacing_cv
PACING_SIGMA = settings.pacing_sigma
CURL_IMPERSONATE = settings.curl_impersonate
DISABLE_QUIC = settings.disable_quic
WEBRTC_POLICY = settings.webrtc_policy
GATE_REQUIRED = settings.gate_required
LADDER_COMBO_THRESHOLD = settings.ladder_combo_threshold
LADDER_TARGET_QUIT_EXITS = settings.ladder_target_quit_exits
LADDER_PERSONA_FREEZE_HOURS = settings.ladder_persona_freeze_hours
BATCH_MAX_ITEMS = settings.batch_max_items
CENSUS_MAX_PER_HOUR = settings.census_max_per_hour
SEGMENT_BREAKER_THRESHOLD = settings.segment_breaker_threshold
SEGMENT_BREAKER_SECONDS = settings.segment_breaker_seconds
WORKER_MODE = settings.worker_mode


# ============================================================================
# 双浏览器并行采集配置
# ============================================================================
# 沃尔玛采集浏览器实例：不同 CDP 端口、不同 user-data-dir、不同出口 IP。
# API 服务的 worker 线程按此列表绑定实例（WALMART_API_WORKERS 控制用几个）。
WALMART_INSTANCES = [
    {"instance_id": "walmart_a", "cdp_port": 9222, "profile_dir": str(BASE_DIR / "browser_profile_walmart_a")},
    {"instance_id": "walmart_b", "cdp_port": 9224, "profile_dir": str(BASE_DIR / "browser_profile_walmart_b")},
]


# ============================================================================
# Chrome 主版本探测：UA 池 / sec-ch-ua 必须与本机真实 Chrome 对齐，
# 否则"Chrome 157 发 Chrome 130 的 UA/Client Hints"本身就是机器人信号。
# （放在 CHROME_PATH_CANDIDATES 定义之后，供 get_random_user_agent 运行时使用）
# ============================================================================
def _detect_chrome_major() -> int:
    import re as _re
    import subprocess as _sp
    path = next((c for c in CHROME_PATH_CANDIDATES if Path(c).exists()), None)
    if not path:
        return 130
    try:
        out = _sp.run([path, "--version"], capture_output=True, text=True,
                      timeout=5).stdout or ""
        m = _re.search(r"(\d+)\.", out)
        return int(m.group(1)) if m else 130
    except Exception:
        return 130


CHROME_MAJOR = _detect_chrome_major()
# 用本机真实主版本重建 UA 池（Chrome / Edge 各一档，视口由 VIEWPORT_POOL 提供）
USER_AGENT_POOL = [
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_MAJOR}.0.0.0 Safari/537.36",
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_MAJOR}.0.0.0 Safari/537.36 Edg/"
    f"{CHROME_MAJOR}.0.0.0",
]
