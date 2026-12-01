"""
沃尔玛店铺商品采集服务（API 版）统一入口

【推荐】API 服务模式（供其他电脑调用）：
    python main.py serve                       # 启动 FastAPI + 后台 worker（默认端口 8018）
    python main.py serve --port 8018 --host 0.0.0.0

【单次采集】命令行直接采集一个店铺（不启 API，适合自测）：
    python main.py collect https://www.walmart.com/seller/123456/cp/shopall
    python main.py collect 123456 --mode tagged --max-pages 2
    python main.py collect 123456 --exclude-clothing --download

【环境检查】：
    python main.py check-env                   # Python 版本 / Chrome / 端口 / 模块导入
"""

import argparse
import json
import sys
from pathlib import Path

# 让脚本可作为模块也可作为顶层入口运行
BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from utils.logger import get_logger

logger = get_logger("main")


# ============================================================================
# 子命令实现
# ============================================================================

def cmd_serve(args) -> int:
    """启动 API 服务（uvicorn + lifespan 自动起后台 worker）。"""
    import uvicorn

    from config.walmart_config import API_HOST, API_PORT

    host = args.host or API_HOST
    port = args.port or API_PORT

    # 启动前清理残留的项目 Chrome 进程（释放 profile LOCK / CDP 端口），
    # 保证 worker 第一次拉起浏览器时是干净状态。
    try:
        from utils.stealth_browser import kill_all_project_chrome
        kill_all_project_chrome()
    except Exception as e:
        logger.warning(f"[Serve] 启动前清理 Chrome 异常（忽略）: {e}")

    logger.info(f"========== 沃尔玛采集 API 服务启动 http://{host}:{port} ==========")
    logger.info(f"接口文档: http://{host}:{port}/docs   本地面板: http://127.0.0.1:{port}/admin")
    uvicorn.run("server:app", host=host, port=port, log_level="info")
    return 0


