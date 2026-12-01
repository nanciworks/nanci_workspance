"""
沃尔玛店铺采集核心模块

职责：
- 访问单个沃尔玛店铺页（https://www.walmart.com/seller/{seller_id}/cp/shopall）
- 翻页采集店铺商品（全量模式 / 带标签模式），提取商品图片链接等数据
- 反爬体系：代理池 + IP 冷却、验证码处理、bot wall 识别、浏览器指纹伪装

公开接口：
    parse_store_input(store_input) -> str        # 店铺链接或纯数字 ID → seller_id
    run_store_collect(store_input, ...)          # 一站式采集入口（worker / CLI 用）
    WalmartShopVisitor.collect(...)              # 面向对象的采集入口
"""
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from playwright.sync_api import (
    sync_playwright,
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PWTimeout,
    Error as PWError,
)

from config.walmart_config import (
    ACCOUNT_FILE,
    BROWSER_PROFILE_DIR,
    MAX_PAGES_PER_SHOP,
    MAX_RETRY_PER_ID,
    PAGE_LOAD_TIMEOUT_MS,
    PROXY_BAN_SECONDS_AFTER_BOT_WALL,
    STICKY_MAX_TASKS,
    STICKY_TTL_SECONDS,
    WALMART_INSTANCES,
    WALMART_SHOP_URL,
    WAIT_AFTER_LOAD,
    WAIT_BETWEEN_PAGES,
    WAIT_BETWEEN_RETRY,
)
from core.errors import CollectCancelled, CollectError, ErrorCode
from core.models import CollectOutcome
from utils.anti_detect import (
    apply_stealth,
    build_context_options,
    detect_block_or_captcha,
    load_cookies,
    save_cookies,
    setup_response_monitor,
    simulate_human_behavior,
)
from utils.logger import get_logger
from utils.proxy_pool import ProxyInfo, get_proxy_pool

logger = get_logger(__name__)


# ============================================================================
# 数据读取
# ============================================================================

def _read_seller_ids_from_xlsx(xlsx_path: Path) -> List[str]:
    if not xlsx_path.exists():
        raise FileNotFoundError(f"找不到账号文件: {xlsx_path}")

    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    ws = wb.active
    ids: List[str] = []
    for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row:
            continue
        v = row[0]
        if v is None:
            continue
        s = str(v).strip()
        if not s:
            continue
        if not s.isdigit():
            logger.debug(f"[Data] 第 {i} 行非数字，已跳过: {s}")
            continue
        ids.append(s)
    wb.close()
    logger.info(f"[Data] 从 {xlsx_path.name} 读取 {len(ids)} 个店铺 ID")
    return ids


def read_seller_ids(xlsx_path: Path = ACCOUNT_FILE) -> List[str]:
    """
    读取店铺 ID 列表（data/account.xlsx A 列，纯数字）。
    主要供 captcha_handler 自测等场景使用；API 模式的店铺来源是请求参数。
    xlsx 不存在 / 无数据 → 返回空列表。
    """
    try:
        return _read_seller_ids_from_xlsx(xlsx_path)
    except FileNotFoundError as e:
        logger.error(f"[Data] 读店铺ID失败：{e}")
        return []


# ============================================================================
# 店铺输入解析（链接 / 纯数字 ID 统一入口）
# ============================================================================
_SELLER_ID_RE = re.compile(r"seller/(\d+)")


def _error_code_from_exception(exc: BaseException) -> ErrorCode:
    """把 Playwright/代理异常映射为类型化错误码（边界兜底）。"""
    msg = str(exc).lower()
    if "代理池" in msg or "预检" in msg or "no available proxy" in msg:
        return ErrorCode.POOL_EXHAUSTED
    if any(k in msg for k in ("socks", "proxy", "tunnel", "winerror 121",
                              "winerror 10054", "err_proxy", "err_tunnel")):
        return ErrorCode.PROXY_FAILED
    if "timeout" in msg or "超时" in msg:
        return ErrorCode.PAGE_TIMEOUT
    return ErrorCode.INTERNAL

def parse_store_input(store_input: str) -> str:
    """
    解析店铺输入：支持完整店铺链接或纯数字 seller_id。

    支持：
      - "https://www.walmart.com/seller/123456/cp/shopall"
      - "https://www.walmart.com/seller/123456"（任意路径）
      - "123456"

    返回纯数字 seller_id；无法解析时抛 ValueError。
    """
    s = (store_input or "").strip()
    if not s:
        raise ValueError("店铺输入为空")
    if s.isdigit():
        return s
    m = _SELLER_ID_RE.search(s)
    if m:
        return m.group(1)
    raise ValueError(f"无法从输入中解析沃尔玛店铺 ID: {store_input!r}（支持店铺链接或纯数字 ID）")


# ============================================================================
# 一站式采集入口（worker / CLI 用）
# ============================================================================
def run_store_collect(
    store_input: str,
    mode: str = "all",
    exclude_clothing: bool = False,
    max_pages: Optional[int] = None,
    download_images: bool = False,
    page_wait: Optional[float] = None,
    instance_cfg: Optional[Dict[str, Any]] = None,
    cancel_check: Optional[callable] = None,
    progress_cb: Optional[callable] = None,
    prefer_ip: Optional[str] = None,
    segment: Optional[str] = None,
    exclude_ips: Optional[list] = None,
    strategy: Optional[str] = None,
    country: Optional[str] = None,
    resume_page: int = 1,
) -> CollectOutcome:
    """
    采集单个店铺的全部商品（visit + collect 组合），返回结构化 CollectOutcome。

    参数:
        store_input     : 店铺链接或纯数字 seller_id
        mode            : "all" 全量商品 / "tagged" 仅带促销标签商品
        exclude_clothing: 是否跳过服装类商品（标题关键词判定）
        max_pages       : 最多翻页数；None=翻到空店为止（受 MAX_PAGES_PER_SHOP 兜底）
        download_images : 是否下载商品图片到本地
        page_wait       : 翻页间隔秒数；None=走配置 WAIT_BETWEEN_PAGES（90~120s 随机）。
                          传数值时带 ±10% 抖动（防固定间隔指纹）
        instance_cfg    : 浏览器实例配置 dict（instance_id/cdp_port/profile_dir）
        cancel_check    : 每页检查一次的可调用对象；返回 True 则抛 CollectCancelled
        progress_cb     : 页级进度回调 (page_num, product_count, total_hint)

    返回:
        CollectOutcome：ok / error_code / partial / missing_pages / empty_store /
        products；失败不抛异常（除输入非法仍抛 ValueError，保持旧行为）。
    """
    seller_id = parse_store_input(store_input)
    cfg = instance_cfg or WALMART_INSTANCES[0]
    visitor = WalmartShopVisitor(
        seller_id,
        instance_id=cfg["instance_id"],
        cdp_port=cfg["cdp_port"],
        profile_dir=cfg.get("profile_dir"),
    )
    visitor.cancel_check = cancel_check
    visitor.progress_cb = progress_cb
    visitor.prefer_ip = prefer_ip
    visitor.segment = segment
    visitor.exclude_ips = exclude_ips
    visitor.proxy_strategy = strategy
    visitor.country = country
    visitor.resume_page = max(1, int(resume_page or 1))
    started = time.time()
    products, ok, reason = visitor.collect(
        mode=mode,
        exclude_clothing=exclude_clothing,
        max_pages=max_pages,
        download_images=download_images,
        page_wait=page_wait,
    )
    cost = round(time.time() - started, 1)
    return CollectOutcome(
        products=products,
        ok=ok,
        reason=reason,
        error_code=visitor.error_code if not ok else ErrorCode.INTERNAL,
        partial=visitor.partial,
        missing_pages=list(visitor.missing_pages),
        empty_store=visitor.empty_store,
        cancelled=visitor.cancelled,
        cost_seconds=cost,
        pages_done=visitor.pages_done,
    )


# 出口 IP 校验缓存：同一代理 IP 在 TTL 内只做一次页面探测
# （旧实现每个任务 3 次 page.goto，纯浪费且增加行为暴露面）
_IP_VERIFY_CACHE: Dict[str, float] = {}
_IP_VERIFY_TTL = 600.0

