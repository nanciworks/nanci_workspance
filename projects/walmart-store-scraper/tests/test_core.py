"""核心工具测试：键/错误策略/安全/时间。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.errors import (  # noqa: E402
    ErrorCode,
    backoff_seconds,
    classify_reason,
    policy_for,
)
from core.keys import canonical_params, natural_key, params_digest  # noqa: E402
from core.security import constant_time_equals, validate_callback_url  # noqa: E402
from core.timeutil import to_iso, to_ts  # noqa: E402


def test_params_digest_stable_and_discriminating():
    a = {"mode": "all", "max_pages": 2, "exclude_clothing": False}
    b = {"exclude_clothing": False, "max_pages": 2, "mode": "all"}
    assert params_digest(a) == params_digest(b)
    c = dict(a, max_pages=3)
    assert params_digest(a) != params_digest(c)
    # callback_url / priority 不影响结果键
    d = dict(a, callback_url="http://example.com/x", priority=9)
    assert params_digest(a) == params_digest(d)
    assert canonical_params({"max_pages": "2"})["max_pages"] == 2


def test_natural_key_normalizes_seller_only():
    d = params_digest({"mode": "all"})
    assert natural_key("walmart", "123", d) == natural_key("walmart", "123", d)
    assert natural_key("walmart", "123", d) != natural_key("walmart", "124", d)
    assert natural_key("walmart", "123", d) != natural_key("walmart", "123", d + "x")


def test_callback_url_ssrf_guard():
    ok, _ = validate_callback_url("http://127.0.0.1:9000/hook")
    assert not ok
    ok, _ = validate_callback_url("http://10.0.0.5/hook")
    assert not ok
    ok, _ = validate_callback_url("http://metadata.google.internal/hook")
    assert not ok
    ok, _ = validate_callback_url("file:///etc/passwd")
    assert not ok
    ok, _ = validate_callback_url("https://example.com/hook", resolve_dns=False)
    assert ok
    ok, _ = validate_callback_url("http://127.0.0.1/hook", allow_private=True)
    assert ok
    ok, _ = validate_callback_url("")
    assert ok


def test_constant_time_equals():
    assert constant_time_equals("abc", "abc")
    assert not constant_time_equals("abc", "abd")
    assert not constant_time_equals("", "")
    assert not constant_time_equals(None, "x")


def test_error_policy_and_reason_mapping():
    assert classify_reason("captcha_skip") == ErrorCode.CAPTCHA_FAILED
    assert classify_reason("代理池未启用") == ErrorCode.POOL_EXHAUSTED
    assert classify_reason("timeout: x") == ErrorCode.PAGE_TIMEOUT
    assert policy_for(ErrorCode.INVALID_INPUT).retryable is False
    assert policy_for(ErrorCode.PAGE_TIMEOUT).retryable is True
    wait = backoff_seconds(policy_for(ErrorCode.PAGE_TIMEOUT), 1)
    assert 16 <= wait <= 24  # base 20，带 ±20% 抖动


def test_time_roundtrip():
    ts = to_ts("2026-11-12T10:00:00")
    assert ts is not None and to_ts(to_iso(ts)) == int(ts)
    assert to_ts(None) is None
    assert to_ts("") is None