def cmd_collect(args) -> int:
    """命令行直接采集一个店铺，结果 JSON 打印到 stdout。"""
    from browser.walmart_store import parse_store_input, run_store_collect

    seller_id = parse_store_input(args.store)

    logger.info(
        f"[Collect] seller={seller_id} mode={args.mode} "
        f"max_pages={args.max_pages} exclude_clothing={args.exclude_clothing} "
        f"download={args.download} page_wait={args.page_wait}"
    )
    products, ok, reason = [], False, ""
    outcome = run_store_collect(
        args.store,
        mode=args.mode,
        exclude_clothing=args.exclude_clothing,
        max_pages=args.max_pages,
        download_images=args.download,
        page_wait=args.page_wait,
    )
    products = outcome.products
    ok = outcome.ok
    reason = outcome.reason

    out = {
        "ok": ok,
        "reason": reason,
        "error_code": outcome.error_code.value,
        "partial": outcome.partial,
        "missing_pages": outcome.missing_pages,
        "empty_store": outcome.empty_store,
        "seller_id": seller_id,
        "store_input": args.store,
        "params": {
            "mode": args.mode,
            "exclude_clothing": args.exclude_clothing,
            "max_pages": args.max_pages,
            "download": args.download,
            "page_wait": args.page_wait,
        },
        "product_count": len(products),
        "image_urls": [p.get("image_url") for p in products if p.get("image_url")],
        "products": products if not args.preview else products[:args.preview],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_check_env(args) -> int:
    """环境依赖检查（Python 版本、Chrome、端口、模块导入、requirements）"""
    from scripts.check_env import main as check_env_main
    return check_env_main()


def cmd_proxy_check(args) -> int:
    """代理池抽检（段级 / 块级剪枝）"""
    from scripts.proxy_check import main as proxy_check_main
    argv = []
    if args.per_seg:
        argv += ["--per-seg", str(args.per_seg)]
    if args.sample:
        argv += ["--sample", args.sample]
    if args.timeout:
        argv += ["--timeout", str(args.timeout)]
    if args.gap is not None:
        argv += ["--gap", str(args.gap)]
    if args.full:
        argv.append("--full")
    if args.check_url:
        argv += ["--check-url", args.check_url]
    if args.prune:
        argv.append("--prune")
    if args.scan_blocks:
        argv.append("--scan-blocks")
    if args.ss:
        argv.append("--ss")
    if args.scan_ips:
        argv.append("--scan-ips")
    if args.tries is not None:
        argv += ["--tries", str(args.tries)]
    if args.scan_concurrency is not None:
        argv += ["--scan-concurrency", str(args.scan_concurrency)]
    return proxy_check_main(argv)


def cmd_clean_tasks(args) -> int:
    """清理历史任务记录"""
    import task_db
    task_db.init_table()
    statuses = [s.strip() for s in (args.status or "").split(",") if s.strip()] or None
    if statuses:
        bad = [s for s in statuses if s not in task_db.VALID_STATUSES]
        if bad:
            print(f"无效状态: {bad}（可选 {task_db.VALID_STATUSES}）")
            return 1
    before = task_db.count_tasks()
    deleted = task_db.delete_tasks(keep_last=args.keep, statuses=statuses)
    after = task_db.count_tasks()
    print(f"清理完成：删除 {deleted} 条（{before} → {after}），保留最近 {args.keep} 条"
          + (f"，状态过滤: {statuses}" if statuses else ""))
    return 0


def cmd_replay(args) -> int:
    """重放 dead/failed/cancelled 任务（重置为 pending）。"""
    import task_db
    task_db.init_table()
    ids = list(args.task_id or [])
    if not ids:
        ids = [t["id"] for t in task_db.list_tasks(status=args.status,
                                                   limit=args.limit)]
    n = sum(1 for i in ids if task_db.replay_task(i))
    print(f"重放完成：{n}/{len(ids)} 个任务回到 pending")
    return 0 if n or not ids else 1


def cmd_xtable_bridge(args) -> int:
    """xtable 图片下载池桥接：轮询待处理 → 采集 → 写回同一行。"""
    from xtable_bridge import run_bridge
    return run_bridge(once=args.once, poll=args.poll, api_base=args.api_base)



def cmd_proxy_census(args) -> int:
    """限速代理池普查（后台线程执行）。"""
    from utils.proxy_census import start_census
    print(start_census(args.max_ips, args.per_segment))
    return 0


def _gate_requires_gpu() -> bool:
    try:
        from config.settings import settings
        return bool(getattr(settings, "gate_require_gpu", True))
    except Exception:
        return True


def cmd_gate(args) -> int:
    """一致性闸门自检：真实 Chrome 跑 https://example.com 并输出探针结果。"""
    import json as _json
    from utils.stealth_browser import StealthBrowserManager
    from utils.stealth_gate import run_gate

    proxy_server = None
    ip = (args.ip or "").strip()
    if ip:
        from utils.proxy_pool import get_proxy_pool
        get_proxy_pool()  # 触发代理池加载（all_ips/proxies.txt）
        from utils.ss_proxy_manager import SSProxyManager
        mgr = SSProxyManager.get()
        info = next((i for i in mgr.infos() if i.remote_ip == ip), None)
        if info is None:
            print(f"代理池中找不到 {ip}")
            return 1
        if not mgr.ensure_started(info):
            print(f"该 IP 本地中继启动失败: {ip}")
            return 1
        proxy_server = info.to_playwright().get("server")
        print(f"出口: {ip} → {proxy_server}")
    else:
        print("未指定 --ip：直连跑闸门（仅用于本机探针自检）")

    mgr_b = StealthBrowserManager.get_instance(9231, str(Path("browser_profile_gate")), "gate")
    try:
        stealth_opts = None
        if ip:
            from utils.ip_identity import stealth_opts_for
            stealth_opts = stealth_opts_for(ip)
        ctx = mgr_b.get_or_create_context(proxy=proxy_server, stealth_opts=stealth_opts,
                                          identity_ip=ip or None)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # 与生产链路一致：先按 GeoIP 覆盖时区/语言，再跑探针
        if ip:
            try:
                from utils.ip_identity import get_identity
                tz = (get_identity(ip) or {}).get("timezone")
                if tz:
                    cdp = ctx.new_cdp_session(page)
                    cdp.send("Emulation.setTimezoneOverride", {"timezoneId": tz})
                    try:
                        cdp.send("Emulation.setLocaleOverride", {"locale": "en-US"})
                    except Exception:
                        pass
            except Exception as e:
                print(f"时区覆盖失败: {e}")
        page.goto("https://example.com/", wait_until="domcontentloaded", timeout=20000)
        from utils.ip_identity import get_identity
        ident = get_identity(ip) if ip else None
        result = run_gate(page, identity=ident)
        detail = result.get("detail") or {}
        if ip:
            try:
                from utils.ip_identity import record_gate
                record_gate(ip, bool(result.get("ok")), detail.get("renderer"),
                            list(result.get("failures") or []))
            except Exception:
                pass
        out = {
            "ok": result.get("ok"),
            "failures": result.get("failures"),
            "renderer": detail.get("renderer"),
            "ua": detail.get("ua"),
            "tz": detail.get("tz"),
            "lang": detail.get("lang"),
            "leak_ips": detail.get("leak_ips"),
        }
        print(_json.dumps(out, ensure_ascii=False, indent=2))
        try:
            out_path = Path("logs") / "gate_last.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                _json.dumps({"ip": ip or "direct",
                             "gate_require_gpu": _gate_requires_gpu(),
                             **out}, ensure_ascii=False, indent=2),
                encoding="utf-8")
            print(f"已写入 {out_path}")
        except Exception:
            pass
        return 0 if result.get("ok") else 1
    finally:
        try:
            mgr_b.shutdown()
        except Exception:
            pass


