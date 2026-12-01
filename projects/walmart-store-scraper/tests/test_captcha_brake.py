"""全局验证码率熔断（离线，可注入时钟）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import settings  # noqa: E402
from utils.captcha_brake import CaptchaBrake  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def advance(self, sec: float):
        self.t += sec


def _brake(clock):
    return CaptchaBrake(clock=clock)


def test_min_samples_no_trigger():
    c = Clock()
    b = _brake(c)
    for _ in range(5):
        b.record_task()
    b.record_captcha()
    assert b.claim_delay() == 0.0
    assert b.snapshot()["level"] == 0


def test_warn_level_delay():
    c = Clock()
    b = _brake(c)
    for _ in range(100):
        b.record_task()
    for _ in range(6):          # 6%
        b.record_captcha()
    d = b.claim_delay()
    assert d >= settings.captcha_brake_warn_delay * 0.8
    assert b.snapshot()["level"] == 1


def test_critical_level_delay():
    c = Clock()
    b = _brake(c)
    for _ in range(100):
        b.record_task()
    for _ in range(12):         # 12%
        b.record_captcha()
    d = b.claim_delay()
    assert d >= settings.captcha_brake_critical_delay * 0.8
    assert b.snapshot()["level"] == 2


def test_recover_after_window():
    c = Clock()
    b = _brake(c)
    for _ in range(100):
        b.record_task()
    for _ in range(12):
        b.record_captcha()
    assert b.claim_delay() > 0
    # 窗口全部过期 + 新增干净样本，且超过恢复时间
    c.advance(settings.captcha_brake_window_seconds + 1)
    for _ in range(100):
        b.record_task()
    c.advance(settings.captcha_brake_recover_seconds + 1)
    assert b.claim_delay() == 0.0
    assert b.snapshot()["level"] == 0


def test_snapshot_fields():
    c = Clock()
    b = _brake(c)
    for _ in range(30):
        b.record_task()
    b.record_captcha()
    snap = b.snapshot()
    assert snap["samples"] == 30 and snap["captchas"] == 1
    assert snap["rate"] == round(1 / 30, 4)
