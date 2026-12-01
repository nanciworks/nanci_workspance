"""沃尔玛采集测试脚本（七模式 · 小批验证 · 规范输出）。

用法（完整规范见 docs/SCRIPT_USAGE.md）：
    python scripts/test_submit.py --task-type all --wait              # 七模式冒烟
    python scripts/test_submit.py --task-type product --targets 2175060465 --force --wait
    python scripts/test_submit.py --task-type all --validate          # dry-run
    python scripts/test_submit.py --task-type all --wait --format json

模式与目标：
    store    店铺全量/限页      --targets <seller_id|店铺URL>
    product  商品详情富字段      --targets <item_id>
    search   关键词搜索          --targets <keyword> [--sort price_low]
    category 类目/榜单           --targets <preset|路径|slug>
    suggest  联想词              --targets <prefix>
    related  关联主题/商品位      --targets <item_id>
    lookup   批量查价/库存        --targets "id1,id2,id3"

环境变量：WALMART_API_BASE（默认 http://127.0.0.1:8018）、WALMART_API_TOKEN
退出码：0=全部成功 1=提交/连接失败 2=存在失败 3=等待超时
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Optional

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

API_BASE = os.environ.get("WALMART_API_BASE", "http://127.0.0.1:8018")
TOKEN = os.environ.get("WALMART_API_TOKEN", "")
TERMINAL = ("success", "failed", "cancelled", "dead")
TASK_TYPES = ("store", "product", "search", "category", "suggest", "related", "lookup")

# 各模式默认目标（不带 --targets 时使用；均为真实可用 ID/词）
DEFAULT_TARGETS = {
    "store": ["101078127"],
    "product": ["2175060465"],
    "search": ["wireless earbuds"],
    "category": ["bestsellers"],
    "suggest": ["air fry"],
    "related": ["2175060465"],
    "lookup": ["2175060465,106259311"],
}

# 七模式冒烟计划：每模式 1~2 条，全部真实可用目标
SMOKE_PLAN: list[dict] = [
    {"task_type": "store", "target": "101078127", "max_pages": 1},
    {"task_type": "product", "target": "2175060465"},
    {"task_type": "product", "target": "106259311"},
    {"task_type": "search", "target": "wireless earbuds", "max_pages": 1},
    {"task_type": "category", "target": "bestsellers", "max_pages": 1},
    {"task_type": "suggest", "target": "air fry"},
    {"task_type": "related", "target": "2175060465"},
    {"task_type": "lookup",
     "target": "2175060465,106259311,16136959475,17203508556,20177067966"},
]

SESSION = requests.Session()
JSON_OUT = False


def say(msg: str = "") -> None:
    """人读信息：JSON 模式下全部走 stderr，保证 stdout 只有 JSON。"""
    print(msg, file=sys.stderr if JSON_OUT else sys.stdout, flush=True)


# ------------------------------------------------------------------ HTTP 基础
def _headers(token: str) -> dict:
    return {"X-Token": token} if token else {}


def preflight(base: str, token: str) -> dict:
    """服务可用性自检：不通就退出，避免盲等。"""
    try:
        r = SESSION.get(f"{base}/health/ready", headers=_headers(token), timeout=5)
        r.raise_for_status()
        d = r.json()
        checks = d.get("checks") or {}
        say(f"[PREFLIGHT] ready={bool(d.get('ok'))} db={checks.get('db')} "
            f"workers={checks.get('workers_alive')} proxies={checks.get('proxies_available')}")
        return {"ok": bool(d.get("ok")), "checks": checks}
    except requests.RequestException as e:
        say(f"[PREFLIGHT] FAILED: {e}")
        return {"ok": False, "error": str(e)}


def submit(payload: dict, token: str, base: str) -> dict:
    """返回 {"task_id": N} 或 {"error": {...}}。"""
    try:
        r = SESSION.post(f"{base}/api/walmart/collect", json=payload,
                         headers=_headers(token), timeout=15)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:300]
            say(f"[ERR] 提交被拒 HTTP {r.status_code}: {detail}")
            return {"error": {"http_status": r.status_code, "detail": detail}}
        d = r.json()
        return {"task_id": d.get("task_id"), "raw_status": r.status_code}
    except requests.RequestException as e:
        say(f"[ERR] 提交失败: {e}")
        return {"error": {"http_status": None, "detail": str(e)}}


def validate(payload: dict, token: str, base: str) -> dict:
    """返回结构化校验结果；不发采集请求。"""
    try:
        r = SESSION.post(f"{base}/api/walmart/collect/validate", json=payload,
                         headers=_headers(token), timeout=15)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:200]
            say(f"  [INVALID] {detail}")
            return {"ok": False, "http_status": r.status_code, "errors": [detail]}
        d = r.json()
        out = {
            "ok": not d.get("errors"),
            "errors": d.get("errors") or [],
            "warnings": d.get("warnings") or [],
            "estimate": d.get("estimate") or {},
            "duplicate": d.get("duplicate") or {},
        }
        tail = f" ~{out['estimate'].get('seconds')}s" if out["estimate"].get("seconds") else ""
        if out["duplicate"].get("active_task_id"):
            tail += f" (active={out['duplicate']['active_task_id']})"
        if out["duplicate"].get("cached_task_id"):
            tail += f" (cached={out['duplicate']['cached_task_id']})"
        target = (payload.get("store_url") or payload.get("item_id")
                  or payload.get("keyword") or payload.get("category")
                  or payload.get("prefix_keyword") or payload.get("items"))
        if out["ok"]:
            say(f"  [OK] {payload.get('task_type')} {target}{tail}"
                f"{' warnings=' + str(out['warnings']) if out['warnings'] else ''}")
        else:
            say(f"  [INVALID] {payload.get('task_type')} {target} {out['errors']}")
        return out
    except requests.RequestException as e:
        say(f"  [ERR] 校验失败: {e}")
        return {"ok": False, "errors": [str(e)]}


def fetch(task_id: int, token: str, base: str) -> Optional[dict]:
    try:
        r = SESSION.get(f"{base}/api/walmart/tasks/{task_id}",
                        headers=_headers(token), timeout=15)
        r.raise_for_status()
        return r.json()
    except requests.RequestException:
        return None


# ------------------------------------------------------------------ 组装
def build_payload(task_type: str, target: str, args=None, *,
                  sort: Optional[str] = None,
                  max_pages: Optional[int] = None,
                  engine: Optional[str] = None,
                  country: Optional[str] = None,
                  force: bool = False) -> dict:
    """构造提交体。args 为 argparse 命名空间时覆盖关键字参数（兼容旧调用）。"""
    if args is not None:
        sort = getattr(args, "sort", sort)
        max_pages = getattr(args, "max_pages", max_pages)
        engine = getattr(args, "engine", engine)
        country = getattr(args, "country", country)
        force = getattr(args, "force", force)
    tt = (task_type or "store").lower()
    p: dict = {"task_type": tt}
    if tt == "store":
        p["store_url"] = target
    elif tt in ("product", "related"):
        p["item_id"] = target
    elif tt == "search":
        p["keyword"] = target
        if sort:
            p["sort"] = sort
    elif tt == "category":
        p["category"] = target
    elif tt == "suggest":
        p["prefix_keyword"] = target
    elif tt == "lookup":
        items = [x.strip() for x in target.split(",") if x.strip()]
        if not items:
            raise ValueError("lookup 目标需用逗号分隔 item_id")
        p["items"] = items
    else:
        raise ValueError(f"未知 task_type：{task_type}")
    if max_pages:
        p["max_pages"] = max_pages
    if engine:
        p["engine"] = engine
    if country:
        p["country"] = country
    if force:
        p["force"] = True
    return p


def load_targets(args) -> list[str]:
    if args.ids_file:
        with open(args.ids_file, "r", encoding="utf-8") as f:
            rows = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        if rows:
            return rows
    if args.targets:
        return list(args.targets)
    return list(DEFAULT_TARGETS.get(args.task_type, []))


# ------------------------------------------------------------------ 等待与汇总
def _elapsed_seconds(t: dict) -> Optional[float]:
    try:
        c, f = float(t.get("created_ts") or 0), float(t.get("finished_ts") or 0)
        if c and f and f >= c:
            return round(f - c, 1)
    except (TypeError, ValueError):
        pass
    return None


def _job_card(label: str, tid: int, t: dict) -> dict:
    q = ((t.get("result") or {}).get("quality") or {})
    return {
        "label": label,
        "task_id": tid,
        "status": t.get("status"),
        "products": t.get("product_count", 0),
        "elapsed_seconds": _elapsed_seconds(t),
        "quality": q or None,
        "error_code": t.get("error_code"),
        "error_msg": t.get("error_msg"),
    }


def wait_and_report(jobs: list[tuple[str, int]], token: str, base: str,
                    interval: int, timeout: int, out: Optional[str]) -> tuple[int, dict]:
    label_of = {tid: label for label, tid in jobs}
    pending = {tid: label for label, tid in jobs}
    final: dict[int, dict] = {}
    started = time.time()
    last_note = 0.0

    while pending:
        if time.time() - started > timeout:
            say(f"\n[TIMEOUT] {timeout}s 内仍有 {len(pending)} 个任务未完成：{sorted(pending)}")
            break
        for tid in list(pending.keys()):
            t = fetch(tid, token, base)
            if not t or t.get("status") not in TERMINAL:
                continue
            final[tid] = t
            pending.pop(tid)
            card = _job_card(label_of.get(tid, ""), tid, t)
            qs = f" q={card['quality'].get('level')}" if card["quality"] else ""
            err = f" {card['error_code']}: {(card['error_msg'] or '')[:80]}" \
                if card["status"] != "success" else ""
            say(f"  [{tid:>6}] {card['status']:<8} products={card['products']:<4} "
                f"{str(card['elapsed_seconds']) + 's' if card['elapsed_seconds'] else '-':>6}"
                f"{qs}{err}")
        if pending:
            if time.time() - last_note >= 30:
                say(f"  ... 等待中 {len(pending)} 个，已用 {time.time() - started:.0f}s")
                last_note = time.time()
            time.sleep(interval)

    cards = [_job_card(label_of[tid], tid, t) for tid, t in final.items()]
    ok = sum(1 for c in cards if c["status"] == "success")
    summary = {
        "total": len(jobs),
        "success": ok,
        "failed": len(cards) - ok,
        "unfinished": len(pending),
    }
    say("\n[SUMMARY]")
    say(f"  total={summary['total']} success={summary['success']} "
        f"failed={summary['failed']} unfinished={summary['unfinished']}")
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "jobs": cards}, f, ensure_ascii=False, indent=2)
        say(f"  results -> {out}")

    rc = 3 if pending else (0 if summary["failed"] == 0 else 2)
    return rc, {"summary": summary, "jobs": cards}


# ------------------------------------------------------------------ main
def main() -> int:
    global JSON_OUT
    parser = argparse.ArgumentParser(
        description="沃尔玛采集测试脚本：七模式小批验证 / dry-run / 规范输出")
    parser.add_argument("--task-type", default="store",
                        choices=list(TASK_TYPES) + ["all"],
                        help="任务类型；all=七模式冒烟（默认 store）")
    parser.add_argument("--targets", nargs="+", default=None,
                        help="目标列表（store=seller_id；product/related=item_id；"
                             "search=关键词；category=preset/路径；suggest=前缀；"
                             "lookup=逗号分隔 ID）")
    parser.add_argument("--ids-file", default=None, help="目标文件（一行一个）")
    parser.add_argument("--base", default=API_BASE, help="API 地址（默认 $WALMART_API_BASE）")
    parser.add_argument("--token", default=TOKEN, help="API token（默认 $WALMART_API_TOKEN）")
    parser.add_argument("--max-pages", type=int, default=None, help="最多翻页数")
    parser.add_argument("--engine", default=None, choices=["auto", "http", "browser"],
                        help="采集引擎")
    parser.add_argument("--sort", default=None, help="搜索排序（search 用）")
    parser.add_argument("--country", default=None, choices=["US", "DE", "GB", "any"],
                        help="代理国家池（默认按轮询分配）")
    parser.add_argument("--force", action="store_true", help="跳过缓存/去重，强制新建")
    parser.add_argument("--validate", action="store_true", help="只做 dry-run 校验，不建任务")
    parser.add_argument("--wait", action="store_true", help="提交后轮询到全部完成")
    parser.add_argument("--poll-interval", type=int, default=3, help="轮询间隔秒（默认 3）")
    parser.add_argument("--timeout", type=int, default=300, help="等待总时长上限秒（默认 300）")
    parser.add_argument("--format", default="table", choices=["table", "json"],
                        help="输出格式：table=人读，json=机读（stdout 只输出 JSON）")
    parser.add_argument("--out", default=None, help="结果另存 JSON 文件")
    args = parser.parse_args()

    JSON_OUT = args.format == "json"
    result: dict = {"ok": False, "api": args.base.rstrip("/"), "mode": None,
                    "summary": {"total": 0, "success": 0, "failed": 0, "unfinished": 0},
                    "jobs": []}

    def finish(rc: int) -> int:
        result["ok"] = rc == 0
        if JSON_OUT:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return rc

    base = args.base.rstrip("/")
    pf = preflight(base, args.token)
    result["preflight"] = pf
    if not pf.get("ok"):
        result["error"] = "preflight failed"
        return finish(1)

    # 组装作业（label, payload）
    jobs: list[tuple[str, dict]] = []
    if args.task_type == "all":
        for item in SMOKE_PLAN:
            payload = {
                "task_type": item["task_type"],
                **({"max_pages": item["max_pages"]} if item.get("max_pages") else {}),
                **({"engine": args.engine} if args.engine else {}),
                **({"country": args.country} if args.country else {}),
                "force": True,
            }
            t = item["target"]
            if item["task_type"] == "store":
                payload["store_url"] = t
            elif item["task_type"] in ("product", "related"):
                payload["item_id"] = t
            elif item["task_type"] == "search":
                payload["keyword"] = t
            elif item["task_type"] == "category":
                payload["category"] = t
            elif item["task_type"] == "suggest":
                payload["prefix_keyword"] = t
            elif item["task_type"] == "lookup":
                payload["items"] = [x.strip() for x in t.split(",") if x.strip()]
            jobs.append((f"{item['task_type']}:{t}", payload))
    else:
        targets = load_targets(args)
        if not targets:
            say("[ERR] 没有目标：请传 --targets 或 --ids-file（--task-type all 可免）")
            result["error"] = "no targets"
            return finish(1)
        for t in targets:
            jobs.append((f"{args.task_type}:{t}", build_payload(args.task_type, t, args)))

    say(f"[INFO] API={base} jobs={len(jobs)} validate={args.validate} format={args.format}")

    # dry-run
    if args.validate:
        result["mode"] = "validate"
        checks = []
        for label, payload in jobs:
            say(f"- {label}")
            v = validate(payload, args.token, base)
            checks.append({"label": label, **v})
        ok = sum(1 for c in checks if c.get("ok"))
        say(f"\n[VALIDATE] ok={ok}/{len(checks)}")
        result["jobs"] = checks
        result["summary"] = {"total": len(checks), "success": ok,
                             "failed": len(checks) - ok, "unfinished": 0}
        return finish(0 if ok == len(checks) else 2)

    # 提交
    result["mode"] = "wait" if args.wait else "submit"
    submitted: list[tuple[str, int]] = []
    submit_errors = []
    for label, payload in jobs:
        r = submit(payload, args.token, base)
        if r.get("task_id") is not None:
            say(f"  [{r['task_id']}] {label}")
            submitted.append((label, r["task_id"]))
        else:
            submit_errors.append({"label": label, "error": r.get("error")})
    if not submitted:
        say("[ERR] 没有任务提交成功")
        result["error"] = "all submissions failed"
        result["submit_errors"] = submit_errors
        return finish(1)
    say(f"[OK] 提交 {len(submitted)}/{len(jobs)}")

    if not args.wait:
        result["summary"] = {"total": len(jobs), "success": len(submitted),
                             "failed": len(submit_errors), "unfinished": 0}
        result["jobs"] = [{"label": l, "task_id": tid} for l, tid in submitted]
        result["submit_errors"] = submit_errors
        return finish(0 if not submit_errors else 2)

    rc, report = wait_and_report(submitted, args.token, base,
                                 max(1, args.poll_interval), args.timeout, args.out)
    result.update(report)
    if submit_errors:
        result["submit_errors"] = submit_errors
        say(f"[WARN] {len(submit_errors)} 个作业提交失败")
        rc = max(rc, 2)
    return finish(rc)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[INTERRUPTED]")
        sys.exit(130)