def cmd_ladder(args) -> int:
    """失败阶梯状态：查看 / 清理 / 冻结 persona。"""
    import json as _json
    import time as _t
    from utils import ladder

    if args.clear:
        ladder._state = {}
        ladder._loaded = True
        ladder._save()
        print("阶梯状态已清空")
        return 0
    if args.freeze:
        ladder.freeze_persona(args.freeze, hours=args.hours)
        print(f"已冻结 persona {args.freeze}（{args.hours or 24}h）")
        return 0
    ladder._load()
    state = getattr(ladder, "_state", {}) or {}
    rows = []
    now = _t.time()
    for k, v in list(state.items()):
        if k.startswith("combo:"):
            seller, exit_ip = k[6:].split("||", 1)
            rows.append({
                "type": "combo", "seller": seller, "exit": exit_ip,
                "fails": v.get("fails", 0),
                "quarantined": bool(v.get("quarantined")),
            })
        elif k.startswith("target:"):
            rows.append({
                "type": "target", "seller": k[7:],
                "quit": bool(v.get("quit")),
                "exits": v.get("quarantined_exits") or [],
            })
        elif k.startswith("persona:"):
            until = float(v.get("frozen_until", 0) or 0)
            rows.append({
                "type": "persona", "ip": k[8:],
                "frozen": until > now,
                "remain_h": round(max(0.0, until - now) / 3600, 1),
            })
    print(_json.dumps({"entries": len(rows), "rows": rows},
                      ensure_ascii=False, indent=2))
    return 0


