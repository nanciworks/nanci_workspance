"""端到端基线记录器：跑真实采集并把可比较指标落盘。

用途：为后续优化提供数据基线（速度 / 成功率 / 产品数 / 闸门 / 出口）。
每次运行写：
    data/baseline/<ts>_<engine>_<seller>.json   单次完整记录
    data/baseline/index.jsonl                   逐行索引（便于聚合对比）

用法：
    python scripts/baseline.py --engine http   --seller 101078127 --pages 2
    python scripts/baseline.py --engine http   --seller 101078127 --pages 2 --ip 104.221.131.50
    python scripts/baseline.py --engine browser --seller 789 --pages 1
    python scripts/baseline.py --engine both   --seller 789 --pages 1

要点：
- 不在脚本里改行为，只测量（真实链路 = dispatcher/worker 用同一套代码路径）
- 记录闸门结果（logs/gate_last.json 存在则一并归档）
- 失败也记录（错误码/原因/是否 partial），失败样本同样有价值
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "baseline"
INDEX = OUT_DIR / "index.jsonl"


def _env_snapshot() -> dict:
    snap = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "cwd": str(ROOT),
    }
    try:
        from config.walmart_config import CHROME_MAJOR, HEADLESS
        from config.settings import settings
        snap.update({
            "chrome_major": CHROME_MAJOR,
            "headless": bool(HEADLESS),
            "gate_required": bool(settings.gate_required),
            "gate_require_gpu": bool(getattr(settings, "gate_require_gpu", True)),
            "curl_impersonate_setting": settings.curl_impersonate,
            "disable_quic": bool(settings.disable_quic),
            "webrtc_policy": settings.webrtc_policy,
            "pacing_sigma": settings.pacing_sigma,
            "engine_default": settings.default_engine,
        })
    except Exception as e:
        snap["env_error"] = f"{type(e).__name__}: {e}"
    try:
        from curl_cffi import BrowserTypeLiteral
        import typing
        ch = [a for a in typing.get_args(BrowserTypeLiteral)
              if isinstance(a, str) and a.startswith("chrome")]
        snap["curl_chrome_max"] = sorted(
            {int("".join(c for c in x if c.isdigit()) or 0) for x in ch})[-1]
    except Exception:
        pass
    return snap


def _gate_snapshot() -> dict:
    p = ROOT / "logs" / "gate_last.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _pick_proxy(ip: str | None, holder: str):
    """取出口（指定 IP 或池中随机），返回 (info, proxy_server, ip)。"""
    from utils.proxy_pool import get_proxy_pool
    from utils.ss_proxy_manager import SSProxyManager

    pool = get_proxy_pool()
    info = pool.get(holder=holder, prefer_ip=ip or None)
    if info is None:
        raise SystemExit("代理池无可用 IP（检查 config/proxies.txt）")
    ip_out = getattr(info, "remote_ip", "") or ""
    if hasattr(info, "remote_ip"):
        SSProxyManager.get().ensure_started(info)
        for _ in range(25):
            if getattr(info, "started", False):
                break
            time.sleep(0.2)
    server = (info.to_playwright() or {}).get("server")
    return info, server, ip_out


def _release(holder: str) -> None:
    """释放本 holder 的 IP 租借（避免基线脚本与采集链路抢同一 IP）。"""
    try:
        from utils.proxy_pool import get_proxy_pool
        get_proxy_pool().release_by_holder(holder)
    except Exception:
        pass
    try:
        from utils.ss_proxy_manager import SSProxyManager
        SSProxyManager.get().release_by_holder(holder)
    except Exception:
        pass


def _run_one(engine: str, seller: str, pages: int | None, ip: str | None,
             gate: bool) -> dict:
    holder = f"baseline_{engine}"
    record: dict = {
        "engine": engine,
        "seller": seller,
        "max_pages": pages,
        "env": _env_snapshot(),
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    t0 = time.time()
    try:
        info, server, ip_out = _pick_proxy(ip, holder)
        record["exit"] = {
            "ip": ip_out,
            "server": server,
            "segment": ".".join(ip_out.split(".")[:3]) if ip_out else "",
        }
        try:
            from utils.proxy_geo import region_label, timezone_for
            record["exit"]["region"] = region_label(ip_out)
            record["exit"]["timezone"] = timezone_for(ip_out)
        except Exception:
            pass
        try:
            from utils.ip_identity import persona_summary
            record["persona"] = persona_summary(ip_out)
        except Exception:
            pass

        if engine == "gate":
            if not gate:
                raise SystemExit("engine=gate 必须传 --gate")
            from utils.stealth_gate import run_gate
            from utils.ip_identity import get_identity
            from utils.stealth_browser import StealthBrowserManager
            mgr = StealthBrowserManager.get_instance(
                9231, str(ROOT / "browser_profile_gate"), "baseline_gate")
            try:
                ctx = mgr.get_or_create_context(
                    proxy=server, stealth_opts=None, identity_ip=ip_out or None)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://example.com/",
                          wait_until="domcontentloaded", timeout=20000)
                res = run_gate(page, identity=get_identity(ip_out) if ip_out else None)
                record["gate"] = {
                    "ok": res.get("ok"),
                    "failures": res.get("failures"),
                    "renderer": (res.get("detail") or {}).get("renderer"),
                }
            finally:
                try:
                    mgr.shutdown()
                except Exception:
                    pass
            record["ok"] = bool((record.get("gate") or {}).get("ok"))
            return record

        if engine in ("http", "both"):
            from engines.http_engine import run_http_collect
            sub_t0 = time.time()
            outcome = run_http_collect(
                seller, mode="all", max_pages=pages,
                prefer_ip=ip_out or None,
                instance_cfg={"instance_id": holder},
            )
            record["http"] = {
                "ok": outcome.ok,
                "error_code": outcome.error_code.value if not outcome.ok else "",
                "reason": outcome.reason,
                "products": len(outcome.products),
                "pages_done": outcome.pages_done,
                "partial": outcome.partial,
                "missing_pages": outcome.missing_pages,
                "empty_store": outcome.empty_store,
                "cost_seconds": round(time.time() - sub_t0, 2),
                "sec_per_page": round((time.time() - sub_t0) / max(1, outcome.pages_done), 2),
                "strategy": getattr(outcome, "strategy", ""),
            }

        if engine in ("browser", "both"):
            # 浏览器链路自己会租 IP（holder=walmart_a）；先释放基线租借避免撞车
            _release(holder)
            time.sleep(0.5)
            from browser.walmart_store import run_store_collect
            sub_t0 = time.time()
            outcome = run_store_collect(
                seller, mode="all", max_pages=pages,
                prefer_ip=ip_out or None,
                instance_cfg={"instance_id": "walmart_a", "cdp_port": 9222,
                              "profile_dir": str(ROOT / "browser_profile_walmart_a")},
            )
            record["browser"] = {
                "ok": outcome.ok,
                "error_code": outcome.error_code.value if not outcome.ok else "",
                "reason": outcome.reason,
                "products": len(outcome.products),
                "pages_done": outcome.pages_done,
                "partial": outcome.partial,
                "missing_pages": outcome.missing_pages,
                "empty_store": outcome.empty_store,
                "cost_seconds": round(time.time() - sub_t0, 2),
                "sec_per_page": round((time.time() - sub_t0) / max(1, outcome.pages_done), 2),
            }

        parts = [record.get(k) or {} for k in ("http", "browser")]
        record["ok"] = any(p.get("ok") for p in parts) if parts else False
        record["products_total"] = sum(int(p.get("products") or 0) for p in parts)
        # 该出口的闸门实测（生产链路 _run_stealth_gate 已写回 persona）
        try:
            from utils.ip_identity import get_identity
            ident = get_identity(ip_out, create=False) or {}
            if ident.get("last_gate"):
                record["gate"] = ident["last_gate"]
        except Exception:
            pass
        return record
    except Exception as e:
        record["ok"] = False
        record["error"] = f"{type(e).__name__}: {e}"
        return record
    finally:
        record["cost_seconds_total"] = round(time.time() - t0, 2)
        record["gate_last"] = _gate_snapshot()
        try:
            from utils.ladder import quarantined_exits
            record["ladder_quarantined"] = quarantined_exits(seller)
        except Exception:
            pass
        _release(holder)


def _write(record: dict) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    name = f"{stamp}_{record.get('engine')}_{record.get('seller')}.json"
    path = OUT_DIR / name
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    with open(INDEX, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "file": name,
            "ts": record.get("started_at"),
            "engine": record.get("engine"),
            "seller": record.get("seller"),
            "exit": (record.get("exit") or {}).get("ip"),
            "ok": record.get("ok"),
            "products": record.get("products_total"),
            "cost_seconds": record.get("cost_seconds_total"),
            "gate": record.get("gate"),
            "http": record.get("http"),
            "browser": record.get("browser"),
        }, ensure_ascii=False) + "\n")
    return path


def _stats(values: list) -> dict:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return {"n": 0}
    n = len(vals)
    mid = n // 2
    median = vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2
    return {
        "n": n,
        "min": round(vals[0], 2),
        "median": round(median, 2),
        "max": round(vals[-1], 2),
        "mean": round(sum(vals) / n, 2),
    }


def cmd_report() -> int:
    """聚合 index.jsonl → 控制台统计 + data/baseline/REPORT.md。"""
    if not INDEX.exists():
        print("没有基线数据（先跑 baseline 采集）")
        return 1
    rows = []
    for line in INDEX.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    if not rows:
        print("index.jsonl 为空")
        return 1

    buckets: dict = {}
    gate_pass = gate_total = 0
    for r in rows:
        for eng in ("http", "browser"):
            sub = r.get(eng)
            if not sub:
                continue
            b = buckets.setdefault(eng, {
                "runs": 0, "ok": 0, "products": [], "cost": [],
                "sec_per_page": [], "empty_store": 0,
            })
            b["runs"] += 1
            b["ok"] += 1 if sub.get("ok") else 0
            b["products"].append(sub.get("products") or 0)
            b["cost"].append(sub.get("cost_seconds"))
            b["sec_per_page"].append(sub.get("sec_per_page"))
            b["empty_store"] += 1 if sub.get("empty_store") else 0
        g = r.get("gate") or r.get("gate_last") or {}
        if not g and r.get("file"):
            try:
                full = json.loads((OUT_DIR / r["file"]).read_text(encoding="utf-8"))
                g = full.get("gate") or full.get("gate_last") or {}
            except Exception:
                g = {}
        if isinstance(g, dict) and "ok" in g:
            gate_total += 1
            gate_pass += 1 if g.get("ok") else 0

    out = {"runs_total": len(rows), "gate": {"pass": gate_pass, "total": gate_total},
           "engines": {}}
    for eng, b in buckets.items():
        out["engines"][eng] = {
            "runs": b["runs"],
            "ok": b["ok"],
            "ok_rate": round(b["ok"] / b["runs"], 3) if b["runs"] else 0,
            "empty_store": b["empty_store"],
            "products": _stats(b["products"]),
            "cost_seconds": _stats(b["cost"]),
            "sec_per_page": _stats(b["sec_per_page"]),
        }

    print(json.dumps(out, ensure_ascii=False, indent=2))

    md = ["# 端到端基线报告", "",
          f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
          f"- 样本数：{len(rows)} 次运行",
          f"- 闸门：{gate_pass}/{gate_total} 通过", ""]
    md.append("| 引擎 | 次数 | 成功 | 成功率 | 空店 | 产品数中位 | 耗时中位(s) | 单页中位(s) |")
    md.append("|---|---|---|---|---|---|---|---|")
    for eng, s in out["engines"].items():
        md.append(
            f"| {eng} | {s['runs']} | {s['ok']} | {s['ok_rate']:.0%} | {s['empty_store']} | "
            f"{s['products'].get('median', '-')} | {s['cost_seconds'].get('median', '-')} | "
            f"{s['sec_per_page'].get('median', '-')} |")
    md.append("")
    md.append("## 逐次记录")
    md.append("")
    md.append("| 时间 | 引擎 | 店铺 | 出口 | 成功 | 产品 | 耗时(s) |")
    md.append("|---|---|---|---|---|---|---|")
    for r in rows[-50:]:
        md.append(
            f"| {r.get('ts')} | {r.get('engine')} | {r.get('seller')} | "
            f"{r.get('exit')} | {'✅' if r.get('ok') else '❌'} | "
            f"{r.get('products')} | {r.get('cost_seconds')} |")
    path = OUT_DIR / "REPORT.md"
    path.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"已写入 {path}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="端到端基线记录")
    ap.add_argument("--engine", choices=["http", "browser", "both", "gate"], default="http")
    ap.add_argument("--seller", default="", help="店铺 ID 或链接")
    ap.add_argument("--pages", type=int, default=None, help="最多页数（默认翻到空店/上限）")
    ap.add_argument("--ip", default=None, help="钉住出口 IP（默认池内随机）")
    ap.add_argument("--gate", action="store_true", help="engine=gate 时必须带")
    ap.add_argument("--report", action="store_true", help="只聚合历史样本生成 REPORT.md")
    args = ap.parse_args(argv)

    if args.report:
        return cmd_report()
    if not args.seller:
        ap.error("--seller 必填（或用 --report 聚合）")

    record = _run_one(args.engine, args.seller, args.pages, args.ip, args.gate)
    path = _write(record)
    summary = {
        "file": str(path),
        "ok": record.get("ok"),
        "engine": record.get("engine"),
        "exit": (record.get("exit") or {}).get("ip"),
        "products_total": record.get("products_total"),
        "cost_seconds_total": record.get("cost_seconds_total"),
        "http": record.get("http"),
        "browser": record.get("browser"),
        "error": record.get("error"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if record.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
