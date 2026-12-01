"""验证码按段滑动窗口隔离（离线）。

真实场景：验证码封禁高度集中在少数 /24（实测 5 个段占 49/55），
而「连续失败计数」会被单个成功清零，导致热点段反复放行。
滑动窗口用成功不清零的口径兜住这种情况。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.ss_proxy_manager import SSProxyManager


def test_captcha_window_quarantines_segment_even_with_successes():
    m = SSProxyManager()
    for ip in ("10.9.9.1", "10.9.9.2", "10.9.9.3", "10.9.9.4"):
        m._note_seg_captcha(ip)
        m._note_success(ip)          # 成功不清零验证码窗口
    assert m._seg_banned.get("10.9.9", 0) > time.time()
    assert "10.9.8" not in m._seg_banned


def test_captcha_below_threshold_not_quarantined():
    m = SSProxyManager()
    for ip in ("10.8.8.1", "10.8.8.2", "10.8.8.3"):
        m._note_seg_captcha(ip)
    assert "10.8.8" not in m._seg_banned


def test_quarantine_expires_by_window():
    m = SSProxyManager()
    # 窗口外的历史验证码不参与计数：伪造 20 分钟前的记录
    m._seg_captcha["10.7.7"] = [time.time() - 1200.0] * 3
    m._note_seg_captcha("10.7.7.9")
    assert "10.7.7" not in m._seg_banned