def cmd_worker(args) -> int:
    """启动采集 worker。

    - 默认：本进程内线程模式（兼容）
    - WALMART_WORKER_MODE=process 或 --mode process：监督进程 + 每实例子进程
    - --instance walmart_a：只跑指定实例（供监督进程子进程使用）
    """
    import time as _time

    import task_db
    from config.settings import settings
    from config.walmart_config import WALMART_INSTANCES
    from worker import start_worker, stop_worker

    task_db.init_table()
    logger.info(f"[Worker] 任务队列后端: {task_db.backend_name()}")

    if args.instance:
        cfgs = [c for c in WALMART_INSTANCES if c["instance_id"] in args.instance]
        if not cfgs:
            print(f"未知实例: {args.instance}（可选 {[c['instance_id'] for c in WALMART_INSTANCES]}）")
            return 1
        # 子进程只负责自己的浏览器实例；HTTP 吞吐池由主进程/线程模式统一提供，
        # 避免每个子进程重复拉起整套 HTTP worker。
        start_worker(instances=cfgs, with_dispatcher=not args.no_dispatcher,
                     with_http=False)
    else:
        mode = (args.mode or settings.worker_mode).lower()
        if mode == "process":
            from worker_supervisor import start_supervisor, stop_supervisor
            start_supervisor()
            logger.info("[Worker] 监督进程模式已启动（每实例一个子进程）")
        else:
            start_worker()

    logger.info("[Worker] 已启动，按 Ctrl+C 退出")
    try:
        while True:
            _time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if not args.instance:
            from worker_supervisor import stop_supervisor
            stop_supervisor()
        stop_worker()
    logger.info("[Worker] 已停止")
    return 0


def cmd_gen_proxies(args) -> int:
    """从 accounts 表生成 SS 代理池（proxies.txt / all_ips.txt）"""
    from scripts.gen_proxies_from_db import main as gen_main
    argv = []
    if args.site:
        argv += ["--site", args.site]
    if args.start is not None:
        argv += ["--start", str(args.start)]
    if args.end is not None:
        argv += ["--end", str(args.end)]
    if args.status:
        argv += ["--status", args.status]
    return gen_main(argv)


def cmd_proxy_geo(args) -> int:
    """代理 IP 归属地标签（GeoIP）+ 时区统计"""
    from utils.proxy_geo import ensure_geo, region_label, summarize, timezone_for
    from utils.ss_proxy_manager import parse_ss_uri
    from config.walmart_config import ALL_IPS_FILE, PROXY_POOL_FILE

    src = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE
    ips = []
    for line in src.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("ss://"):
            parsed = parse_ss_uri(line)
            if parsed:
                ips.append(parsed[0])
    if not ips:
        print("代理池为空")
        return 1
    stat = ensure_geo(ips, only_missing=not args.refresh)
    print(f"归属地: 共 {stat['total']}，已有 {stat['known']}，新增 {stat['added']}，失败 {stat['failed']}")
    print("国家分布:", summarize(ips))
    # 非美国 IP 警告
    non_us = [ip for ip in ips
              if (region_label(ip) or "").split("-")[0] not in ("US", "")]
    if non_us:
        print(f"⚠️ 非美国 IP {len(non_us)} 个（前 10）: {non_us[:10]}")
    # 时区分布
    tz_count: dict = {}
    for ip in ips:
        tz = timezone_for(ip) or "UNKNOWN"
        tz_count[tz] = tz_count.get(tz, 0) + 1
    print("时区分布:")
    for tz, n in sorted(tz_count.items(), key=lambda x: -x[1]):
        print(f"  {tz:28s} {n}")
    return 0 if (stat["failed"] == 0 or stat["added"] > 0) else 1


def cmd_ip_list(args) -> int:
    """列出 IP 身份档案（指纹/时区/Cookie 热状态），可对比代理池。"""
    from utils.ip_identity import snapshot

    items = snapshot()
    pool_ips = set(_pool_ips())
    if args.pool_only:
        items = [i for i in items if i["ip"] in pool_ips]
    items.sort(key=lambda x: [int(p) for p in x["ip"].split(".")] if all(
        p.isdigit() for p in x["ip"].split(".")) else [0])
    print(f"IP 身份档案: {len(items)} 个（代理池 {len(pool_ips)} 个 IP）")
    fmt = "{:<16} {:<10} {:<22} {:<34} {:>5} {:>4} {:>4}  {}"
    print(fmt.format("IP", "地区", "时区", "设备指纹", "成功", "失败", "令牌", "在池"))
    for i in items:
        print(fmt.format(
            i["ip"], i["region"] or "-", i["timezone"] or "-",
            (i["renderer"] or "-")[:32], i["success"], i["fail"],
            "热" if i["warm_cookie"] else "无",
            "是" if i["ip"] in pool_ips else "否",
        ))
    return 0


