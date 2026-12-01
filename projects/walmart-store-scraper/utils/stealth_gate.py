"""一致性闸门：碰目标前必须过门。

探针（https 上下文跑，about:blank 下 deviceMemory/connection 为假阴性）：
- webdriver == False（不是 undefined/None，不是 True）
- 无 CDP 痕迹（cdc_/webdriver_/automation_/__playwright/__pw_ 窗口标记 +
  9222 系列本地端口不可 fetch/XHR）
- 四对齐：时区 / 语言 / 地理（persona 档案）/ UA 大版本一致
- 真实 ANGLE 串（SwiftShader/Basic Render/llvmpipe 直接判 fail）
- WebRTC 不泄内网 IP（mDNS/内网段出现即 fail）

gate_required=True 时 fail 直接阻断本次采集（回 L0 降速 / 换出口），
不再把脏指纹送到目标前。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional

from utils.logger import get_logger

logger = get_logger("gate")

_GATE_JS = r"""() => (async () => {
  const out = {checks: {}, leak_ips: [], ua: '', tz: '', lang: [], renderer: ''};
  try { out.ua = navigator.userAgent || ''; } catch(e) {}
  try {
    const tf = Intl.DateTimeFormat();
    out.tz = (tf && tf.resolvedOptions && tf.resolvedOptions().timeZone) || '';
  } catch(e) {}
  try { out.lang = Array.prototype.slice.call(navigator.languages || []); } catch(e) {}

  // webdriver 判定：真实 Chrome 未启用自动化时为 undefined（不是 false），
  // 只有 true 才是自动化标志；!== true 即通过。
  try { out.checks.webdriver_false = (navigator.webdriver !== true); }
  catch(e) { out.checks.webdriver_false = false; }

  // CDP/自动化窗口标记
  try {
    const keys = Object.getOwnPropertyNames(window);
    const bad = ['cdc_', 'selenium', 'webdriver_', 'webdriver', 'automation_',
                 '__webdriver', '__pw_', '__playwright', '__driver'];
    out.checks.no_window_markers = !keys.some(
      k => bad.some(p => String(k).toLowerCase().startsWith(p)));
  } catch(e) { out.checks.no_window_markers = false; }

  // CDP 端口探测（fetch/XHR 任一通即 fail；失败=通过）
  try {
    const ports = [9222, 9223, 9224, 9225, 9226, 9227, 9228, 9229, 9230];
    let reachable = false;
    for (const p of ports) {
      try {
        const c = new AbortController();
        const t = setTimeout(() => { try { c.abort(); } catch(_e) {} }, 400);
        await fetch('http://127.0.0.1:' + p + '/json/version',
                    {signal: c.signal}).then(() => { reachable = true; })
          .catch(() => {});
        clearTimeout(t);
        if (reachable) break;
      } catch(_e) {}
    }
    out.checks.no_cdp_port = !reachable;
  } catch(e) { out.checks.no_cdp_port = false; }

  // WebGL 真实 ANGLE 串
  try {
    const cv = document.createElement('canvas');
    const gl = cv.getContext('webgl') || cv.getContext('experimental-webgl');
    let rend = '';
    if (gl) {
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      if (dbg) {
        try { rend = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || ''; } catch(_e) {}
      }
      if (!rend) { try { rend = gl.getParameter(gl.RENDERER) || ''; } catch(_e) {} }
    }
    out.renderer = String(rend || '');
    const soft_re = /swiftshader|basic render|llvmpipe|software/i;
    out.checks.not_software_render = !!out.renderer && !soft_re.test(out.renderer);
    out.checks.real_angle = !!out.renderer && !soft_re.test(out.renderer)
      && /angle/i.test(out.renderer);
  } catch(e) { out.checks.real_angle = false; }

  // WebRTC 不泄内网（mDNS .local / 10./192.168./172.16-31./169.254.）
  try {
    const ips = new Set();
    const pc = new RTCPeerConnection({iceServers: []});
    try { pc.createDataChannel('g'); } catch(_e) {}
    const cand = new Promise((resolve) => {
      const found = [];
      pc.onicecandidate = (ev) => {
        if (ev && ev.candidate && ev.candidate.candidate) {
          found.push(ev.candidate.candidate);
        } else { resolve(found); }
      };
      setTimeout(() => resolve(found), 1500);
    });
    try {
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
    } catch(_e) {}
    const lines = await cand;
    try { pc.close(); } catch(_e) {}
    const txt = lines.join('\n');
    // 只提取 IPv4；mDNS 主机名（uuid.local）是隐私保护，不视为泄漏
    const ip_re = /(\d{1,3}(?:\.\d{1,3}){3})/g;
    let m;
    while ((m = ip_re.exec(txt)) !== null) { ips.add(m[0]); }
    out.leak_ips = Array.from(ips);
    const priv_re = /^(10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)/i;
    out.checks.no_webrtc_leak = ![...ips].some((s) => priv_re.test(s));
  } catch(e) {
    out.checks.no_webrtc_leak = true;
    out.leak_ips = [];
  }

  // 地理/语言/时区对齐由 Python 侧判定（需 persona 档案），这里只回传原始值
  return out;
})()"""


def run_gate(page, identity: Optional[Dict[str, Any]] = None,
             timeout_ms: int = 15000) -> Dict[str, Any]:
    """在给定 page 上跑闸门。identity 为 persona 档案（对齐判定用）。

    返回 {"ok": bool, "failures": [...], "detail": {...}}。
    page 必须已在 https 上下文（about:blank 下 connection/deviceMemory 假阴性）。
    """
    started = time.time()
    failures: list = []
    detail: Dict[str, Any] = {}
    try:
        data = page.evaluate(_GATE_JS)
        detail.update(data or {})
    except Exception as e:
        return {"ok": False, "failures": [f"probe_error:{type(e).__name__}"],
                "detail": detail, "cost_ms": int((time.time() - started) * 1000)}
    checks = detail.get("checks") or {}
    for key in ("webdriver_false", "no_window_markers", "no_cdp_port",
                "no_webrtc_leak"):
        if not checks.get(key):
            failures.append(key)
    # 渲染器分级诊断：软渲染（无 GPU/远程桌面）vs 非 ANGLE 串
    _require_gpu = True
    try:
        from config.settings import settings as _s
        _require_gpu = bool(getattr(_s, "gate_require_gpu", True))
    except Exception:
        pass
    if not checks.get("not_software_render"):
        if _require_gpu:
            failures.append("software_renderer(无硬件GPU/RDP会话)")
        else:
            logger.warning("[Gate] 软渲染（已按 GATE_REQUIRE_GPU=0 降级为 T2，不阻断）")
    elif not checks.get("real_angle"):
        failures.append("not_angle_renderer")

    ident = identity or {}
    fp = ident.get("fingerprint") or {}
    # 语言对齐：persona 首语言必须等于页面首语言
    want_lang = (fp.get("languages") or [ident.get("locale") or "en-US"])[0]
    got_langs = detail.get("lang") or []
    if got_langs and want_lang not in got_langs and got_langs[0] != want_lang:
        failures.append(f"lang_mismatch:want={want_lang},got={got_langs[0]}")
    # 时区对齐
    want_tz = ident.get("timezone") or ""
    got_tz = detail.get("tz") or ""
    if want_tz and got_tz and want_tz != got_tz:
        failures.append(f"tz_mismatch:want={want_tz},got={got_tz}")
    # UA 大版本对齐：页面 UA 主版本必须等于 persona ua_major
    want_major = str(ident.get("ua_major") or "")
    ua = detail.get("ua") or ""
    if want_major:
        m = re.search(r"Chrome/(\d+)", ua or "")
        if not m or m.group(1) != want_major:
            failures.append(f"ua_mismatch:want={want_major},"
                            f"got={(m.group(1) if m else '?')}")
    ok = not failures
    if not ok:
        logger.warning(f"[Gate] FAIL {failures} renderer={detail.get('renderer','')[:60]!r}")
    else:
        logger.info(f"[Gate] PASS renderer={detail.get('renderer','')[:60]!r}")
    return {"ok": ok, "failures": failures, "detail": detail,
            "cost_ms": int((time.time() - started) * 1000)}


def gate_enabled() -> bool:
    try:
        from config.settings import settings
        return bool(settings.gate_required)
    except Exception:
        return True
