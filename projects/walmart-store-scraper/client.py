"""沃尔玛店铺采集 API 客户端（零依赖，其他电脑拷这一个文件即可用）。

只用 Python 标准库（urllib），无需 pip install。

用法：
    # 一条命令采集一个店铺（自动提交 + 轮询等待 + 存 JSON）
    python client.py collect https://www.walmart.com/seller/1234567 --server http://10.20.214.125:8018

    # 常用参数
    python client.py collect 1234567 --server http://10.20.214.125:8018 \\
        --mode tagged --max-pages 2 --page-wait 45 --out result.json

    # 不等待，只要 task_id（之后随时查）
    python client.py collect 1234567 --server http://... --no-wait

    # 查任务结果 / 任务列表 / 健康检查
    python client.py status 1 --server http://...
    python client.py list --server http://...
    python client.py health --server http://...

    # 服务器要求 token 时（WALMART_API_TOKEN）
    python client.py collect 1234567 --server http://... --token my-secret

也支持作为库使用：
    from client import WalmartClient
    c = WalmartClient("http://10.20.214.125:8018")
    task = c.collect("1234567", max_pages=1, wait=True)
    for url in task["result"]["image_urls"]:
        print(url)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# API 调用不走系统代理（本机 v2rayN 会写 Windows 注册表代理，urllib 默认会继承）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class WalmartClient:
    def __init__(self, server: str, token: str = "", timeout: int = 30):
        self.server = server.rstrip("/")
        self.token = token
        self.timeout = timeout

    # ------------------------------------------------------------------ 基础
    def _request(self, method: str, path: str, body: dict | None = None,
                 params: dict | None = None) -> dict:
        url = f"{self.server}{path}"
        if params:
            params = {k: v for k, v in params.items() if v is not None}
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("X-Token", self.token)
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise RuntimeError(f"HTTP {e.code}: {detail}") from e

    # ------------------------------------------------------------------ 接口
    def health(self) -> dict:
        return self._request("GET", "/api/walmart/health")

    def submit(self, store_url: str, mode: str = "all",
               exclude_clothing: bool = False, max_pages: int | None = None,
               download: bool = False, page_wait: int | None = None,
               priority: int = 0, engine: str | None = None,
               view: str = "full", fields: str | None = None,
               include: str | None = None, tags: list | None = None,
               exclude_keywords: list | None = None,
               price_min: float | None = None, price_max: float | None = None,
               categories: list | None = None, ip: str | None = None,
               segment: str | None = None, exclude_ips: list | None = None,
               proxy_strategy: str | None = None,
               resume_page: int = 1) -> dict:
        """提交采集任务，返回 {task_id, seller_id, reused, cached}"""
        csv = lambda v: ",".join(v) if isinstance(v, list) else v
        return self._request("GET", "/api/walmart/collect", params={
            "store_url": store_url, "mode": mode,
            "exclude_clothing": "true" if exclude_clothing else None,
            "max_pages": max_pages, "download": "true" if download else None,
            "page_wait": page_wait, "priority": priority or None,
            "engine": engine, "view": view or None, "fields": fields,
            "include": include, "tags": csv(tags),
            "exclude_keywords": csv(exclude_keywords),
            "price_min": price_min, "price_max": price_max,
            "categories": csv(categories), "ip": ip, "segment": segment,
            "exclude_ips": csv(exclude_ips), "proxy_strategy": proxy_strategy,
            "resume_page": resume_page if resume_page and resume_page > 1 else None,
        })

    def submit_batch(self, items: list, defaults: dict | None = None,
                     callback_url: str | None = None,
                     concurrency: int | None = None) -> dict:
        return self._request("POST", "/api/v1/walmart/collect/batch", body={
            "items": items, "defaults": defaults or {},
            "callback_url": callback_url, "concurrency": concurrency,
        })

    def batch_status(self, batch_id: int, limit: int = 500,
                     offset: int = 0) -> dict:
        return self._request("GET", f"/api/v1/walmart/batch/{batch_id}",
                             params={"limit": limit, "offset": offset})

    def batch_results(self, batch_id: int, view: str = "compact",
                      fields: str | None = None,
                      include: str | None = None) -> dict:
        return self._request("GET", f"/api/v1/walmart/batch/{batch_id}/results",
                             params={"view": view, "fields": fields,
                                     "include": include})

    def status(self, task_id: int, view: str = "full",
               fields: str | None = None,
               include: str | None = None) -> dict:
        return self._request("GET", f"/api/walmart/tasks/{task_id}",
                             params={"view": view, "fields": fields,
                                     "include": include})

    def list(self, status_: str | None = None, limit: int = 20) -> dict:
        return self._request("GET", "/api/walmart/tasks",
                             params={"status": status_, "limit": limit})

    def cancel(self, task_id: int) -> dict:
        return self._request("DELETE", f"/api/walmart/tasks/{task_id}")

    def collect(self, store_url: str, mode: str = "all",
                exclude_clothing: bool = False, max_pages: int | None = None,
                download: bool = False, page_wait: int | None = None,
                wait: bool = True, timeout: int = 1800,
                poll_interval: int = 5, on_progress=None,
                priority: int = 0, engine: str | None = None,
                view: str = "full", fields: str | None = None,
                include: str | None = None, ip: str | None = None,
                segment: str | None = None,
                proxy_strategy: str | None = None,
                tags: list | None = None,
                exclude_keywords: list | None = None) -> dict:
        """提交并等待完成，返回最终任务 dict（status=success/failed/...）。

        wait=False 时立即返回提交响应。
        超时未完成时返回当前任务状态（可能仍在 running）。
        """
        resp = self.submit(store_url, mode, exclude_clothing, max_pages,
                           download, page_wait, priority, engine=engine,
                           ip=ip, segment=segment,
                           proxy_strategy=proxy_strategy,
                           tags=tags, exclude_keywords=exclude_keywords)
        if not wait:
            return resp
        task_id = resp["task_id"]
        deadline = time.time() + timeout
        last_status = ""
        while time.time() < deadline:
            t = self.status(task_id, view=view, fields=fields, include=include)
            s = t.get("status", "?")
            if s != last_status:
                if on_progress:
                    on_progress(t)
                last_status = s
            if s in ("success", "failed", "cancelled", "dead"):
                return t
            time.sleep(poll_interval)
        return self.status(task_id, view=view, fields=fields, include=include)


# ============================================================================
# CLI
# ============================================================================

def _fmt_progress(t: dict):
    s = t.get("status")
    extra = ""
    if s == "running":
        extra = "（浏览器采集中，翻页间隔较久属正常）"
    elif s == "success":
        extra = f"（商品数 {t.get('product_count')}）"
    elif s in ("failed", "cancelled"):
        extra = f"（{t.get('error_msg', '')}）"
    print(f"[{time.strftime('%H:%M:%S')}] 状态: {s} {extra}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="沃尔玛店铺采集 API 客户端",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python client.py collect 1234567 --server http://10.20.214.125:8018\n"
            "  python client.py collect 1234567 --server http://... --mode tagged --max-pages 2\n"
            "  python client.py status 1 --server http://...\n"
        ),
    )
    ap.add_argument("--server", required=True, help="API 地址，如 http://10.20.214.125:8018")
    ap.add_argument("--token", default="", help="服务端 WALMART_API_TOKEN（本地调用通常不用）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_c = sub.add_parser("collect", help="提交采集任务")
    p_c.add_argument("store", help="店铺链接或纯数字 seller_id")
    p_c.add_argument("--mode", default="all", choices=["all", "tagged", "custom"])
    p_c.add_argument("--exclude-clothing", action="store_true")
    p_c.add_argument("--max-pages", type=int, default=None)
    p_c.add_argument("--page-wait", type=int, default=None, help="翻页间隔秒")
    p_c.add_argument("--priority", type=int, default=0, help="任务优先级（0~100，越大越先）")
    p_c.add_argument("--download", action="store_true")
    p_c.add_argument("--engine", choices=["auto", "http", "browser"], default=None)
    p_c.add_argument("--view", default="full", choices=["full", "compact", "urls", "meta"])
    p_c.add_argument("--fields", default=None, help="商品字段白名单（逗号分隔）")
    p_c.add_argument("--ip", default=None, help="钉住出口 IP")
    p_c.add_argument("--segment", default=None, help="优先网段")
    p_c.add_argument("--proxy-strategy", default=None,
                     choices=["random", "round_robin", "on_fail", "score"])
    p_c.add_argument("--tags", default="", help="custom 模式标签（逗号分隔）")
    p_c.add_argument("--exclude-keywords", default="", help="标题排除词（逗号分隔）")
    p_c.add_argument("--no-wait", action="store_true", help="只提交不等待")
    p_c.add_argument("--timeout", type=int, default=1800, help="等待超时秒（默认 1800）")
    p_c.add_argument("--poll", type=int, default=5, help="轮询间隔秒（默认 5）")
    p_c.add_argument("--out", default="", help="结果保存 JSON 路径（默认不保存）")

    p_b = sub.add_parser("batch", help="批量采集（读 sellers.txt，每行一个店铺）")
    p_b.add_argument("file", help="店铺列表文件")
    p_b.add_argument("--mode", default="all", choices=["all", "tagged", "custom"])
    p_b.add_argument("--max-pages", type=int, default=4)
    p_b.add_argument("--page-wait", type=int, default=45)
    p_b.add_argument("--engine", choices=["auto", "http", "browser"], default=None)
    p_b.add_argument("--concurrency", type=int, default=8)
    p_b.add_argument("--view", default="compact",
                     choices=["full", "compact", "urls", "meta"])
    p_b.add_argument("--wait", action="store_true", help="等待整批完成并导出")
    p_b.add_argument("--poll", type=int, default=10)
    p_b.add_argument("--out", default="batch_results.ndjson")

    p_s = sub.add_parser("status", help="查任务状态/结果")
    p_s.add_argument("task_id", type=int)

    p_l = sub.add_parser("list", help="任务列表")
    p_l.add_argument("--status", default=None)
    p_l.add_argument("--limit", type=int, default=20)

    sub.add_parser("health", help="健康检查")

    args = ap.parse_args(argv)
    c = WalmartClient(args.server, token=args.token)

    if args.cmd == "health":
        print(json.dumps(c.health(), ensure_ascii=False))
        return 0

    if args.cmd == "status":
        print(json.dumps(c.status(args.task_id), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "list":
        data = c.list(args.status, args.limit)
        for t in data.get("items", []):
            print(f"#{t['id']}  {t['status']:<9} 店铺={t.get('seller_id') or t['store_input']}  "
                  f"商品数={t.get('product_count') if t.get('product_count') is not None else '-'}  "
                  f"{t.get('created_at', '')}")
        print(f"共 {data.get('total', 0)} 条")
        return 0

    if args.cmd == "batch":
        sellers = [ln.strip() for ln in open(args.file, encoding="utf-8")
                   if ln.strip() and not ln.strip().startswith("#")]
        defaults = {"mode": args.mode, "max_pages": args.max_pages,
                    "page_wait": args.page_wait}
        if args.engine:
            defaults["engine"] = args.engine
        r = c.submit_batch([{"store_url": s} for s in sellers],
                           defaults=defaults, concurrency=args.concurrency)
        print(f"批次 #{r['batch_id']} 已接受 {r['accepted']}/{r['total']}")
        if not args.wait:
            return 0
        bid = r["batch_id"]
        while True:
            s = c.batch_status(bid)["summary"]
            print(f"[{time.strftime('%H:%M:%S')}] done={s['done']}/{s['total']} "
                  f"running={s['running']} pending={s['pending']}")
            if s["done"] >= s["total"]:
                break
            time.sleep(args.poll)
        res = c.batch_results(bid, view=args.view)
        with open(args.out, "w", encoding="utf-8") as f:
            for t in res.get("items", []):
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
        print(f"已导出 {len(res.get('items', []))} 条 → {args.out}")
        return 0

    # collect
    t = c.collect(
        args.store, mode=args.mode, exclude_clothing=args.exclude_clothing,
        max_pages=args.max_pages, download=args.download, page_wait=args.page_wait,
        wait=not args.no_wait, timeout=args.timeout, poll_interval=args.poll,
        on_progress=_fmt_progress, priority=args.priority,
        engine=args.engine, view=args.view, fields=args.fields,
        ip=args.ip, segment=args.segment, proxy_strategy=args.proxy_strategy,
        tags=[x.strip() for x in args.tags.split(",") if x.strip()] or None,
        exclude_keywords=([x.strip() for x in args.exclude_keywords.split(",")
                           if x.strip()] or None),
    )
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=2)
        print(f"已保存: {args.out}")

    status = t.get("status")
    if status == "success":
        result = t.get("result") or {}
        urls = result.get("image_urls") or []
        count = result.get("product_count") or t.get("product_count") or 0
        print(f"\n✅ 采集成功: 店铺 {t.get('seller_id')}，商品 {count} 个，"
              f"图片链接 {len(urls) if urls else result.get('image_count', 0)} 条，"
              f"耗时 {result.get('cost_seconds', '?')}s")
        for u in urls[:10]:
            print(f"  {u}")
        if len(urls) > 10:
            print(f"  ...（其余 {len(urls) - 10} 条见任务结果）")
        print(f"\n完整结果: python client.py status {t['id']} --server {args.server}")
        return 0
    if status == "running":
        print(f"\n⏳ 仍在采集（等待超时）。稍后查询: python client.py status {t['id']} --server {args.server}")
        return 2
    print(f"\n❌ 任务未成功: {status} {t.get('error_msg', '')}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