def cmd_ip_reset(args) -> int:
    """重置指定 IP 的身份（重新生成指纹 + 清空 Cookie 罐）。"""
    from utils.ip_identity import reset_identity

    if args.all:
        from utils.ip_identity import snapshot
        n = 0
        for i in snapshot():
            reset_identity(i["ip"])
            n += 1
        print(f"已重置 {n} 个 IP 身份")
        return 0
    if not args.ip:
        print("用法: python main.py ip-reset <IP>（--all 重置全部）")
        return 1
    ok = reset_identity(args.ip)
    print("已重置" if ok else "重置失败（IP 为空）", args.ip)
    return 0 if ok else 1


def cmd_ip_prune(args) -> int:
    """清理已不在代理池中的 IP 身份档案与 Cookie 罐。"""
    from utils.ip_identity import prune

    n = prune(_pool_ips())
    print(f"已清理 {n} 个失效 IP 身份（Cookie 罐同步删除）")
    return 0


def _pool_ips() -> list:
    """读取代理池文件中的全部 IP。"""
    from config.walmart_config import ALL_IPS_FILE, PROXY_POOL_FILE
    from utils.ss_proxy_manager import parse_ss_uri

    src = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE
    out = []
    if not src.exists():
        return out
    for line in src.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parsed = parse_ss_uri(s)
        if parsed:
            out.append(parsed[0])
    return out


