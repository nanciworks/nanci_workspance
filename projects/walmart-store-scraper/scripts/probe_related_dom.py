# -*- coding: utf-8 -*-
"""一次性探针：真实渲染商品页，抓关联模块 DOM 结构（related 商品位）。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.ip_identity import stealth_opts_for  # noqa: E402
from utils.proxy_pool import get_proxy_pool  # noqa: E402
from utils.stealth_browser import StealthBrowserManager  # noqa: E402

ITEM = sys.argv[1] if len(sys.argv) > 1 else "2175060465"
URL = f"https://www.walmart.com/ip/{ITEM}"

pool = get_proxy_pool()
info = pool.get(holder="probe_dom")
if info is None:
    print("no proxy")
    sys.exit(1)
ip = getattr(info, "remote_ip", "")
country = getattr(info, "country", None)
print("exit:", ip, country)
opts = stealth_opts_for(ip, country=country)
mgr = StealthBrowserManager(cdp_port=9333,
                            profile_dir=tempfile.mkdtemp(prefix="wmt_probe_"),
                            instance_id="probe")
mgr.ensure_chrome(info.local_proxy)
ctx = mgr.get_or_create_context(proxy=info.local_proxy, stealth_opts=opts,
                                identity_ip=ip)
page = ctx.pages[0] if ctx.pages else ctx.new_page()
page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
time.sleep(10)
try:
    page.mouse.wheel(0, 4000)
    time.sleep(3)
    page.mouse.wheel(0, 4000)
    time.sleep(3)
except Exception:
    pass

data = page.evaluate("""() => {
  const linksIn = (el, max) => {
    const seen = new Set(); const out = [];
    el.querySelectorAll('a[href*="/ip/"]').forEach(a => {
      const href = a.getAttribute('href') || '';
      if (!href || seen.has(href)) return;
      let title = (a.getAttribute('aria-label') || a.innerText || '').trim();
      title = title.replace(/\\s+/g, ' ').slice(0, 120);
      if (!title) {
        const img = a.querySelector('img');
        title = (img && (img.alt || img.getAttribute('title'))) || '';
      }
      seen.add(href);
      out.push({href, title});
    });
    return out.slice(0, max);
  };
  const groups = [];
  document.querySelectorAll('[data-testid]').forEach(el => {
    const tid = el.getAttribute('data-testid') || '';
    if (!/p13n|similar|sponsor|carousel|shelf|also|pair|bought/i.test(tid)) return;
    const ls = linksIn(el, 24);
    if (ls.length) groups.push({kind: 'testid', id: tid, count: ls.length, links: ls});
  });
  document.querySelectorAll('h2,h3').forEach(h => {
    const t = (h.innerText || '').trim();
    if (!/similar|sponsor|bought|pair|recommend|customers also/i.test(t)) return;
    let el = h;
    for (let i = 0; i < 6 && el; i++) {
      el = el.parentElement;
      if (!el) break;
      const ls = linksIn(el, 24);
      if (ls.length) { groups.push({kind: 'heading', id: t, count: ls.length, links: ls}); break; }
    }
  });
  const out = {headings: [], testids: [], groups: []};
  document.querySelectorAll('h1,h2,h3,h4,[role=heading]').forEach(h => {
    const t = (h.innerText || '').trim();
    if (t && t.length < 120) out.headings.push(t);
  });
  const seen = new Set();
  document.querySelectorAll('[data-testid]').forEach(e => {
    const v = e.getAttribute('data-testid');
    if (v && !seen.has(v)) { seen.add(v); out.testids.push(v); }
  });
  out.groups = groups;
  return out;
}""")

# 只保留可能相关的模块线索
kw = ("frequent", "similar", "sponsor", "customer", "also", "bought", "related",
      "carousel", "shelf", "recommend")
sel = {
    "testids": [t for t in data["testids"] if any(k in t.lower() for k in kw)],
    "headings": [h for h in data["headings"] if any(k in h.lower() for k in kw)],
    "groups": [{"kind": g["kind"], "id": g["id"][:60], "count": g["count"],
                "sample": g["links"][:3]} for g in data["groups"]],
}
print(json.dumps(sel, ensure_ascii=False, indent=1)[:3500])
out = ROOT / "data" / "_calib" / f"related_dom_{ITEM}.json"
out.write_text(json.dumps({"url": URL, "data": data}, ensure_ascii=False),
               encoding="utf-8")
print("saved:", out, "bytes:", out.stat().st_size)
mgr.close()
