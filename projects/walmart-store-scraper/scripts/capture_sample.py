"""真实站点样本采集脚本（一次一页，用于提取策略 fixtures / 直连可行性诊断）。

用法：
    python scripts/capture_sample.py 789 [--headless] [--wait 20]

产物（samples/）：
    seller_<id>_rendered.html      渲染后的 DOM
    seller_<id>.png                截图
    seller_<id>_next.json          __NEXT_DATA__（若存在）
    seller_<id>_api_<n>.json       捕获的 JSON 接口响应（orchestra/graphql）
    seller_<id>_report.json        诊断摘要（状态/商品数/接口列表）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT = ROOT / "samples"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("seller_id")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--wait", type=float, default=20.0)
    ap.add_argument("--url", default="")
    ap.add_argument("--proxy", default="", help="显式代理，如 socks5://127.0.0.1:10802")
    ap.add_argument("--ss", action="store_true", help="自动从代理池取 1 个 SS IP 建本地中继")
    ap.add_argument("--ip-index", type=int, default=0, help="--ss 时选择第 N 个代理")
    ap.add_argument("--solve-captcha", action="store_true", help="检测到验证码时尝试解算")
    args = ap.parse_args()

    proxy_server = args.proxy or ""
    geo_tz = "America/Los_Angeles"
    ss_mgr = None
    if args.ss:
        from utils.ss_proxy_manager import SSProxyManager, parse_ss_uri
        lines = [l.strip() for l in
                 (ROOT / "config" / "all_ips.txt").read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.strip().startswith("#")]
        uris = [l for l in lines if l.startswith("ss://")]
        if not uris:
            print("代理池为空")
            return 1
        picked = uris[min(max(0, args.ip_index), len(uris) - 1)]
        parsed = parse_ss_uri(picked)
        print("ss exit:", parsed[0], ":", parsed[1] if parsed else "-")
        try:
            from utils.proxy_geo import timezone_for
            geo_tz = timezone_for(parsed[0]) or geo_tz
        except Exception:
            pass
        print("geo timezone:", geo_tz)
        ss_mgr = SSProxyManager()
        ss_mgr.load_from_uris([picked])
        info = ss_mgr.get_proxy(strategy="random", holder="capture")
        if not info:
            print("SS 中继启动失败")
            return 1
        for _ in range(20):
            if info.started:
                break
            time.sleep(0.5)
        proxy_server = info.local_proxy
        print("ss relay:", proxy_server, "started=", info.started)

    from playwright.sync_api import sync_playwright

    from config.walmart_config import CHROME_PATH_CANDIDATES
    chrome = next((p for p in CHROME_PATH_CANDIDATES if Path(p).exists()), None)
    url = args.url or f"https://www.walmart.com/seller/{args.seller_id}/cp/shopall"
    OUT.mkdir(parents=True, exist_ok=True)
    tag = f"seller_{args.seller_id}"
    captured = []

    with sync_playwright() as p:
        profile = tempfile.mkdtemp(prefix="wmt_sample_")
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars",
            "--disable-quic",
        ]
        if not proxy_server:
            launch_args.append("--no-proxy-server")
        ctx_kwargs = dict(
            user_data_dir=profile,
            executable_path=chrome or None,
            headless=args.headless,
            args=launch_args,
            locale="en-US",
            timezone_id=geo_tz,
            viewport={"width": 1440, "height": 900},
        )
        if proxy_server:
            ctx_kwargs["proxy"] = {"server": proxy_server}
        ctx = p.chromium.launch_persistent_context(**ctx_kwargs)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(resp):
            try:
                u = resp.url
                if not any(k in u for k in ("orchestra", "graphql", "/api/", "item")):
                    return
                ct = (resp.headers or {}).get("content-type", "")
                if "json" not in ct or resp.status != 200:
                    return
                body = resp.text()
                if len(body) < 200:
                    return
                captured.append({"url": u, "status": resp.status,
                                 "content_type": ct, "body": body})
            except Exception:
                pass

        page.on("response", on_response)
        started = time.time()
        nav_error = ""
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            nav_error = f"{type(e).__name__}: {str(e)[:200]}"

        deadline = time.time() + max(1.0, args.wait)
        captcha = False
        while time.time() < deadline:
            time.sleep(2)
            try:
                from utils.anti_detect import detect_block_or_captcha
                status, snippet = detect_block_or_captcha(page)
                if status == "captcha":
                    captcha = True
                    if args.solve_captcha:
                        try:
                            from browser.captcha_handler import handle_captcha
                            res = handle_captcha(page)
                            print("captcha solve:", res)
                            if res in ("passed", "skipped"):
                                time.sleep(5)
                                captcha = False
                                continue
                        except Exception as e:
                            print("captcha solve err:", type(e).__name__, str(e)[:120])
                    break
                if status == "blocked":
                    break
            except Exception:
                pass

        html = ""
        try:
            html = page.content()
        except Exception:
            pass
        (OUT / f"{tag}_rendered.html").write_text(html, encoding="utf-8")

        try:
            page.screenshot(path=str(OUT / f"{tag}.png"), full_page=False)
        except Exception:
            pass

        m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>',
                      html, re.S)
        if m:
            (OUT / f"{tag}_next.json").write_text(m.group(1), encoding="utf-8")

        for i, c in enumerate(captured):
            (OUT / f"{tag}_api_{i}.json").write_text(c["body"], encoding="utf-8")

        products, extract_error = [], ""
        try:
            from browser.product_extractor import extract_products
            products = extract_products(page, args.seller_id, 1, mode="all",
                                        exclude_clothing=False)
        except Exception as e:
            extract_error = f"{type(e).__name__}: {str(e)[:200]}"

        report = {
            "seller_id": args.seller_id,
            "url": url,
            "final_url": page.url,
            "title": page.title(),
            "nav_error": nav_error,
            "captcha": captcha,
            "elapsed": round(time.time() - started, 1),
            "html_bytes": len(html),
            "products_extracted": len(products),
            "extract_strategy": getattr(products, "strategy", ""),
            "extract_total_count": getattr(products, "total_count", 0),
            "extract_raw_count": getattr(products, "raw_count", len(products)),
            "extract_error": extract_error,
            "sample_products": products[:3],
            "captured_responses": [
                {"url": c["url"], "bytes": len(c["body"]),
                 "has_itemstack": "itemStack" in c["body"]} for c in captured],
        }
        (OUT / f"{tag}_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            print(json.dumps(report, ensure_ascii=False, indent=2)[:4000])
        except UnicodeEncodeError:
            print(json.dumps(report, ensure_ascii=True, indent=2)[:4000])
        ctx.close()
        try:
            import shutil
            shutil.rmtree(profile, ignore_errors=True)
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