# ============================================================================
# 单例浏览器管理器（基于真实 Chrome + CDP + playwright-stealth）
# ============================================================================
class BrowserInstance:
    """
    按 instance_id 管理独立浏览器实例（双开浏览器用）。
    每个实例绑定独立的 StealthBrowserManager（不同 CDP 端口 / user-data-dir）。
    """
    _registry: dict = {}
    _registry_lock = threading.Lock()

    def __init__(self, instance_id: str, cdp_port: int, profile_dir: str):
        from utils.stealth_browser import StealthBrowserManager
        self.instance_id = instance_id
        self.cdp_port = cdp_port
        self.profile_dir = profile_dir
        self._mgr = StealthBrowserManager.get_instance(cdp_port, profile_dir, instance_id)
        self._current_proxy: Optional[str] = None
        # 粘滞代理：当前实例正在使用的 IP（健康时跨任务续用，减少浏览器重启）
        self.sticky_proxy = None
        self.sticky_since: float = 0.0
        self.sticky_tasks: int = 0
        logger.info(f"[Browser] 实例 {instance_id} 绑定 cdp_port={cdp_port} profile={profile_dir}")

    def reset_sticky(self):
        """清空粘滞代理状态（换 IP / 关闭浏览器时调用）。"""
        self.sticky_proxy = None
        self.sticky_since = 0.0
        self.sticky_tasks = 0

    @classmethod
    def get(cls, instance_id: str = "default", cdp_port: int = 9222, profile_dir: Optional[str] = None) -> "BrowserInstance":
        with cls._registry_lock:
            if instance_id not in cls._registry:
                if profile_dir is None:
                    profile_dir = str(BROWSER_PROFILE_DIR)
                cls._registry[instance_id] = cls(instance_id, cdp_port, profile_dir)
            return cls._registry[instance_id]

    @property
    def manager(self):
        return self._mgr

    def ensure_proxy(self, proxy_server: Optional[str]):
        if self._current_proxy != proxy_server:
            self._mgr.ensure_chrome(proxy_server)
            self._current_proxy = proxy_server

    def close(self):
        self._mgr.close()
        logger.info(f"[Browser] CDP 连接已关闭 (instance={self.instance_id})")

    def shutdown(self):
        self._mgr.shutdown()
        self._current_proxy = None
        self.reset_sticky()
        # 释放该实例独占的 IP 租借（浏览器已关闭，别的实例可以接管）
        try:
            from utils.ss_proxy_manager import SSProxyManager
            SSProxyManager.get().release_by_holder(self.instance_id)
        except Exception:
            pass
        with BrowserInstance._registry_lock:
            if self.instance_id in BrowserInstance._registry:
                del BrowserInstance._registry[self.instance_id]


