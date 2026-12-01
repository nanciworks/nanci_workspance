"""统一配置（pydantic-settings，优化计划书 §3.5 / P2）。

- 单一事实来源：所有 WALMART_* 环境变量在这里声明、校验、给默认值；
- 非法值启动即报错，不再静默回退；
- 兼容：config/walmart_config.py 继续导出同名常量，旧代码 import 不用改。
"""
from __future__ import annotations

from typing import List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WALMART_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---- API ----
    api_host: str = "0.0.0.0"
    api_port: int = Field(8018, ge=1, le=65535)
    api_token: str = ""
    api_workers: int = Field(1, ge=1, le=16)
    serve_worker: bool = True
    # 非本地请求令牌桶：每分钟允许的提交次数（0=不限）
    rate_limit_per_min: int = Field(60, ge=0)
    # 安全：部署在反向代理后面时置 1。此时带 X-Forwarded-For 的请求
    # 一律视为非本地（必须 token），防止"反代把外部请求转成 loopback"绕过鉴权。
    trust_proxy: bool = False
    # 队列准入：pending 深度上限（0=不限）
    queue_max_depth: int = Field(1000, ge=0)

    # ---- 吞吐（千级/小时）----
    # 独立 HTTP worker 池：0=沿用旧行为（worker 绑定浏览器实例，上限=实例数）
    http_workers: int = Field(0, ge=0, le=64)
    # 同一 IP 两次任务之间的最小间隔（秒）；换 IP 不等待，复用才等待
    ip_reuse_interval_seconds: float = Field(30.0, ge=0.0)
    # 验证码是否尝试解算。默认关：检测到即放弃、关页、换 IP 从头重采
    captcha_solve: bool = False
    # 风控/代理类失败的立即回队等待（秒）
    fast_retry_min_seconds: float = Field(2.0, ge=0.0)
    fast_retry_max_seconds: float = Field(5.0, ge=0.0)
    # SS 本地中继上限（≈ 可并发出口 IP 数）：并发 worker 数不应超过它
    ss_max_relays: int = Field(24, ge=1, le=128)
    # 封禁 IP 早期探针：冷却期过后用单请求验证，干净即提前解封
    cooldown_probe: bool = True
    cooldown_probe_interval_seconds: float = Field(300.0, ge=30.0)
    cooldown_probe_min_age_seconds: float = Field(900.0, ge=60.0)
    cooldown_probe_max_per_hour: int = Field(20, ge=0)

    # ---- 队列 / 存储 ----
    queue_backend: str = "sqlite"
    redis_url: str = "redis://127.0.0.1:6379/0"
    result_backend: str = "auto"          # auto / file / redis
    result_ttl_days: int = Field(7, ge=0)

    # ---- 调度：租约 / 心跳 / 重试 ----
    lease_ttl_seconds: float = Field(120.0, ge=30.0)
    heartbeat_interval_seconds: float = Field(30.0, ge=5.0)
    max_attempts: int = Field(3, ge=1, le=10)
    worker_poll_interval: float = Field(3.0, ge=0.5)
    # 兼容旧代码：卡死自愈阈值（仅用于迁移期遗留 running 行）
    stale_timeout_minutes: int = Field(90, ge=1)
    drain_timeout_seconds: float = Field(120.0, ge=5.0)
    reaper_interval_seconds: float = Field(30.0, ge=5.0)
    worker_heartbeat_ttl_seconds: float = Field(120.0, ge=10.0)

    # ---- 任务节奏 / 缓存 ----
    cache_hours: float = Field(6.0, ge=0.0)
    task_gap_min: float = Field(15.0, ge=0.0)
    task_gap_max: float = Field(45.0, ge=0.0)
    block_assets: bool = True
    sticky_max_tasks: int = Field(5, ge=1)
    sticky_ttl_seconds: float = Field(1800.0, ge=0.0)
    task_max_requeue: int = Field(5, ge=0)
    task_requeue_max_wait: float = Field(600.0, ge=30.0)
    browser_idle_ttl_seconds: float = Field(600.0, ge=0.0)

    # ---- 回调 ----
    callback_retries: int = Field(3, ge=0)
    callback_retry_base: float = Field(10.0, ge=1.0)
    callback_secret: str = ""
    callback_allow_private: bool = False
    callback_timeout_seconds: float = Field(10.0, ge=1.0)

    # ---- 代理 ----
    proxy_enabled: bool = True
    proxy_strategy: str = "random"
    bot_wall_ban_seconds: float = 14400.0
    precheck_ban_seconds: float = 14400.0
    tunnel_ban_seconds: float = 1800.0
    # 多机：IP 租约/冷却共享（redis 后端时建议开启）
    distributed_leases: bool = False

    # ---- 浏览器 ----
    browser_backend: str = "subprocess"
    chrome_path: str = ""
    headless: bool = False

    # ---- 采集引擎 / 节奏 ----
    default_engine: str = "auto"          # auto / http / browser
    adaptive_pacing: bool = True
    http_page_wait: float = Field(10.0, ge=0.0)
    page_wait_floor: float = Field(5.0, ge=0.0)
    page_wait_cap: float = Field(180.0, ge=1.0)
    # 会话形状：对数正态间隔变异系数（CV>=0.5 才有人味；uniform ±10% 只有 0.06）
    pacing_cv: float = Field(0.6, ge=0.0, le=2.0)
    pacing_sigma: float = Field(0.55, ge=0.0, le=2.0)
    # persona×引擎硬绑定：curl  impersonate 目标（auto=按本机 Chrome 大版本就近匹配）
    curl_impersonate: str = "auto"
    # 有头铁律：T1+ 一律有头；QUIC/UDP 走代理时必须禁，否则直连泄 IP
    disable_quic: bool = True
    webrtc_policy: str = "disable_non_proxied_udp"
    # 闸门：碰目标前必须过一致性门（webdriver==false+无CDP+四对齐+ANGLE+无内网泄漏）
    gate_required: bool = True
    # T1+ 有头铁律：不手写 WebGL vendor/renderer 覆写（真机 ANGLE 串才是对的）
    stealth_webgl_override: bool = False
    # 闸门是否要求硬件 GPU（无 GPU/RDP 会话必报 Microsoft Basic Render）。
    # 本机实测只有"Microsoft 基本显示适配器"→ 无法过 T1+；设 0 可只降级为 T2。
    gate_require_gpu: bool = True
    # 失败阶梯 L0-L5：同(target,exit)连3封弃组合；累计3 exit 弃目标；persona 冻 24h
    ladder_combo_threshold: int = Field(3, ge=1)
    ladder_target_quit_exits: int = Field(3, ge=1)
    ladder_persona_freeze_hours: float = Field(24.0, ge=1.0)
    # 会话形状：单会话时长/动作预算（2-15min / 15-120 动作）
    session_min_seconds: float = Field(120.0, ge=10.0)
    session_max_seconds: float = Field(900.0, ge=30.0)
    session_min_actions: int = Field(15, ge=1)
    session_max_actions: int = Field(120, ge=1)
    # 活跃对齐目标时区白天（默认只告警不阻断，避免卡死队列）
    active_hours_start: int = Field(8, ge=0, le=23)
    active_hours_end: int = Field(23, ge=0, le=23)
    active_hours_enforce: bool = False

    # ---- 批量 / 池治理 ----
    batch_max_items: int = Field(500, ge=1)
    census_max_per_hour: int = Field(40, ge=0)
    segment_breaker_threshold: int = Field(5, ge=1)
    segment_breaker_seconds: float = Field(600.0, ge=10.0)
    # 验证码按段滑动窗口隔离：窗口内 N 次即隔离整段（成功不清零，覆盖"热点段"场景）
    segment_captcha_threshold: int = Field(4, ge=1)
    segment_captcha_window_seconds: float = Field(900.0, ge=60.0)
    segment_captcha_quarantine_seconds: float = Field(1800.0, ge=60.0)

    # ---- 多国池调度（轮询 + 抖动 + 每 IP 滑动窗口限次） ----
    proxy_countries: str = "US,DE,GB"        # 启用的国家池
    country_rotation: str = "US,DE,GB"       # 轮询顺序；重复项调权重，如 US,US,DE,GB
    ip_reuse_jitter_ratio: float = Field(0.3, ge=0.0, le=1.0)  # 复用间隔 +0~30% 抖动
    ip_rate_window_seconds: float = Field(600.0, ge=30.0)      # 每 IP 限次窗口
    ip_rate_max_tasks: int = Field(8, ge=1)                    # 窗口内最多任务数

    # ---- 全局验证码率熔断（滚动窗口 → 认领前降速） ----
    captcha_brake_enabled: bool = True
    captcha_brake_window_seconds: float = Field(600.0, ge=60.0)
    captcha_brake_min_samples: int = Field(20, ge=1)
    captcha_brake_warn_rate: float = Field(0.05, ge=0.0, le=1.0)
    captcha_brake_critical_rate: float = Field(0.10, ge=0.0, le=1.0)
    captcha_brake_warn_delay: float = Field(1.5, ge=0.0)
    captcha_brake_critical_delay: float = Field(5.0, ge=0.0)
    captcha_brake_recover_seconds: float = Field(300.0, ge=0.0)
    worker_mode: str = "thread"           # thread / process

    # ---- 日志 / 观测 ----
    log_level: str = "INFO"
    log_json: bool = False
    metrics_enabled: bool = True

    @field_validator("queue_backend")
    @classmethod
    def _queue_backend(cls, v: str) -> str:
        v = (v or "sqlite").strip().lower()
        if v not in ("sqlite", "redis"):
            raise ValueError("queue_backend 只能是 sqlite / redis")
        return v

    @field_validator("result_backend")
    @classmethod
    def _result_backend(cls, v: str) -> str:
        v = (v or "auto").strip().lower()
        if v not in ("auto", "file", "redis"):
            raise ValueError("result_backend 只能是 auto / file / redis")
        return v

    @field_validator("proxy_strategy")
    @classmethod
    def _proxy_strategy(cls, v: str) -> str:
        v = (v or "random").strip().lower()
        if v not in ("random", "round_robin", "on_fail", "score"):
            raise ValueError("proxy_strategy 只能是 random / round_robin / on_fail / score")
        return v

    @field_validator("default_engine")
    @classmethod
    def _default_engine(cls, v: str) -> str:
        v = (v or "auto").strip().lower()
        if v not in ("auto", "http", "browser"):
            raise ValueError("default_engine 只能是 auto / http / browser")
        return v

    @field_validator("worker_mode")
    @classmethod
    def _worker_mode(cls, v: str) -> str:
        v = (v or "thread").strip().lower()
        if v not in ("thread", "process"):
            raise ValueError("worker_mode 只能是 thread / process")
        return v

    @model_validator(mode="after")
    def _check_gap(self):
        if self.task_gap_max < self.task_gap_min:
            raise ValueError("WALMART_TASK_GAP_MAX 不能小于 WALMART_TASK_GAP_MIN")
        if self.fast_retry_max_seconds < self.fast_retry_min_seconds:
            raise ValueError("WALMART_FAST_RETRY_MAX_SECONDS 不能小于 "
                             "WALMART_FAST_RETRY_MIN_SECONDS")
        return self


_settings: Optional[Settings] = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


settings = get_settings()