# ============================================================================
# 子命令解析器
# ============================================================================

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="沃尔玛店铺商品采集服务：传店铺链接 → 采集全部商品图片链接（API / CLI）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python main.py serve                                  # 启动 API 服务（默认 0.0.0.0:8018）\n"
            "  python main.py collect 123456                         # 单店采集（全量模式）\n"
            "  python main.py collect 123456 --mode tagged           # 只采带促销标签商品\n"
            "  python main.py collect 123456 --max-pages 2 --download  # 限 2 页并下载图片\n"
            "  python main.py check-env                              # 环境自检\n"
        ),
    )
    sub = p.add_subparsers(dest="command", metavar="<command>")

    # ---- serve: API 服务 ----
    p_serve = sub.add_parser("serve", help="启动 API 服务（FastAPI + 后台采集 worker）")
    p_serve.add_argument("--host", type=str, default=None,
                         help="监听地址，默认取 WALMART_API_HOST（0.0.0.0）")
    p_serve.add_argument("--port", type=int, default=None,
                         help="监听端口，默认取 WALMART_API_PORT（8018）")

    # ---- collect: 单店采集 ----
    p_col = sub.add_parser("collect", help="命令行直接采集一个店铺，JSON 输出")
    p_col.add_argument("store", type=str,
                       help="店铺链接或纯数字 seller_id")
    p_col.add_argument("--mode", type=str, default="all", choices=["all", "tagged"],
                       help="all=全部商品（默认）/ tagged=仅带促销标签商品")
    p_col.add_argument("--exclude-clothing", action="store_true",
                       help="跳过服装类商品（标题关键词判定）")
    p_col.add_argument("--max-pages", type=int, default=None,
                       help="最多翻页数（默认翻到空店为止）")
    p_col.add_argument("--download", action="store_true",
                       help="下载商品图片到本地")
    p_col.add_argument("--page-wait", type=int, default=None,
                       help="翻页间隔秒（默认走配置 90~120s 随机）")
    p_col.add_argument("--preview", type=int, default=0,
                       help="只打印前 N 条商品（0=全部打印）")

    # ---- check-env ----
    sub.add_parser("check-env", help="环境依赖检查（Python 版本、Chrome、端口、模块导入）")

    # ---- proxy-check: 代理池段级抽检 ----
    p_pc = sub.add_parser("proxy-check", help="SS 代理池抽检（--scan-blocks 按块剪枝）")
    p_pc.add_argument("--per-seg", type=int, default=1, help="每段抽检 IP 数（默认 1）")
    p_pc.add_argument("--sample", choices=["mid", "random"], default="mid",
                      help="抽样方式：mid=段中间 IP（默认）/ random=随机")
    p_pc.add_argument("--timeout", type=float, default=6.0, help="探测超时秒（默认 6）")
    p_pc.add_argument("--gap", type=float, default=2.0, help="段间隔秒（默认 2，防 GFW 阻断）")
    p_pc.add_argument("--full", action="store_true", help="追加 SS 隧道 + 端到端验证")
    p_pc.add_argument("--check-url", default=None,
                      help="--full 探测目标（默认 ipify；可传 https://www.walmart.com/）")
    p_pc.add_argument("--prune", action="store_true", help="剔除失败段（重写 proxies.txt）")
    p_pc.add_argument("--scan-blocks", action="store_true",
                      help="按块探测：每段 16 块各探 1 个代表，只保留存活块")
    p_pc.add_argument("--ss", action="store_true",
                      help="配合 --scan-blocks：SS 隧道 + 真实目标验证（精筛，推荐）")
    p_pc.add_argument("--scan-ips", action="store_true",
                      help="逐 IP 精筛清理（池内每个 IP 单独验证，剔除弱 IP）")
    p_pc.add_argument("--tries", type=int, default=2,
                      help="--scan-ips 每 IP 尝试次数（默认 2）")
    p_pc.add_argument("--scan-concurrency", type=int, default=8,
                      help="块探测并发数（默认 8）")

    # ---- gen-proxies: 从 DB 生成代理池 ----
    p_gp = sub.add_parser("gen-proxies", help="从 accounts 表生成 SS 代理池文件")
    p_gp.add_argument("--site", default="us", help="站点过滤（默认 us）")
    p_gp.add_argument("--start", type=int, default=2, help="每段起始尾号（默认 2）")
    p_gp.add_argument("--end", type=int, default=241, help="每段结束尾号（默认 241）")
    p_gp.add_argument("--status", default="", help="账号状态过滤（默认不过滤）")

    # ---- clean-tasks: 清理历史任务 ----
    p_ct = sub.add_parser("clean-tasks", help="清理历史任务记录（可保留最近 N 条）")
    p_ct.add_argument("--keep", type=int, default=20, help="保留最近 N 条（默认 20，0=全删）")
    p_ct.add_argument("--status", type=str, default="",
                      help="只删指定状态，逗号分隔（如 failed,cancelled；默认全部）")

    # ---- proxy-geo: 代理 IP 归属地标签 ----
    p_geo = sub.add_parser("proxy-geo", help="代理 IP 归属地/时区标签（供时区联动）")
    p_geo.add_argument("--refresh", action="store_true", help="强制刷新全部 IP（默认只补缺失）")

    # ---- ip-list / ip-reset / ip-prune: IP 身份档案 ----
    p_il = sub.add_parser("ip-list", help="列出 IP 身份档案（指纹/时区/Cookie 状态）")
    p_il.add_argument("--pool-only", action="store_true", help="只看当前代理池内的 IP")
    p_ir = sub.add_parser("ip-reset", help="重置 IP 身份（重新抽指纹 + 清空 Cookie 罐）")
    p_ir.add_argument("ip", nargs="?", default="", help="要重置的 IP")
    p_ir.add_argument("--all", action="store_true", help="重置全部 IP 身份")
    sub.add_parser("ip-prune", help="清理已不在代理池中的 IP 身份与 Cookie 罐")

    # ---- worker: 仅启动采集 worker（多机部署）----
    p_wk = sub.add_parser("worker", help="仅启动采集 worker（线程/进程监督模式）")
    p_wk.add_argument("--instance", action="append", default=None,
                      help="只运行指定实例（可重复；监督子进程使用）")
    p_wk.add_argument("--no-dispatcher", action="store_true",
                      help="不启动回调投递器（子进程使用）")
    p_wk.add_argument("--mode", choices=["thread", "process"], default=None,
                      help="worker 模式（默认取 WALMART_WORKER_MODE）")

    # ---- replay: 重放死信/失败任务 ----
    p_rp = sub.add_parser("replay", help="重放 dead/failed/cancelled 任务（重置为 pending）")
    p_rp.add_argument("--task-id", action="append", type=int, default=None,
                      help="指定任务 ID（可重复；不传则按状态批量）")
    p_rp.add_argument("--status", default="dead",
                      choices=["dead", "failed", "cancelled"],
                      help="批量重放的状态（默认 dead）")
    p_rp.add_argument("--limit", type=int, default=50, help="批量上限（默认 50）")

    # ---- proxy-census: 限速池普查 ----
    p_cs = sub.add_parser("proxy-census", help="限速代理池普查（主动验证，严格节流）")
    p_cs.add_argument("--max-ips", type=int, default=None,
                      help="本次最多探测 IP 数（默认 WALMART_CENSUS_MAX_PER_HOUR）")
    p_cs.add_argument("--per-segment", type=int, default=1,
                      help="每段抽样数（默认 1，最大 3）")

    # ---- gate: 一致性闸门自检 ----
    p_gt = sub.add_parser("gate", help="一致性闸门自检（真实 Chrome 跑探针）")
    p_gt.add_argument("--ip", default="", help="用该代理 IP 跑（默认直连，仅自检用）")

    # ---- ladder: 失败阶梯状态 ----
    p_ld = sub.add_parser("ladder", help="失败阶梯状态（查看 / --clear / --freeze IP）")
    p_ld.add_argument("--clear", action="store_true", help="清空阶梯状态")
    p_ld.add_argument("--freeze", default="", help="冻结指定 persona IP")
    p_ld.add_argument("--hours", type=float, default=None, help="冻结时长（默认 24h）")

    # ---- xtable-bridge: 图片下载池任务桥接 ----
    p_xb = sub.add_parser("xtable-bridge",
                          help="xtable 图片下载池：轮询待处理 → 采集 → 写回同一行")
    p_xb.add_argument("--once", action="store_true", help="只处理一个任务后退出（测试用）")
    p_xb.add_argument("--poll", type=float, default=None,
                      help="空闲轮询间隔秒（默认 XTABLE_POLL_SECONDS=5）")
    p_xb.add_argument("--api-base", default=None,
                      help="采集服务地址（默认 WALMART_API_BASE 或 http://127.0.0.1:8018）")

    return p


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    try:
        return {
            "serve": cmd_serve,
            "collect": cmd_collect,
            "check-env": cmd_check_env,
            "proxy-check": cmd_proxy_check,
            "proxy-geo": cmd_proxy_geo,
            "gen-proxies": cmd_gen_proxies,
            "clean-tasks": cmd_clean_tasks,
            "worker": cmd_worker,
            "ip-list": cmd_ip_list,
            "ip-reset": cmd_ip_reset,
            "ip-prune": cmd_ip_prune,
            "replay": cmd_replay,
            "proxy-census": cmd_proxy_census,
            "gate": cmd_gate,
            "ladder": cmd_ladder,
            "xtable-bridge": cmd_xtable_bridge,
        }[args.command](args)
    except KeyboardInterrupt:
        logger.warning("⚠️ 收到中断信号，退出")
        return 130


if __name__ == "__main__":
    sys.exit(main())
