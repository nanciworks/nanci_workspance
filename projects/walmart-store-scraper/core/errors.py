"""类型化错误码 + 重试策略表（优化计划书 §3.2）。

采集核心 / worker 只按 ErrorCode 决策，不再匹配中英文错误子串。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional


class ErrorCode(str, Enum):
    INVALID_INPUT = "INVALID_INPUT"          # 输入不可解析：不可重试
    POOL_EXHAUSTED = "POOL_EXHAUSTED"        # 代理池暂时无可用 IP：延迟回队
    PROXY_PRECHECK = "PROXY_PRECHECK"        # 代理预检失败：换 IP 后重试
    PROXY_FAILED = "PROXY_FAILED"            # 代理/SOCKS 连接失败：换 IP 后重试
    CAPTCHA_FAILED = "CAPTCHA_FAILED"        # 验证码解算失败：换 IP 重试，IP 冷却 2h
    BOT_WALL = "BOT_WALL"                    # 纯文案 bot wall：IP 冷却 4h
    HARD_STOP = "HARD_STOP"                  # Arkose/reCAPTCHA/账号锁：直接停，不重试
    BLOCKED = "BLOCKED"                      # 其他拦截页
    PAGE_TIMEOUT = "PAGE_TIMEOUT"            # 页面超时
    EXTRACT_FAILED = "EXTRACT_FAILED"        # 提取失败/0 商品（可能是选择器失效）
    LEASE_LOST = "LEASE_LOST"                # 租约丢失（僵尸 worker 中止）
    CANCELLED = "CANCELLED"                  # 用户取消
    INTERNAL = "INTERNAL"                    # 未知异常


@dataclass(frozen=True)
class RetryPolicy:
    retryable: bool
    max_attempts: int = 3
    base_delay: float = 15.0
    max_delay: float = 300.0
    jitter: float = 0.2
    # POOL_EXHAUSTED 用代理池最早解封时间作为等待依据（worker 内特殊处理）
    use_pool_recovery: bool = False


# 每错误码的重试语义（可被环境变量整体覆盖 max_attempts：WALMART_MAX_ATTEMPTS）
POLICIES: Dict[ErrorCode, RetryPolicy] = {
    ErrorCode.INVALID_INPUT: RetryPolicy(False, max_attempts=1),
    ErrorCode.POOL_EXHAUSTED: RetryPolicy(True, max_attempts=6, base_delay=30.0,
                                          max_delay=600.0, use_pool_recovery=True),
    ErrorCode.PROXY_PRECHECK: RetryPolicy(True, max_attempts=3, base_delay=20.0),
    ErrorCode.PROXY_FAILED: RetryPolicy(True, max_attempts=3, base_delay=20.0),
    ErrorCode.CAPTCHA_FAILED: RetryPolicy(True, max_attempts=3, base_delay=60.0),
    ErrorCode.BOT_WALL: RetryPolicy(True, max_attempts=2, base_delay=180.0),
    ErrorCode.HARD_STOP: RetryPolicy(False, max_attempts=1),
    ErrorCode.BLOCKED: RetryPolicy(True, max_attempts=3, base_delay=60.0),
    ErrorCode.PAGE_TIMEOUT: RetryPolicy(True, max_attempts=3, base_delay=20.0),
    ErrorCode.EXTRACT_FAILED: RetryPolicy(True, max_attempts=3, base_delay=30.0),
    ErrorCode.LEASE_LOST: RetryPolicy(False, max_attempts=1),
    ErrorCode.CANCELLED: RetryPolicy(False, max_attempts=1),
    ErrorCode.INTERNAL: RetryPolicy(True, max_attempts=2, base_delay=30.0),
}

# 兼容历史：从旧 reason 字符串映射到错误码（仅在采集核心边界使用一次）
_REASON_KEYWORDS: List[tuple] = [
    ("captcha", ErrorCode.CAPTCHA_FAILED),
    ("验证码", ErrorCode.CAPTCHA_FAILED),
    ("bot wall", ErrorCode.BOT_WALL),
    ("hard_stop", ErrorCode.HARD_STOP),
    ("arkose", ErrorCode.HARD_STOP),
    ("recaptcha", ErrorCode.HARD_STOP),
    ("blocked", ErrorCode.BLOCKED),
    ("被封禁", ErrorCode.BLOCKED),
    ("timeout", ErrorCode.PAGE_TIMEOUT),
    ("超时", ErrorCode.PAGE_TIMEOUT),
    ("代理池", ErrorCode.POOL_EXHAUSTED),
    ("预检", ErrorCode.PROXY_PRECHECK),
    ("proxy", ErrorCode.PROXY_FAILED),
    ("socks", ErrorCode.PROXY_FAILED),
    ("取消", ErrorCode.CANCELLED),
]


def classify_reason(reason: str) -> ErrorCode:
    """旧字符串 reason → 错误码（边界兜底；新代码应直接给 code）。"""
    r = (reason or "").lower()
    for kw, code in _REASON_KEYWORDS:
        if kw in r:
            return code
    return ErrorCode.INTERNAL


class CollectError(Exception):
    """采集核心的结构化异常。

    partial_products：失败前已采集到的商品（允许 partial 保存）；
    missing_pages：已知缺失的页码。
    """

    def __init__(self, code: ErrorCode, detail: str = "",
                 partial_products: Optional[list] = None,
                 missing_pages: Optional[list] = None):
        self.code = code
        self.detail = detail or code.value
        self.partial_products = partial_products or []
        self.missing_pages = missing_pages or []
        super().__init__(f"{code.value}: {self.detail}")


class CollectCancelled(CollectError):
    """用户取消（终态 cancelled，已采部分按 partial 保存）。"""

    def __init__(self, partial_products: Optional[list] = None,
                 missing_pages: Optional[list] = None):
        super().__init__(ErrorCode.CANCELLED, "cancelled by user",
                         partial_products, missing_pages)


class LeaseLost(CollectError):
    """租约丢失：当前 worker 已不是合法持有者，必须立即停止。"""

    def __init__(self, detail: str = "lease lost"):
        super().__init__(ErrorCode.LEASE_LOST, detail)


def policy_for(code: ErrorCode, default_max_attempts: int = 3) -> RetryPolicy:
    p = POLICIES.get(code) or POLICIES[ErrorCode.INTERNAL]
    if p.max_attempts > default_max_attempts and code == ErrorCode.INTERNAL:
        return RetryPolicy(p.retryable, min(p.max_attempts, default_max_attempts),
                           p.base_delay, p.max_delay, p.jitter, p.use_pool_recovery)
    return p


def backoff_seconds(policy: RetryPolicy, attempt: int) -> float:
    """attempt 从 1 开始：base * 2^(attempt-1)，封顶 max_delay，带确定性抖动。"""
    import random
    raw = policy.base_delay * (2 ** max(0, attempt - 1))
    raw = min(raw, policy.max_delay)
    return raw * (1.0 + random.uniform(-policy.jitter, policy.jitter))
