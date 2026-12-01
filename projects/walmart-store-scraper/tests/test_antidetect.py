"""反侦察六层改进回归：节奏形状 / TLS同源 / persona绑定 / 阶梯熔断。"""
from __future__ import annotations

import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_pacer_lognormal_cv():
    from core.pacing import Pacer
    p = Pacer(base=10, floor=5, cap=60, adaptive=False)
    ws = [p.next_wait() for _ in range(2000)]
    mean = sum(ws) / len(ws)
    sd = statistics.pstdev(ws)
    assert abs(mean - 10) / 10 < 0.15, mean
    assert sd / mean >= 0.5, sd / mean


def test_pacer_jitter_zero_deterministic():
    from core.pacing import Pacer
    p = Pacer(base=10, floor=5, cap=60, jitter=0, adaptive=True)
    assert p.next_wait() == 10
    p.observe(ok=True)
    p.observe(ok=True)
    p.observe(ok=True)
    assert p.next_wait() == 9


def test_impersonate_resolution():
    from utils.fingerprint import resolve_impersonate
    assert resolve_impersonate(157) == "chrome152"
    assert resolve_impersonate(146) == "chrome146"
    assert resolve_impersonate(152) == "chrome152"


def test_persona_has_binding_fields(tmp_path, monkeypatch):
    import utils.ip_identity as ident
    monkeypatch.setattr(ident, "IDENTITY_FILE", tmp_path / "ids.json")
    monkeypatch.setattr(ident, "_cache", {})
    monkeypatch.setattr(ident, "_loaded", True)
    got = ident.get_identity("1.2.3.4")
    assert got["curl_impersonate"].startswith("chrome")
    assert 10000 <= int(got["seed"]) <= 99999
    assert int(got["ua_major"]) >= 130
    opts = ident.stealth_opts_for("1.2.3.4")
    assert opts["curl_impersonate"] == got["curl_impersonate"]
    assert opts["seed"] == got["seed"]


def test_ladder_quarantine_and_quit(tmp_path, monkeypatch):
    import utils.ladder as lad
    monkeypatch.setattr(lad, "STATE_FILE", tmp_path / "ladder.json")
    monkeypatch.setattr(lad, "EVENTS_FILE", tmp_path / "ladder.jsonl")
    monkeypatch.setattr(lad, "_state", {})
    monkeypatch.setattr(lad, "_loaded", True)
    seller = "999"
    for exit_ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        for _ in range(3):
            r = lad.note_outcome(seller, exit_ip, ok=False, code="BLOCKED")
        assert lad.is_quarantined(seller, exit_ip)
    assert lad.target_quit(seller) is True
    ok_r = lad.note_outcome("888", "10.0.0.9", ok=True)
    assert ok_r == {"quarantined": False, "quit_target": False, "stop": False}


def test_ladder_hard_stop():
    import utils.ladder as lad
    r = lad.note_outcome("1", "2", ok=False, code="captcha",
                         snippet="arkose challenge iframe")
    assert r["stop"] is True


def test_hard_stop_error_code():
    from core.errors import ErrorCode, classify_reason, policy_for
    assert classify_reason("arkose challenge") == ErrorCode.HARD_STOP
    assert classify_reason("hard_stop: x") == ErrorCode.HARD_STOP
    assert policy_for(ErrorCode.HARD_STOP).retryable is False


def test_seed_noise_deterministic():
    def _derive(seed):
        cs = (seed * 2654435761) % 0x7FFFFFFF
        an = ((seed % 1000) / 1000.0 - 0.5) * 0.0001
        return cs, an
    a = _derive(12345)
    b = _derive(12345)
    c = _derive(99999)
    assert a == b
    assert a != c


def test_headless_refused_when_gate_on():
    from config.settings import settings
    # 默认 gate_required=True、headless=False：有头铁律生效
    assert settings.gate_required is True
    assert settings.headless is False


def test_disable_quic_arg_follows_setting():
    from config.settings import settings
    from config.walmart_config import BROWSER_LAUNCH_ARGS
    assert settings.disable_quic is True
    assert "--disable-quic" in BROWSER_LAUNCH_ARGS


def test_session_budget_bounds_and_expiry():
    from utils.session import SessionBudget
    b = SessionBudget.new(120, 900, 15, 120)
    assert 120 <= b.max_seconds <= 900
    assert 15 <= b.max_actions <= 120
    assert b.exhausted() is False
    b.tick(b.max_actions)
    assert b.exhausted() is True
    assert b.reason() == "session_action_budget"


def test_active_window_math():
    from utils.session import is_active_window, seconds_until_window
    # 全窗口判定与等待秒数一致性
    assert is_active_window("America/Los_Angeles", 0, 24) is True
    wait = seconds_until_window("America/Los_Angeles", 8)
    assert wait >= 0
    # 已在窗口内 → 无需等待
    assert seconds_until_window("America/Los_Angeles", 0) == 0.0


def test_pacer_slow_down_l0():
    from core.pacing import Pacer
    p = Pacer(base=10, floor=5, cap=180, adaptive=False)
    assert p.slow_down(1.6) == 16.0
    assert p.slow_down(100) == 180.0  # 封顶
    assert p.slow_down(0.0001) == 5.0  # 地板


def test_gate_gpu_and_webgl_defaults():
    from config.settings import settings
    assert settings.gate_require_gpu is True
    assert settings.stealth_webgl_override is False
    # persona 默认不覆写 WebGL（真机 ANGLE 自洽）
    import utils.ip_identity as ident
    opts = ident.stealth_opts_for("8.8.8.8")
    assert opts["webgl_override"] is False


def test_record_gate_persists(tmp_path, monkeypatch):
    import utils.ip_identity as ident
    monkeypatch.setattr(ident, "IDENTITY_FILE", tmp_path / "ids.json")
    monkeypatch.setattr(ident, "COOKIE_DIR", tmp_path / "cookies")
    monkeypatch.setattr(ident, "_cache", {})
    monkeypatch.setattr(ident, "_loaded", True)
    ident.record_gate("9.9.9.9", False, "ANGLE (Microsoft, Microsoft Basic Render Driver)",
                      ["software_renderer"])
    got = ident.get_identity("9.9.9.9")
    assert got["last_gate"]["ok"] is False
    assert "Basic Render" in got["last_gate"]["renderer"]
    assert got["last_gate"]["failures"] == ["software_renderer"]


def test_baseline_stats_median():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "baseline_mod", Path(__file__).resolve().parent.parent / "scripts" / "baseline.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    s = mod._stats([1, 3, 2, 10])
    assert s["n"] == 4
    assert s["median"] == 2.5
    assert s["min"] == 1 and s["max"] == 10
    assert mod._stats([])["n"] == 0
