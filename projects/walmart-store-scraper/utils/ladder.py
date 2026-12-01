"""失败阶梯 L0-L5 + 熔断：同(target,exit)连封弃组合，累计多 exit 弃目标。

阶梯：
  L0 降速（Pacer 升间隔，不换 IP）
  L1 清 Cookie 冷 10-30min
  L2 同国换出口
  L3 换 persona（旧 persona 冻 24h）
  L4 换内核（当前只有真实 Chrome：记录+告警，不断链）
  L5 换路径（HTTP↔浏览器切换由 dispatcher 做，这里只记事件）

熔断（data/ladder_state.json 持久化）：
  - 同 (seller, exit) 连续 BLOCKED/BOT_WALL/CAPTCHA 达阈值 → quarantine 组合
  - 同 seller 累计 >= N 个 exit 被弃 → 弃目标（抛 LOST 语义由调用方转死信）
  - Arkose / reCAPTCHA / 账号锁关键字 → 直接停（返回 stop=True）
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Dict, List, Tuple

from config.walmart_config import DATA_DIR
from utils.logger import get_logger

logger = get_logger("ladder")

STATE_FILE: Path = DATA_DIR / "ladder_state.json"
EVENTS_FILE: Path = DATA_DIR / "ladder_events.jsonl"

_lock = threading.RLock()
_state: Dict[str, dict] = {}
_loaded = False

_STOP_KEYWORDS = ("arkose", "funcaptcha", "recaptcha", "account locked",
                  "account suspended", "verify your identity")


def _settings():
    try:
        from config.settings import settings
        return settings
    except Exception:
        return None


def _load() -> None:
    global _state, _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
        try:
            if STATE_FILE.exists():
                _state = json.loads(STATE_FILE.read_text(encoding="utf-8")) or {}
        except Exception:
            _state = {}


def _save() -> None:
    with _lock:
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(_state, ensure_ascii=False), encoding="utf-8")
            tmp.replace(STATE_FILE)
        except Exception as e:
            logger.debug(f"[Ladder] 状态保存失败: {e}")


def _append_event(evt: dict) -> None:
    try:
        EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(evt, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _combo_threshold() -> int:
    s = _settings()
    return int(getattr(s, "ladder_combo_threshold", 3) or 3)


def _target_quit_exits() -> int:
    s = _settings()
    return int(getattr(s, "ladder_target_quit_exits", 3) or 3)


def _persona_freeze_seconds() -> float:
    s = _settings()
    try:
        return float(getattr(s, "ladder_persona_freeze_hours", 24.0) or 24.0) * 3600.0
    except Exception:
        return 86400.0


def _combo_key(seller: str, exit_ip: str) -> str:
    return f"combo:{seller}||{exit_ip}"


def _target_key(seller: str) -> str:
    return f"target:{seller}"


def note_outcome(seller: str, exit_ip: str, ok: bool, code: str = "",
                 snippet: str = "") -> Dict[str, object]:
    """记录一次目标×出口结果。返回 {"quarantined": bool, "quit_target": bool, "stop": bool}。

    stop=True：Arkose/reCAPTCHA/账号锁 → 调用方直接停（不重试不换 IP）。
    """
    seller = (seller or "").strip()
    exit_ip = (exit_ip or "").strip()
    low = f"{code} {(snippet or '')}".lower()
    if any(k in low for k in _STOP_KEYWORDS):
        _append_event({"ts": time.time(), "seller": seller, "exit": exit_ip,
                       "action": "stop_hard", "code": code})
        logger.warning(f"[Ladder] seller={seller} 命中硬停关键字 ({code})，直接停")
        return {"quarantined": False, "quit_target": False, "stop": True}
    if not seller or not exit_ip:
        return {"quarantined": False, "quit_target": False, "stop": False}
    _load()
    now = time.time()
    with _lock:
        ck = _combo_key(seller, exit_ip)
        entry = _state.get(ck) or {"fails": 0, "quarantined": False}
        if ok:
            entry["fails"] = 0
            _state[ck] = entry
            _save()
            return {"quarantined": False, "quit_target": False, "stop": False}
        entry["fails"] = int(entry.get("fails", 0)) + 1
        quarantined = bool(entry.get("quarantined"))
        if entry["fails"] >= _combo_threshold() and not quarantined:
            entry["quarantined"] = True
            quarantined = True
            _append_event({"ts": now, "seller": seller, "exit": exit_ip,
                           "action": "quarantine_combo", "fails": entry["fails"]})
            logger.warning(f"[Ladder] 组合熔断 seller={seller} exit={exit_ip} "
                           f"连封 {entry['fails']} 次，弃组合")
        _state[ck] = entry
        # 同目标累计被弃 exit 数
        tk = _target_key(seller)
        quits = {k.split("||", 1)[1] for k, v in _state.items()
                 if k.startswith(f"combo:{seller}||") and v.get("quarantined")}
        tentry = _state.get(tk) or {}
        tentry["quarantined_exits"] = sorted(quits)
        _state[tk] = tentry
        quit_target = len(quits) >= _target_quit_exits()
        if quit_target and not tentry.get("quit"):
            tentry["quit"] = True
            _state[tk] = tentry
            _append_event({"ts": now, "seller": seller, "action": "quit_target",
                           "exits": sorted(quits)})
            logger.warning(f"[Ladder] seller={seller} 累计 {len(quits)} 个出口被弃，弃目标")
        _save()
        return {"quarantined": quarantined, "quit_target": quit_target,
                "stop": False}


def note_gate_fail(seller: str, exit_ip: str) -> Dict[str, object]:
    """闸门失败记一次软失败（L0/L2 语义：不直接冷却，只累计组合）。"""
    return note_outcome(seller, exit_ip, ok=False, code="GATE_FAIL")


def is_quarantined(seller: str, exit_ip: str) -> bool:
    _load()
    with _lock:
        e = _state.get(_combo_key(seller, exit_ip)) or {}
        return bool(e.get("quarantined"))


def target_quit(seller: str) -> bool:
    _load()
    with _lock:
        e = _state.get(_target_key(seller)) or {}
        return bool(e.get("quit"))


def quarantined_exits(seller: str) -> List[str]:
    _load()
    with _lock:
        e = _state.get(_target_key(seller)) or {}
        return list(e.get("quarantined_exits") or [])


def freeze_persona(ip: str, hours: float | None = None) -> None:
    """L3：旧 persona 冻结（档案打标，代理池冷却由调用方按既有语义上报）。"""
    if not ip:
        return
    secs = float(hours) * 3600.0 if hours else _persona_freeze_seconds()
    _load()
    with _lock:
        e = _state.get(f"persona:{ip}") or {}
        e["frozen_until"] = time.time() + secs
        _state[f"persona:{ip}"] = e
        _append_event({"ts": time.time(), "ip": ip, "action": "freeze_persona",
                       "seconds": secs})
        _save()
    logger.warning(f"[Ladder] persona {ip} 冻结 {secs/3600:.1f}h（L3）")


def persona_frozen(ip: str) -> bool:
    _load()
    with _lock:
        e = _state.get(f"persona:{ip}") or {}
        return float(e.get("frozen_until", 0.0)) > time.time()


def level_for(fails: int) -> str:
    """按连续失败次数给阶梯建议（调用方执行 L 动作）。"""
    if fails <= 0:
        return "L0"
    if fails == 1:
        return "L0"
    if fails == 2:
        return "L1"
    if fails == 3:
        return "L2"
    if fails == 4:
        return "L3"
    if fails == 5:
        return "L4"
    return "L5"