# ============================================================================
# 单个店铺访问器
# ============================================================================
class WalmartShopVisitor:
    """
    单个店铺 ID 的访问流程：
        1. 创建带指纹伪装的 context（可选代理）
        2. 加载持久化 Cookie
        3. 访问店铺页
        4. 模拟人类行为
        5. 校验页面健康
        6. 失败自动重试（切换代理 / 换 UA）
    """

    def __init__(self, seller_id: str, instance_id: str = "default",
                 cdp_port: int = 9222, profile_dir: Optional[str] = None):
        self.seller_id = seller_id
        self.url = WALMART_SHOP_URL.format(seller_id=seller_id)
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.proxy: Optional[ProxyInfo] = None
        self.instance_id = instance_id
        self.cdp_port = cdp_port
        self.profile_dir = profile_dir or str(BROWSER_PROFILE_DIR)
        # ---- 采集参数（由 collect() 设置，visit() 内部采集时使用）----
        self._collect_mode: str = "all"
        self._collect_exclude_clothing: bool = False
        self._collect_max_pages: Optional[int] = None
        self._collect_download: bool = False
        self._collect_page_wait: Optional[float] = None
        # visit() 内部采集到的商品列表（collect() 的返回来源）
        self.collected_products: List[Dict[str, Any]] = []
        # ---- 结构化结果（优化计划书 §3.2）----
        self.error_code: ErrorCode = ErrorCode.INTERNAL
        self.partial: bool = False
        self.missing_pages: List[int] = []
        self.empty_store: bool = False
        self.cancelled: bool = False
        self.pages_done: int = 0
        self.cancel_check = None       # () -> bool，页间检查
        self.progress_cb = None        # (page_num, product_count, total_hint)
        self.hard_stop = False         # 命中 Arkose/reCAPTCHA/锁号：不再重试
        self.slow_factor = 1.0         # L0 降速倍率（失败后加大翻页间隔，不换 IP）
        self.prefer_ip = None
        self.segment = None
        self.exclude_ips = None
        self.proxy_strategy = None
        self.country = None
        self.resume_page = 1

    # ------------------------------------------------------------------ 采集入口
    def collect(
        self,
        mode: str = "all",
        exclude_clothing: bool = False,
        max_pages: Optional[int] = None,
        download_images: bool = False,
        page_wait: Optional[float] = None,
        max_retry: int = MAX_RETRY_PER_ID,
    ) -> Tuple[List[Dict[str, Any]], bool, str]:
        """
        访问店铺页并采集商品（visit + 采集 组合入口）。

        参数:
            mode            : "all" 全量商品 / "tagged" 仅带促销标签商品
            exclude_clothing: 是否跳过服装类商品
            max_pages       : 最多翻页数；None=翻到空店为止（MAX_PAGES_PER_SHOP 兜底）
            download_images : 是否下载商品图片到本地
            page_wait       : 翻页间隔秒；None=配置默认（90~120s 随机）
            max_retry       : 页面访问最大重试次数

        返回:
            (products, ok, reason) — ok=False 时 products 为空列表
        """
        self._collect_mode = mode
        self._collect_exclude_clothing = exclude_clothing
        self._collect_max_pages = max_pages
        self._collect_download = download_images
        self._collect_page_wait = page_wait
        self.collected_products = []
        self.error_code = ErrorCode.INTERNAL
        self.partial = False
        self.missing_pages = []
        self.empty_store = False
        self.cancelled = False
        self.pages_done = 0
        ok, reason = self.visit(max_retry=max_retry)
        return self.collected_products, ok, reason

    def _run_collect(self):
        """visit() 成功路径内部调用：按 collect() 存好的参数采集商品。

        异常不再被吞掉（旧实现会让"提取失败"变成成功的空结果）：
        - CollectCancelled 原样上抛（页间取消，已采部分保留在 collected_products）；
        - 其他异常包装为 EXTRACT_FAILED；
        - 提取到 0 商品且不是官方空店态 → EXTRACT_FAILED（可能是选择器失效）。
        """
        try:
            self.collected_products = self.collect_products(
                mode=self._collect_mode,
                exclude_clothing=self._collect_exclude_clothing,
                max_pages=self._collect_max_pages,
                download_images=self._collect_download,
                page_wait=self._collect_page_wait,
                resume_page=getattr(self, "resume_page", 1),
            )
        except CollectCancelled:
            raise
        except CollectError:
            # 结构化错误（如 CAPTCHA_FAILED）原样上抛：调用方按错误码换 IP 快重试
            raise
        except Exception as e:
            logger.error(
                f"[Collect] seller={self.seller_id} 采集异常（访问成功但采集失败）: {e}",
                exc_info=True,
            )
            raise CollectError(ErrorCode.EXTRACT_FAILED,
                               f"{type(e).__name__}: {e}",
                               list(self.collected_products),
                               list(self.missing_pages)) from e

        if not self.collected_products and not self.empty_store:
            # tagged 模式 / 排除服装时 0 商品是合法结果（过滤后为空）；
            # all 模式 0 商品才视为提取失败（可能是页面结构变化或渲染未完成）。
            if self._collect_mode == "all" and not self._collect_exclude_clothing:
                raise CollectError(ErrorCode.EXTRACT_FAILED,
                                   "extracted 0 products（疑似页面结构变化或渲染未完成）",
                                   [], list(self.missing_pages))

    # ------------------------------------------------------------------ 主入口
    def visit(self, max_retry: int = MAX_RETRY_PER_ID) -> Tuple[bool, str]:
        """
        访问店铺页，成功返回 (True, 状态)；失败返回 (False, 原因)。
        流程:
            1. 打开 context（含代理）→ 校验出口IP
            2. 访问店铺页
            3. 检测页面状态:
               - ok          → 成功
               - captcha     → 两阶段验证码处理（最多2次）
                               失败2次 → 关闭浏览器 → 休息60s → 换IP → 重试
               - blocked     → 换IP重试
            4. 超时/异常 → 换IP重试
        """
        attempt = 0
        last_reason = "unknown"
        # ---- Task 5 新增：captcha 连续失败计数（用于 2 次后强制刷新指纹）----
        captcha_fail_count = 0

        while attempt < max_retry:
            if getattr(self, "hard_stop", False):
                last_reason = "hard_stop"
                self.error_code = ErrorCode.HARD_STOP
                break
            attempt += 1
            logger.info(
                f"[Visit] seller={self.seller_id} attempt={attempt}/{max_retry} url={self.url}"
            )

            try:
                self._open_context()
                # ---- IP 校验：确认代理生效 ----
                self._verify_ip()
                # ---- 注入预热令牌，降低验证码触发概率 ----
                self._try_inject_warmup_token()
                # ---- 访问店铺页 ----
                self._goto_shop()
                self._simulate_and_check()
                status, snippet = detect_block_or_captcha(self.page)

                if status == "ok":
                    # ---- Task 3 延时复检：Walmart 风控拦截页 3-4 秒后才被 JS
                    #      替换为纯文案页（"hang on you're so close to the season's..."），
                    #      首次检测为 ok 时不立即采集，等待 6-10s 后复检一次 ----
                    time.sleep(random.uniform(6, 10))
                    recheck_status, recheck_snippet = detect_block_or_captcha(self.page)
                    if recheck_status == "blocked":
                        logger.warning(
                            f"[Visit] seller={self.seller_id} 检测到 bot wall 拦截页（延时复检）"
                            f" snippet={recheck_snippet[:120]!r}"
                        )
                        # bot wall 纯文案拦截页：IP 污染严重，专用 4 小时冷却；
                        # 未命中则保持既有 blocked 行为（切代理并跳过此店铺）
                        if any(k in (recheck_snippet or "").lower()
                               for k in ("so close to the season", "season's must-haves", "you're so close")):
                            self.error_code = ErrorCode.BOT_WALL
                            self._on_fail_bot_wall()
                            self._ladder_note("BOT_WALL", recheck_snippet or "")
                        else:
                            self.error_code = ErrorCode.BLOCKED
                            self._on_fail(switch_proxy=True, ladder_code="BLOCKED",
                                          ladder_snippet=recheck_snippet or "")
                        return False, "blocked"
                    elif recheck_status == "captcha":
                        logger.warning(
                            f"[Visit] seller={self.seller_id} 延时复检触发验证码"
                            f" snippet={recheck_snippet[:120]!r}，按 blocked 处理返回"
                        )
                        # 避免同一次 attempt 内递归进入验证码解算，直接按失败处理
                        self.error_code = ErrorCode.CAPTCHA_FAILED
                        self._on_fail(switch_proxy=True, ladder_code="CAPTCHA_FAILED",
                                      ladder_snippet=recheck_snippet or "",
                                      captcha=True)
                        return False, "captcha_after_recheck"
                    # 二次结果仍为 ok / unknown：继续采集（先采集，成功后才落 Cookie/统计）
                    self._run_collect()
                    self._on_success()
                    return True, "ok"

                elif status == "captcha":
                    from config.settings import settings as _solve_cfg
                    if not _solve_cfg.captcha_solve:
                        # 用户策略：验证码不尝试解算，直接关页面换 IP，任务回队从头采
                        logger.warning(
                            f"[Visit] seller={self.seller_id} 触发验证码"
                            "（captcha_solve=0，直接放弃并换 IP）"
                        )
                        self.error_code = ErrorCode.CAPTCHA_FAILED
                        self._on_fail(switch_proxy=True,
                                      ladder_code="CAPTCHA_FAILED",
                                      ladder_snippet="captcha_no_solve",
                                      captcha=True)
                        if getattr(self, "hard_stop", False):
                            self.error_code = ErrorCode.HARD_STOP
                        return False, "captcha_skip"
                    # 首次遇到验证码，尝试解算
                    if captcha_fail_count == 0 and attempt <= 1:
                        try:
                            from browser.captcha_handler import handle_captcha
                            logger.warning(
                                f"[Visit] seller={self.seller_id} 触发验证码，尝试解算..."
                            )
                            result = handle_captcha(self.page)
                            if result in ("passed", "skipped"):
                                logger.info(
                                    f"[Visit] 验证码解算成功 ({result})，继续采集"
                                )
                                self._run_collect()
                                self._on_success()
                                return True, "ok"
                        except Exception as e:
                            logger.warning(f"[Visit] 验证码解算异常: {e}")

                    captcha_fail_count += 1

                    # 连续失败2次 → 跳过此店铺，换下一个
                    if captcha_fail_count >= 2:
                        logger.warning(
                            f"[Visit] seller={self.seller_id} 验证码连续失败 {captcha_fail_count} 次，"
                            f"跳过此店铺"
                        )
                        last_reason = "captcha_skip_shop"
                        self.error_code = ErrorCode.CAPTCHA_FAILED
                        # 关浏览器（_on_fail 内部统一记阶梯，避免重复计数）
                        self._on_fail(switch_proxy=True, ladder_code="CAPTCHA_FAILED",
                                      ladder_snippet="captcha_skip_shop")
                        return False, last_reason

                    logger.warning(
                        f"[Visit] seller={self.seller_id} 触发验证码 attempt={attempt}，"
                        f"旧 IP 冷却并换新 IP 重试"
                    )
                    last_reason = "captcha_skip"
                    self.error_code = ErrorCode.CAPTCHA_FAILED

                    # 旧 IP 记验证码冷却（2 小时），再关闭浏览器换新 IP。
                    # 新 IP 会自动套用其固定身份档案（指纹 + 专属 Cookie 罐）。
                    self._on_fail_captcha()
                    self._ladder_note("CAPTCHA_FAILED", "captcha_skip")
                    if getattr(self, "hard_stop", False):
                        last_reason = "hard_stop"
                        self.error_code = ErrorCode.HARD_STOP
                        break
                    self._switch_proxy_restart_chrome()
                    time.sleep(random.uniform(*WAIT_BETWEEN_RETRY))
                    continue

                else:  # blocked 或 unknown
                    last_reason = status
                    logger.warning(
                        f"[Visit] seller={self.seller_id} 页面异常 status={status} "
                        f"snippet={snippet[:80]!r}"
                    )
                    # bot wall 纯文案拦截页：IP 污染严重，专用 4 小时冷却；
                    # 未命中则保持既有行为（切代理并跳过快重试，直接换下一个店铺）
                    if any(k in (snippet or "").lower()
                           for k in ("so close to the season", "season's must-haves", "you're so close")):
                        self.error_code = ErrorCode.BOT_WALL
                        self._on_fail_bot_wall()
                        self._ladder_note("BOT_WALL", snippet or "")
                    else:
                        self.error_code = ErrorCode.BLOCKED
                        self._on_fail(switch_proxy=True, ladder_code="BLOCKED",
                                      ladder_snippet=snippet or "")
                    return False, last_reason

            except CollectCancelled:
                self.cancelled = True
                self.error_code = ErrorCode.CANCELLED
                logger.info(f"[Visit] seller={self.seller_id} 收到取消请求，停止采集")
                return False, "cancelled"
            except CollectError as e:
                self.error_code = e.code
                if e.partial_products:
                    self.collected_products = e.partial_products
                for p in e.missing_pages:
                    if p not in self.missing_pages:
                        self.missing_pages.append(p)
                self.partial = bool(self.missing_pages or self.collected_products)
                logger.warning(
                    f"[Visit] seller={self.seller_id} 采集失败 {e.code.value}: {e.detail}")
                return False, f"{e.code.value}: {e.detail}"
            except PWTimeout as e:
                last_reason = f"timeout: {str(e)[:120]}"
                self.error_code = ErrorCode.PAGE_TIMEOUT
                logger.error(f"[Visit] seller={self.seller_id} 超时: {e}")
                # 超时属网络/代理层，不计入反爬阶梯（避免假熔断）
                self._on_fail(switch_proxy=True, ladder_code="")
                time.sleep(random.uniform(*WAIT_BETWEEN_RETRY))
            except PWError as e:
                last_reason = f"pwerror: {str(e)[:120]}"
                self.error_code = _error_code_from_exception(e)
                logger.error(f"[Visit] seller={self.seller_id} Playwright 错误: {e}")
                self._on_fail(switch_proxy=True, ladder_code="")
                time.sleep(random.uniform(*WAIT_BETWEEN_RETRY))
            except Exception as e:
                last_reason = f"error: {type(e).__name__}: {str(e)[:120]}"
                self.error_code = ErrorCode.INTERNAL
                logger.exception(f"[Visit] seller={self.seller_id} 未知异常")
                self._on_fail(switch_proxy=True, ladder_code="")
                time.sleep(random.uniform(*WAIT_BETWEEN_RETRY))
            finally:
                self._close_context()

        return False, last_reason

    # ------------------------------------------------------------------ 内部
    def _detect_empty_store(self) -> bool:
        """
        检测 Walmart 店面前置页面是否出现 "There are no results in this store" 空态：
          <h2 class="mt0 tc fw7 f-subheadline-m mb4-m f1" style="...">
            There are no results in this store
          </h2>
        命中即认为此店铺空店，直接跳过翻页（不必再跑 5 页）。
        """
        if not self.page:
            return False
        try:
            # 优先用用户给定的精确 class 组合匹配（class 里是空格分隔的一组原子类名，CSS 多类选择器）
            h2 = self.page.query_selector("h2.mt0.tc.fw7.f-subheadline-m.mb4-m.f1")
            if h2 is not None:
                txt = (h2.inner_text() or "").strip()
                if "there are no results in this store" in txt.lower():
                    logger.info(
                        f"[Collect] seller={self.seller_id} 检测到空店（h2.mt0.tc.fw7 空态文案命中），"
                        "不再翻页"
                    )
                    return True
            # 兜底：整页文本里搜关键词（怕后续前端改 class 但保留文案）
            page_txt = (self.page.text_content("body") or "").lower()
            if "there are no results in this store" in page_txt:
                logger.info(
                    f"[Collect] seller={self.seller_id} 检测到空店（全页文本空态命中），不再翻页"
                )
                return True
        except Exception:
            return False
        return False

    def _open_context(self):
        """
        创建 context（真实 Chrome + CDP + playwright-stealth）。
        代理在 Chrome 启动时通过 --proxy-server 指定（非 context 级别）。
        """
        bs = BrowserInstance.get(self.instance_id, self.cdp_port, self.profile_dir)
        from utils.ss_proxy_manager import SSProxyManager
        ss_mgr = SSProxyManager.get()
        pool = get_proxy_pool()

        # ---- 1) 粘滞复用：当前实例租的 IP 健康时跨任务续用（减少 Chrome 重启）----
        sticky = getattr(bs, "sticky_proxy", None)
        now = time.time()
        use_sticky = bool(
            sticky is not None
            and getattr(sticky, "remote_ip", None)
            and sticky.is_available()
            and ss_mgr.is_leased_to(sticky, self.instance_id)
            and bs.sticky_tasks < STICKY_MAX_TASKS
            and (now - bs.sticky_since) < STICKY_TTL_SECONDS
        )
        if use_sticky:
            self.proxy = sticky
            proxy_server = sticky.to_playwright().get("server")
            logger.info(
                f"[Visit] 粘滞复用 IP {sticky.remote_ip}（本 IP 已用 "
                f"{bs.sticky_tasks}/{STICKY_MAX_TASKS} 个任务）"
            )
        else:
            # ---- 2) 重新选 IP + TCP 预检 ----
            # 仅对当前选中的单个代理做一次 TCP 连接预检（非全池扫描，规避 GFW 风险）。
            # 不直连（直连必触发验证码）：5 个连续失败 → 等 60s 让池恢复 → 最多 3 轮；
            # 仍全失败则抛 PWError，由 visit() 重试或跳过本店铺（绝不降级直连）。
            MAX_PRECHECK = 5
            PRECHECK_ROUNDS = 3
            PRECHECK_ROUND_WAIT = 60
            proxy_server = None
            got_proxy = False
            for round_idx in range(PRECHECK_ROUNDS):
                for _ in range(MAX_PRECHECK):
                    # holder=实例 ID：该 IP 独占租借，其他 worker 不会撞同一 IP
                    self.proxy = pool.get(
                        holder=self.instance_id, prefer_ip=self.prefer_ip,
                        segment=self.segment, exclude_ips=self.exclude_ips,
                        strategy=self.proxy_strategy, country=self.country)
                    if self.proxy is None:
                        raise PWError("代理池未启用且无可用代理，拒绝直连（直连会触发验证码）")
                    if not hasattr(self.proxy, "remote_ip"):
                        # 非 SS 代理：不做 TCP 预检，直接用
                        proxy_server = self.proxy.to_playwright().get("server")
                        logger.debug(f"[Visit] 使用代理: {getattr(self.proxy, 'raw', self.proxy)}")
                        got_proxy = True
                        break
                    # SS 代理：TCP 预检（仅此一个，5s 超时）
                    if ss_mgr.health_check(self.proxy):
                        proxy_server = self.proxy.to_playwright().get("server")
                        logger.debug(
                            f"[Visit] SS 代理 TCP 预检通过: {self.proxy.remote_ip}:{self.proxy.remote_port}"
                            f" → 本地 {self.proxy.local_proxy}"
                        )
                        got_proxy = True
                        break
                    # 预检失败：4 小时冷却（恢复后排队列末尾），换下一个
                    logger.warning(
                        f"[Visit] SS 代理 TCP 预检失败，4 小时冷却并换下一个: "
                        f"{self.proxy.remote_ip}:{self.proxy.remote_port}"
                    )
                    pool.report_fail_precheck(self.proxy)
                if got_proxy:
                    break
                # 本轮 MAX_PRECHECK 个均失败
                avail = pool.available_count()
                if round_idx < PRECHECK_ROUNDS - 1:
                    logger.warning(
                        f"[Visit] 本轮 {MAX_PRECHECK} 个代理预检均失败（池中可用 {avail} 个），"
                        f"等待 {PRECHECK_ROUND_WAIT}s 后重试（第 {round_idx + 2}/{PRECHECK_ROUNDS} 轮）..."
                    )
                    time.sleep(PRECHECK_ROUND_WAIT)
                else:
                    # 3 轮全失败：抛 PWError（不直连），visit() 重试或跳过本店铺
                    raise PWError(
                        f"连续 {PRECHECK_ROUNDS} 轮（共 {MAX_PRECHECK * PRECHECK_ROUNDS} 次）"
                        f"代理预检均失败，无可用代理（拒绝直连）"
                    )
            # 记录粘滞会话起点
            bs.sticky_proxy = self.proxy
            bs.sticky_since = time.time()
            bs.sticky_tasks = 0

        # ---- 3) 按 IP 身份档案建 context（固定指纹 + 专属 Cookie 罐）----
        from utils.ip_identity import cookie_path as identity_cookie_path
        from utils.ip_identity import stealth_opts_for

        ip = getattr(self.proxy, "remote_ip", "") if self.proxy else ""
        _pc = getattr(self.proxy, "country", None) or self.country
        stealth_opts = stealth_opts_for(ip, country=_pc) if ip else None

        # 确保 Chrome 以指定代理运行（代理变化时重启 Chrome）
        bs.ensure_proxy(proxy_server)

        # 通过 CDP 连接获取/创建 context（同一 IP → 同一套指纹，stealth 自动应用）
        self.context = bs.manager.get_or_create_context(
            proxy=proxy_server, stealth_opts=stealth_opts, identity_ip=ip or None,
        )

        # 加载该 IP 专属 Cookie 罐（切换 IP 时 manager 已清掉 profile 残留 Cookie）
        if ip:
            load_cookies(self.context, path=identity_cookie_path(ip))
        else:
            load_cookies(self.context)

        # 复用已有页面或新建
        if self.context.pages:
            self.page = self.context.pages[0]
        else:
            self.page = self.context.new_page()
        self.page.set_default_timeout(PAGE_LOAD_TIMEOUT_MS)
        # 拦截图片/媒体/字体/样式资源：每页请求数从 100+ 降到个位数，
        # 加快加载、降低流量与行为暴露面（商品提取只依赖 DOM 文本/属性）
        self._install_resource_blocking()
        # 按当前代理 IP 的归属地时区联动浏览器（消除 IP/时区画像矛盾）
        self._apply_proxy_geo()
        # ---- 4) 一致性闸门：fail 直接阻断，不把脏指纹送到目标前 ----
        self._run_stealth_gate(ip)

    def _run_stealth_gate(self, ip: str) -> None:
        """碰目标前过一致性门。fail → 记软失败并抛 PWError（触发换 IP）。

        例外：闸门探针页走 https://example.com（about:blank 下
        deviceMemory/connection 为假阴性，逻辑正确但不能当通过用）。
        """
        try:
            from config.settings import settings as _settings
            if not bool(getattr(_settings, "gate_required", True)):
                return
        except Exception:
            pass
        gate_url = "https://example.com/"
        try:
            self.page.goto(gate_url, wait_until="domcontentloaded", timeout=15000)
        except Exception as e:
            logger.warning(f"[Gate] 探针页加载失败 {type(e).__name__}，按软失败继续")
            return
        try:
            from utils.ip_identity import get_identity
            from utils.stealth_gate import run_gate
            ident = get_identity(ip) if ip else None
            result = run_gate(self.page, identity=ident)
        except Exception as e:
            logger.warning(f"[Gate] 探针异常 {type(e).__name__}，按软失败继续")
            return
        if result.get("ok"):
            try:
                from utils.ip_identity import record_gate
                record_gate(ip, True, (result.get("detail") or {}).get("renderer"), [])
            except Exception:
                pass
            return
        failures = result.get("failures") or ["unknown"]
        try:
            from utils.ip_identity import record_gate
            record_gate(ip, False, (result.get("detail") or {}).get("renderer"),
                        list(failures))
        except Exception:
            pass
        logger.warning(
            f"[Gate] seller={self.seller_id} ip={ip} 门禁失败 {failures}，"
            "换 IP（脏指纹不碰目标）"
        )
        # 软失败计数（不直接冷却，避免单次探针抖动耗尽池子）
        if self.proxy:
            try:
                get_proxy_pool().report_fail(self.proxy)
            except Exception:
                pass
        try:
            from utils.ladder import note_gate_fail
            note_gate_fail(self.seller_id or "", ip or "")
        except Exception:
            pass
        from playwright.sync_api import Error as PWError
        raise PWError(f"stealth gate failed: {failures}")

    def _apply_proxy_geo(self):
        """用 CDP 把页面时区/语言覆盖为代理 IP 归属地的时区（en-US）。

        例：美国洛杉矶 IP → America/Los_Angeles，避免"美区 IP + 亚洲时区"特征。
        无 GeoIP 数据时跳过（不影响采集）。
        """
        if not self.proxy or not self.page:
            return
        try:
            from utils.proxy_geo import region_label, timezone_for
            ip = getattr(self.proxy, "remote_ip", "")
            # 身份档案里的时区优先（来自 GeoIP，生成后固定不变）
            tz = None
            if ip:
                try:
                    from utils.ip_identity import get_identity
                    tz = (get_identity(ip) or {}).get("timezone")
                except Exception:
                    tz = None
            tz = tz or timezone_for(ip)
            if not tz:
                return
            cdp = self.context.new_cdp_session(self.page)
            cdp.send("Emulation.setTimezoneOverride", {"timezoneId": tz})
            try:
                cdp.send("Emulation.setLocaleOverride", {"locale": "en-US"})
            except Exception:
                pass
            logger.info(
                f"[Geo] 代理 {ip}（{region_label(ip)}）→ 浏览器时区联动 {tz}"
            )
        except Exception as e:
            logger.debug(f"[Geo] 时区联动失败（忽略）: {type(e).__name__}: {e}")

    def _install_resource_blocking(self):
        """为当前 page 安装资源拦截（document/xhr/fetch/script 放行）。"""
        try:
            from config.walmart_config import BLOCK_ASSETS
            if not BLOCK_ASSETS:
                return
        except Exception:
            pass

        def _abort_heavy(route):
            try:
                rt = route.request.resource_type
                if rt in ("image", "media", "font", "stylesheet", "other"):
                    route.abort()
                else:
                    route.continue_()
            except Exception:
                try:
                    route.continue_()
                except Exception:
                    pass

        try:
            self.page.unroute("**/*")
        except Exception:
            pass
        try:
            self.page.route("**/*", _abort_heavy)
            logger.info("[Collect] 已启用资源拦截（图片/字体/样式/媒体）")
        except Exception as e:
            logger.debug(f"[Collect] 资源拦截安装失败: {e}")

    def _close_context(self):
        """
        清理 context 引用。
        CDP 模式下不关闭默认 context（关闭会导致后续无法复用），
        只清理引用，让下次 _open_context 复用同一 context。
        """
        # CDP 模式：不关闭 context，只清理页面引用
        self.context = None
        self.page = None

    def _goto_shop(self):
        """跳转到店铺页（带引荐链：search/落地 → 2-3 页 → 再碰接口）。

        直接裸跳 seller 页是爬虫形状；先过搜索/落地页暖引荐链，
        再进 shopall。失败只记 debug，不阻断主链路。
        """
        logger.info(f"[Goto] {self.url}")
        try:
            self.page.goto("https://www.walmart.com/search?q=home",
                           wait_until="domcontentloaded", timeout=30000)
            time.sleep(random.uniform(2.0, 5.0))
        except Exception as e:
            logger.debug(f"[Referrer] 搜索落地失败（忽略）: {type(e).__name__}")
        try:
            self.page.goto("https://www.walmart.com/cp/shopall",
                           wait_until="domcontentloaded", timeout=30000)
            time.sleep(random.uniform(2.0, 4.0))
        except Exception as e:
            logger.debug(f"[Referrer] shopall 落地失败（忽略）: {type(e).__name__}")
        self.page.goto(self.url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
        time.sleep(random.uniform(*WAIT_AFTER_LOAD))

    def _simulate_and_check(self):
        """模拟人类行为 + 等待关键元素出现"""
        # 等到 body 出现再继续
        try:
            self.page.wait_for_selector("body", timeout=10_000)
        except Exception:
            pass
        # 不执行鼠标移动/滚动（避免触发 CAPTCHA 机器人检测）
        # 二次等待让 JS 渲染完成
        time.sleep(random.uniform(1.0, 3.0))

    def _warmup_with_mouse_move(self, seconds: float):
        """令牌生效等待期：分段等待 + 偶尔移动鼠标（模拟人类等待）"""
        elapsed = 0.0
        while elapsed < seconds:
            chunk = min(random.uniform(1.0, 3.0), seconds - elapsed)
            time.sleep(chunk)
            elapsed += chunk
            # 偶尔移动鼠标（模拟人类无意识小动作）
            if random.random() < 0.6 and self.page:
                try:
                    mx = random.randint(200, 800)
                    my = random.randint(200, 600)
                    self.page.mouse.move(mx, my)
                except Exception:
                    pass

    def _dwell_with_human_behavior(self, seconds: float):
        """页面停留：随机滚动 + 鼠标移动，模拟真实用户浏览"""
        if not self.page:
            time.sleep(seconds)
            return
        elapsed = 0.0
        while elapsed < seconds:
            chunk = min(random.uniform(3.0, 8.0), seconds - elapsed)
            time.sleep(chunk)
            elapsed += chunk
            try:
                # 随机滚动
                if random.random() < 0.7:
                    delta = random.randint(150, 600)
                    self.page.mouse.wheel(0, delta)
                # 偶尔往回滚
                if random.random() < 0.2:
                    self.page.mouse.wheel(0, -random.randint(50, 200))
                # 鼠标随机移动
                if random.random() < 0.5:
                    mx = random.randint(100, 900)
                    my = random.randint(100, 700)
                    self.page.mouse.move(mx, my)
            except Exception:
                pass
        # 偶尔回到顶部
        try:
            self.page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
        except Exception:
            pass

    def collect_products(
        self,
        mode: str = "all",
        exclude_clothing: bool = False,
        max_pages: Optional[int] = None,
        download_images: bool = False,
        page_wait: Optional[float] = None,
        resume_page: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        翻页采集店铺商品，返回商品列表（不写数据库、不推 1688）。

        参数:
            mode            : "all" 全量商品 / "tagged" 仅带促销标签商品
            exclude_clothing: 跳过服装类商品（标题关键词判定）
            max_pages       : 最多翻页数；None/0=翻到空店为止（MAX_PAGES_PER_SHOP 兜底上限）
            download_images : 是否下载商品图片到本地（结果写回 local_image_path）
            page_wait       : 翻页间隔秒；None=配置默认（WAIT_BETWEEN_PAGES 90~120s 随机）。
                              传数值时带 ±10% 抖动。

        第1页已在 visit 中加载，从第2页开始翻页。
        前置/途中检测到 Walmart 官方空店态（"There are no results in this store"）即停止翻页。
        跨页按 (title, image_url) 去重。
        """
        from browser.product_extractor import (
            download_product_images,
            extract_products,
        )

        effective_max_pages = max_pages if (max_pages and max_pages > 0) else MAX_PAGES_PER_SHOP

        # ---- 前置空店检测（第一页就命中就不再翻页）----
        if self._detect_empty_store():
            self.empty_store = True
            return []

        all_products: List[Dict[str, Any]] = []
        seen_keys: set = set()
        no_new_streak = 0

        # 会话形状：单会话 2-15 分钟 / 15-120 动作；超预算优雅收尾
        from utils.session import SessionBudget
        try:
            from config.settings import settings as _st
            budget = SessionBudget.new(
                min_seconds=_st.session_min_seconds,
                max_seconds=_st.session_max_seconds,
                min_actions=_st.session_min_actions,
                max_actions=_st.session_max_actions,
            )
        except Exception:
            budget = SessionBudget.new()
        logger.info(
            f"[Session] seller={self.seller_id} 预算 "
            f"{budget.max_seconds:.0f}s/{budget.max_actions} 动作")
        # 活跃对齐：目标时区深夜连续翻页是机器特征（默认只告警）
        try:
            from config.settings import settings as _st
            from utils.session import is_active_window
            _tz = None
            if self.proxy:
                from utils.ip_identity import get_identity
                _tz = (get_identity(getattr(self.proxy, "remote_ip", "")) or {}).get("timezone")
            if _tz and not is_active_window(_tz, _st.active_hours_start, _st.active_hours_end):
                _msg = (f"[Session] 目标时区 {_tz} 当前不在白天窗口 "
                        f"({_st.active_hours_start}-{_st.active_hours_end}点)")
                if bool(getattr(_st, "active_hours_enforce", False)):
                    from core.errors import CollectError, ErrorCode
                    raise CollectError(ErrorCode.BLOCKED, _msg)
                logger.warning(_msg + "，仅告警继续")
        except Exception as _e:
            from core.errors import CollectError as _CE
            if isinstance(_e, _CE):
                raise
            logger.debug(f"[Session] 活跃窗口检查跳过: {_e}")

        for page_num in range(max(1, int(resume_page or 1)), effective_max_pages + 1):
            if self._cancel_requested():
                self.partial = bool(self.missing_pages)
                raise CollectCancelled(list(all_products), list(self.missing_pages))
            if budget.exhausted():
                logger.info(
                    f"[Session] 会话预算用尽（{budget.reason()}），"
                    f"{budget.summary()}，优雅收尾保留已采 {len(all_products)} 条")
                break
            logger.info(
                f"[Collect] seller={self.seller_id} page={page_num}/{effective_max_pages}"
                f" mode={mode}"
            )
            # 页级代理重试：代理/SOCKS 失败时换代理重试当前页（不丢页）
            MAX_PAGE_PROXY_SWITCHES = 2
            page_proxy_retries = 0
            page_total_hint = 0

            def _try_switch_for_proxy_fail(exc):
                """翻页遇到疑似代理失败：温和累计失败 + 换代理。返回是否应重试本页。"""
                nonlocal page_proxy_retries
                if page_proxy_retries >= MAX_PAGE_PROXY_SWITCHES or not self._is_proxy_failure(exc):
                    return False
                page_proxy_retries += 1
                logger.warning(
                    f"[Collect] page={page_num} 疑似代理失败({type(exc).__name__}): {str(exc)[:120]}，"
                    f"换代理重试本页 ({page_proxy_retries}/{MAX_PAGE_PROXY_SWITCHES})"
                )
                # 温和累计失败（report_fail 达阈值才冷却），避免软失败立即冷却耗尽代理池
                if self.proxy:
                    try:
                        get_proxy_pool().report_fail(self.proxy)
                    except Exception:
                        pass
                return self._switch_proxy_restart_chrome()

            while True:
                try:
                    # 第2页起：翻页前随机等待 + URL 参数导航
                    if page_num > 1:
                        if page_wait:
                            # 调用方指定间隔：±10% 抖动（避免固定间隔指纹）
                            wait = page_wait * random.uniform(0.9, 1.1)
                        else:
                            wait = random.uniform(*WAIT_BETWEEN_PAGES)
                        # L0 降速倍率（失败后加大间隔，不换 IP）
                        if self.slow_factor > 1.0:
                            wait *= self.slow_factor
                            logger.info(f"[L0] 降速生效 ×{self.slow_factor:.2f}")
                        logger.info(f"[Collect] 翻页前等待 {wait:.1f}s")
                        # 纯等待，不移动鼠标（避免触发机器人检测）；分段检查取消
                        if not self._interruptible_sleep(wait):
                            raise CollectCancelled(list(all_products),
                                                   list(self.missing_pages))

                        page_url = f"{self.url}?page={page_num}"
                        logger.info(f"[Collect] 导航到 {page_url}")
                        self.page.goto(
                            page_url,
                            wait_until="domcontentloaded",
                            timeout=PAGE_LOAD_TIMEOUT_MS,
                        )
                        time.sleep(random.uniform(*WAIT_AFTER_LOAD))
                        try:
                            self.page.wait_for_selector("body", timeout=10_000)
                        except Exception:
                            pass

                    # 先检测页面状态（不滑动、不移动鼠标，避免触发 CAPTCHA 检测）
                    status, _ = detect_block_or_captcha(self.page)
                    if status == "captcha":
                        # 用户策略：验证码不解算、不跳过续采；直接放弃本次任务，
                        # worker 立即回队 → 新 IP 从头重采（已采部分保留做兜底）
                        logger.warning(
                            f"[Collect] page={page_num} 触发验证码，"
                            "放弃本次任务，换 IP 从头重采"
                        )
                        self.error_code = ErrorCode.CAPTCHA_FAILED
                        self.partial = True
                        self._on_fail(switch_proxy=True,
                                      ladder_code="CAPTCHA_FAILED",
                                      ladder_snippet="captcha_abort",
                                      captcha=True)
                        code = (ErrorCode.HARD_STOP
                                if getattr(self, "hard_stop", False)
                                else ErrorCode.CAPTCHA_FAILED)
                        raise CollectError(code, f"captcha on page {page_num}",
                                           list(all_products),
                                           list(self.missing_pages))

                    if status == "blocked":
                        logger.warning(f"[Collect] page={page_num} 被封禁，跳过该页")
                        self.missing_pages.append(page_num)
                        break

                    # 空店检测：翻到某一页若出现 "There are no results in this store"，
                    # 立即结束翻页（不必跑后续 page）
                    if self._detect_empty_store():
                        # 用一个可识别哨兵让外层 for 也 break
                        self.empty_store = True
                        self._stop_collect_pages = True
                        break

                    # 提取商品（all=全量 / tagged=带促销标签；SSR JSON 优先）
                    products = extract_products(
                        self.page, self.seller_id, page_num,
                        mode=mode, exclude_clothing=exclude_clothing,
                    )
                    page_total_hint = int(getattr(products, "total_count", 0) or 0)
                    if products:
                        # 跨页去重：按 (title, image_url)
                        new_products = [
                            p for p in products
                            if (p.get("title", ""), p.get("image_url", "")) not in seen_keys
                        ]
                        for p in new_products:
                            seen_keys.add((p.get("title", ""), p.get("image_url", "")))

                        if download_images and new_products:
                            img_ok, img_fail = download_product_images(new_products)
                            logger.info(
                                f"[Collect] page={page_num} 图片下载 ok={img_ok} fail={img_fail}"
                            )
                        all_products.extend(new_products)
                        if new_products:
                            no_new_streak = 0
                        else:
                            no_new_streak += 1
                        logger.info(
                            f"[Collect] page={page_num} 提取 {len(products)} 个商品"
                            f"（去重后新增 {len(new_products)}，累计 {len(all_products)}）"
                        )
                        # 连续两页全是重复商品：分页参数失效/站点回退，停止避免空转
                        if no_new_streak >= 2:
                            logger.warning(
                                f"[Collect] seller={self.seller_id} 连续 {no_new_streak} 页无新增"
                                f"（疑似分页参数失效），停止翻页")
                            self._stop_collect_pages = True
                        # SSR 给出店铺总数时，达到总数即停止翻页（省掉空页请求）
                        if page_total_hint and len(all_products) >= page_total_hint:
                            logger.info(
                                f"[Collect] seller={self.seller_id} 已覆盖总数 "
                                f"{page_total_hint}，停止翻页")
                            self._stop_collect_pages = True
                    else:
                        logger.info(f"[Collect] page={page_num} 无商品")
                    # 本页成功，进入下一页
                    break

                except PWError as e:
                    # PWTimeout 是 PWError 子类，一并在此捕获
                    if _try_switch_for_proxy_fail(e):
                        continue  # 已换代理，重试当前页
                    logger.error(f"[Collect] page={page_num} Playwright 错误: {e}")
                    self.missing_pages.append(page_num)
                    break  # 非代理类错误或已达换代理上限，跳过本页
                except Exception as e:
                    if _try_switch_for_proxy_fail(e):
                        continue
                    logger.error(f"[Collect] page={page_num} 采集异常: {e}")
                    self.missing_pages.append(page_num)
                    break

            self.pages_done = page_num
            budget.tick(1)
            if self.progress_cb is not None:
                try:
                    self.progress_cb(page_num, len(all_products), page_total_hint or None)
                except Exception:
                    pass

            # ---- 翻页途中命中的空态：立即停止后续 page（否则会继续跑后续页）----
            if getattr(self, '_stop_collect_pages', False):
                self._stop_collect_pages = False
                break

        self.partial = bool(self.missing_pages)
        logger.info(
            f"[Collect] seller={self.seller_id} 共采集 {len(all_products)} 个商品"
            f"{'（部分页缺失: %s）' % self.missing_pages if self.missing_pages else ''}"
        )
        return all_products

    def _on_success(self):
        """成功：写回该 IP 专属 Cookie 罐 + 通知代理池 + 累积粘滞计数"""
        ip = getattr(self.proxy, "remote_ip", "") if self.proxy else ""
        if self.context:
            if ip:
                from utils.ip_identity import cookie_path as identity_cookie_path
                save_cookies(self.context, path=identity_cookie_path(ip))
            else:
                save_cookies(self.context)
        if self.proxy:
            get_proxy_pool().report_success(self.proxy)
        if ip:
            try:
                from utils.ip_identity import record_result
                record_result(ip, True)
            except Exception:
                pass
            try:
                from utils.ladder import note_outcome
                note_outcome(self.seller_id or "", ip, ok=True, code="ok")
            except Exception:
                pass
            bs = BrowserInstance._registry.get(self.instance_id)
            if bs is not None:
                bs.sticky_tasks = getattr(bs, "sticky_tasks", 0) + 1
        logger.info(f"[Visit] ✅ seller={self.seller_id} 访问成功")

    def _ladder_note(self, code: str, snippet: str = "") -> Dict[str, object]:
        """失败记账 → 阶梯/熔断。返回 stop=True 时调用方直接停。"""
        try:
            from utils.ladder import note_outcome
            ip = getattr(self.proxy, "remote_ip", "") if self.proxy else ""
            return dict(note_outcome(self.seller_id or "", ip or "",
                                     ok=False, code=code, snippet=snippet)
                        or {})
        except Exception:
            return {"quarantined": False, "quit_target": False, "stop": False}

    def _on_fail(self, switch_proxy: bool = True, ladder_code: str = "BLOCKED",
                 ladder_snippet: str = "", captcha: bool = False):
        """失败：通知代理池 + 记录身份统计（下次 _open_context 自动换 IP）"""
        if self.proxy:
            if captcha:
                get_proxy_pool().report_fail_captcha(self.proxy)
            else:
                get_proxy_pool().report_fail(self.proxy)
            ip = getattr(self.proxy, "remote_ip", "")
            if ip:
                try:
                    from utils.ip_identity import record_result
                    record_result(ip, False)
                except Exception:
                    pass
                # L1：清本 IP Cookie 罐（令牌可能已脏），保留档案指纹/seed
                if ladder_code in ("CAPTCHA_FAILED", "BLOCKED", "BOT_WALL", "GATE_FAIL"):
                    try:
                        from utils.ip_identity import cookie_path
                        cookie_path(ip).unlink(missing_ok=True)
                    except Exception:
                        pass
            # 软失败（未到冷却阈值）也连续 2 次后结束粘滞，避免死磕同一 IP
            if getattr(self.proxy, "fail_count", 0) >= 2:
                bs = BrowserInstance._registry.get(self.instance_id)
                if bs is not None:
                    bs.reset_sticky()
        try:
            if ladder_code:
                note = self._ladder_note(ladder_code, ladder_snippet)
                if note.get("stop"):
                    self.hard_stop = True
                    logger.error(f"[Visit] seller={self.seller_id} 命中硬停（{ladder_code}），不再重试")
                # L0：反爬类软失败先降速（不换 IP），下一轮翻页间隔加大
                if ladder_code in ("BLOCKED", "CAPTCHA_FAILED", "BOT_WALL"):
                    self.slow_factor = min(4.0, self.slow_factor * 1.6)
                    logger.warning(f"[L0] 降速倍率 → ×{self.slow_factor:.2f}")
                if note.get("quarantined"):
                    logger.error(f"[L2/L3] seller={self.seller_id} 组合被弃，换出口/换 persona")
                if note.get("quit_target"):
                    logger.error(f"[L5] seller={self.seller_id} 目标已被弃，停止该店铺")
                    self.hard_stop = True
        except Exception:
            pass
        # 切换代理在下次 _open_context 中自然生效（粘滞失效 → 重新 get()）

    def _on_fail_captcha(self):
        """验证码失败：进入 2 小时冷却"""
        if self.proxy:
            get_proxy_pool().report_fail_captcha(self.proxy)
            logger.warning(
                f"[Cooling] 验证码失败 → 当前代理进入 2 小时冷却: {self.proxy.status_line() if hasattr(self.proxy, 'status_line') else self.proxy.raw}"
            )

    def _on_fail_try_again(self):
        """Please try again 失败：进入 3 小时冷却（最高优先级）"""
        if self.proxy:
            get_proxy_pool().report_fail_try_again(self.proxy)
            logger.warning(
                f"[Cooling] Please try again → 当前代理进入 3 小时冷却: {self.proxy.status_line() if hasattr(self.proxy, 'status_line') else self.proxy.raw}"
            )

    def _on_fail_bot_wall(self):
        """bot wall 拦截页失败：当前 IP 进入 4 小时专用冷却（IP 污染更严重）"""
        if self.proxy:
            get_proxy_pool().report_fail_bot_wall(self.proxy)
            logger.warning(
                f"[Visit] bot wall 拦截 → 当前 IP 冷却 {PROXY_BAN_SECONDS_AFTER_BOT_WALL:.0f}s"
                f" ({self.proxy.status_line() if hasattr(self.proxy, 'status_line') else self.proxy.raw})"
            )

    # ------------------------------------------------------------------ 代理失败识别与切换
    def _cancel_requested(self) -> bool:
        """页间取消检查（worker 注入：DB 取消标志 / 租约丢失）。"""
        cb = getattr(self, "cancel_check", None)
        if cb is None:
            return False
        try:
            return bool(cb())
        except Exception:
            return False

    def _interruptible_sleep(self, seconds: float, step: float = 5.0) -> bool:
        """可中断等待：每 step 秒检查一次取消；返回 False 表示已收到取消。"""
        end = time.time() + max(0.0, float(seconds))
        while True:
            if self._cancel_requested():
                return False
            remain = end - time.time()
            if remain <= 0:
                return True
            time.sleep(min(step, remain))

    _PROXY_FAILURE_KEYWORDS = (
        "socks", "proxy", "tunnel",
        "err_socks_connection_failed", "err_proxy", "err_tunnel",
        "winerror 121", "winerror 10054", "semaphore",
        "net::err_socks", "net::err_proxy", "net::err_timed_out",
    )

    @staticmethod
    def _is_proxy_failure(exc: BaseException) -> bool:
        """
        判断异常是否为代理/SOCKS 连接类失败。
        - PWTimeout 一律视为疑似代理失败（死代理最典型表现即超时）。
        - PWError / Exception：按消息关键字匹配 socks / proxy / tunnel / WinError 121 等。
        """
        if isinstance(exc, PWTimeout):
            return True
        msg = str(exc).lower()
        return any(kw in msg for kw in WalmartShopVisitor._PROXY_FAILURE_KEYWORDS)

    def _switch_proxy_restart_chrome(self) -> bool:
        """
        切换到新代理并重启 Chrome（用户约束：换 IP 必须先关浏览器）。
        从 collect_products 内 captcha 换 IP 逻辑抽取复用：
            1. 关闭 Chrome 进程
            2. 清理 browser_profile（避免 PerimeterX 缓存标记）
            3. 通过 SSProxyManager 取新代理（含健康检查）
            4. 用新代理启动 Chrome，重建 context/page
        返回是否切换成功。
        """
        try:
            bs = BrowserInstance.get(self.instance_id, self.cdp_port, self.profile_dir)
            # 1. 关闭浏览器
            logger.info("[SwitchProxy] 关闭浏览器准备换 IP...")
            bs.shutdown()
            bs = BrowserInstance.get(self.instance_id, self.cdp_port, self.profile_dir)

            # 2. 清理 browser_profile（避免 PerimeterX 缓存标记）
            import shutil
            profile_dir = Path(self.profile_dir)
            if profile_dir.exists():
                shutil.rmtree(profile_dir, ignore_errors=True)
                logger.info("[SwitchProxy] browser_profile 已清除")

            # 3. 取新代理（holder=实例 ID：自动释放旧 IP 租借，独占新 IP）
            # L2 同国换出口：熔断组合的 exit 加入排除，下次 get 自动跳过；
            # L3 persona 冻结：旧 IP 进 ladder 冻结名单，get 时一并排除。
            from utils.ss_proxy_manager import SSProxyManager
            exclude = list(self.exclude_ips or [])
            try:
                from utils.ladder import quarantined_exits as _qex
                for q in _qex(self.seller_id or ""):
                    if q and q not in exclude:
                        exclude.append(q)
            except Exception:
                pass
            old_ip = getattr(self.proxy, "remote_ip", "") if self.proxy else ""
            try:
                from utils.ladder import freeze_persona as _freeze
                if old_ip:
                    _freeze(old_ip)
            except Exception:
                pass
            new_proxy = SSProxyManager.get().get_proxy(
                strategy=self.proxy_strategy or "random", holder=self.instance_id,
                segment=self.segment, exclude_ips=exclude or None,
                country=self.country)
            if new_proxy is None:
                logger.warning("[SwitchProxy] 无可用代理，切换失败")
                return False

            logger.info(
                f"[SwitchProxy] 新代理: {new_proxy.remote_ip}:{new_proxy.remote_port}"
            )
            # 4. 用新代理启动 Chrome + 重建 context/page（新 IP → 新身份档案）
            from utils.ip_identity import cookie_path as identity_cookie_path
            from utils.ip_identity import stealth_opts_for

            ip = new_proxy.remote_ip
            proxy_server = new_proxy.to_playwright().get("server")
            bs.ensure_proxy(proxy_server)
            bs.sticky_proxy = new_proxy
            bs.sticky_since = time.time()
            bs.sticky_tasks = 0
            self.proxy = new_proxy
            _pc = getattr(new_proxy, "country", None) or self.country
            self.context = bs.manager.get_or_create_context(
                proxy=proxy_server,
                stealth_opts=stealth_opts_for(ip, country=_pc),
                identity_ip=ip,
            )
            load_cookies(self.context, path=identity_cookie_path(ip))
            if self.context.pages:
                self.page = self.context.pages[0]
            else:
                self.page = self.context.new_page()
            self.page.set_default_timeout(PAGE_LOAD_TIMEOUT_MS)
            self._install_resource_blocking()
            self._apply_proxy_geo()
            logger.info("[SwitchProxy] ✅ 换 IP 完成，已重建 context/page")
            return True
        except Exception as e:
            logger.error(f"[SwitchProxy] 换 IP 失败: {e}", exc_info=True)
            return False

    def _try_inject_warmup_token(self):
        """
        PerimeterX 预热令牌注入（历史特性，当前未启用）。

        原实现依赖后台预热器 PxvidWarmer；该组件已移除（当前令牌恒为空）。
        保留方法作为扩展点：如后续重新启用预热器，在此接入即可。
        """
        return False

    # IP 校验地址候选（多源软校验）：
    # 实测 api.ipify.org 在部分 SS 节点被重置 / curl 证书吊销检查挂起，
    # 不能把单一 ipify 失败当作"代理不可达"——最终判据交给沃尔玛页面本身。
    _IP_CHECK_URLS = (
        "http://ip-api.com/json",
        "https://ipinfo.io/json",
        "http://ifconfig.me/ip",
    )

    def _verify_ip(self):
        """
        校验出口 IP（诊断用途，软失败）。

        流程：
            1. 依次尝试多个 IP 查询源，正则提取 IPv4；
            2. 任一成功 → 记录日志（对比代理 IP）；
            3. 全部失败 → 仅告警并继续（不判定代理死亡，页面访问才是最终判据）。
        """
        if self.page is None:
            return
        proxy_ip = getattr(self.proxy, "remote_ip", "") if self.proxy else ""
        if proxy_ip:
            last = _IP_VERIFY_CACHE.get(proxy_ip, 0.0)
            if time.time() - last < _IP_VERIFY_TTL:
                logger.debug(f"[IP] {proxy_ip} 近期已校验，跳过出口IP探测")
                return
        ip = ""
        for url in self._IP_CHECK_URLS:
            try:
                self.page.goto(url, timeout=10_000)
                body = (self.page.inner_text("body", timeout=3000) or "").strip()
                m = re.search(r"\d{1,3}(?:\.\d{1,3}){3}", body)
                if m:
                    ip = m.group(0)
                    break
            except Exception as e:
                logger.debug(f"[IP] 校验源不可用 {url}: {type(e).__name__}: {str(e)[:80]}")
        if not ip:
            logger.warning(
                "[IP] 所有出口IP校验源均失败（部分节点会重置 ipify/ifconfig），"
                "继续访问目标页（页面加载结果才是最终判据）"
            )
        else:
            if hasattr(self.proxy, "remote_ip"):
                match = "✅" if ip == self.proxy.remote_ip else "⚠️"
                logger.info(f"[IP] {match} 出口IP={ip}  代理IP={self.proxy.remote_ip}")
                if ip == self.proxy.remote_ip:
                    _IP_VERIFY_CACHE[self.proxy.remote_ip] = time.time()
            else:
                logger.info(f"[IP] 出口IP={ip}")
        # 关键：校验导航超时后可能仍在后台进行，会打断随后的店铺页导航
        # （实测报错 Navigation is interrupted by another navigation），先停掉。
        try:
            self.page.stop()
        except Exception:
            pass

    def _cooldown_and_switch_ip(self, cooldown_seconds: float = None):
        """
        验证码失败后的冷却策略（用户要求：切换IP必须先关闭浏览器）:
            1. 完全关闭 Chrome 进程（释放该实例的 IP 租借）
            2. 不改动该 IP 的 Cookie 罐（令牌属于该 IP，冷却结束复用时继续使用）
            3. 休息 cooldown_seconds 秒（默认 60s）
            4. 下次 _open_context 会按粘滞/租借规则重新选 IP
            5. IP 冷却由代理池自行维护（2 小时 captcha / 3 小时 try_again）
        """
        if cooldown_seconds is None:
            from config.walmart_config import COOLDOWN_REST_SECONDS
            cooldown_seconds = COOLDOWN_REST_SECONDS
        logger.warning(
            f"[Cooldown] 验证码挑战失败，关闭 Chrome 并休息 {cooldown_seconds}s 后切换IP..."
        )
        # 完全关闭 Chrome 进程（新浏览器用新 IP；Cookie 罐按 IP 保留）
        try:
            BrowserInstance.get(self.instance_id, self.cdp_port, self.profile_dir).shutdown()
        except Exception:
            pass
        self.context = None
        self.page = None
        # 打印当前代理池状态
        try:
            pool = get_proxy_pool()
            logger.info(
                f"[Cooldown] 代理池状态: 总数={pool.size()} 可用={pool.available_count()}"
            )
        except Exception:
            pass
        time.sleep(cooldown_seconds)
        logger.info("[Cooldown] 休息结束，将使用新IP重试")

# ============================================================================
# 直接运行入口（单店采集自测）
# ============================================================================
if __name__ == '__main__':
    import json
    import sys
    # 用法: python -m browser.walmart_store <店铺链接或ID> [--mode all|tagged] [--max-pages N]
    if len(sys.argv) < 2:
        print('用法: python -m browser.walmart_store <店铺链接或ID> [--mode all|tagged] [--max-pages N]')
        sys.exit(1)
    store = sys.argv[1]
    _mode = 'all'
    _pages = None
    argv = sys.argv[2:]
    i = 0
    while i < len(argv):
        if argv[i] == '--mode' and i + 1 < len(argv):
            _mode = argv[i + 1]; i += 2
        elif argv[i] == '--max-pages' and i + 1 < len(argv):
            _pages = int(argv[i + 1]); i += 2
        else:
            i += 1
    outcome = run_store_collect(store, mode=_mode, max_pages=_pages)
    print(json.dumps({
        'ok': outcome.ok, 'reason': outcome.reason,
        'error_code': outcome.error_code.value,
        'partial': outcome.partial, 'missing_pages': outcome.missing_pages,
        'empty_store': outcome.empty_store,
        'seller_id': parse_store_input(store),
        'product_count': len(outcome.products),
        'products': outcome.products[:5],  # 自测只打印前 5 条
    }, ensure_ascii=False, indent=2))
