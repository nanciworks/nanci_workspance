"""related 浏览器采集：真实渲染后抓 FBT / similar / sponsored / 看了又看 商品位。

背景：HTTP SSR 里 athModule 只有广告追踪元数据（base64），商品位由前端异步
注入；必须用真实浏览器渲染后从 DOM 提取。单任务成本约 40~70s，仅按需使用：
`task_type=related` + `engine=browser`。

输出与 HTTP 版对齐：
    data.related = {
        frequently_bought_together: [...],
        similar_items: [...],
        sponsored: [...],
        customers_also_viewed: [...],
        people_also_searched: [],
        related_topics: [],
    }
"""
from __future__ import annotations

import re
import socket
import tempfile
from typing import Optional

from config.settings import settings
from core import walmart_urls as u
from core.errors import CollectError, ErrorCode
from core.models import CollectOutcome
from utils.logger import get_logger
from utils.proxy_pool import get_proxy_pool

logger = get_logger("related_browser")

_ITEM_ID_RE = re.compile(r"/ip/(?:[^/]+/)?(\d{4,15})")

# 从渲染后的 DOM 按模块收集 /ip/ 链接。分组依据：data-testid 前缀 + 标题文案。
_GROUPS_JS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 140);
  const linksIn = (el) => {
    const seen = new Set(); const out = [];
    el.querySelectorAll('a[href*="/ip/"]').forEach(a => {
      const href = a.getAttribute('href') || '';
      if (!href || seen.has(href)) return;
      const img = a.querySelector('img');
      const title = clean(a.getAttribute('aria-label') || a.innerText)
                    || clean((img && (img.alt || img.getAttribute('title'))) || '');
      const image = (img && (img.currentSrc || img.src)) || '';
      seen.add(href);
      out.push({href, title, image});
    });
    return out;
  };
  const headingLinks = (re) => {
    const out = [];
    document.querySelectorAll('h2,h3').forEach(h => {
      const t = clean(h.innerText);
      if (!re.test(t)) return;
      let el = h;
      for (let i = 0; i < 6 && el; i++) {
        el = el.parentElement;
        if (!el) break;
        const ls = linksIn(el);
        if (ls.length) { out.push(...ls); break; }
      }
    });
    return out;
  };
  const similar = [];
  document.querySelectorAll('[data-testid^="horizontal-scroller-Similar items"]')
    .forEach(el => similar.push(...linksIn(el)));
  const fbt = headingLinks(/frequently bought together|recommended pairings|complete the look/i);
  const alsoBought = headingLinks(/based on what customers bought|customers also/i);
  const all = [];
  document.querySelectorAll('a[href*="/ip/"]').forEach(a => {
    const href = a.getAttribute('href') || '';
    if (!href) return;
    const img = a.querySelector('img');
    all.push({
      href,
      title: clean(a.getAttribute('aria-label') || a.innerText)
             || clean((img && (img.alt || img.getAttribute('title'))) || ''),
      image: (img && (img.currentSrc || img.src)) || '',
      sponsored: /[?&](ssp|athAsset)=/i.test(href),
    });
  });
  return {similar, fbt, also_bought: alsoBought, all};
}
"""


def _free_port(start: int = 9340, tries: int = 80) -> int:
    for p in range(start, start + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return 9340


def _norm_links(links: list, exclude_id: str, limit: int = 24) -> list:
    out, seen = [], set()
    for ln in links or []:
        href = (ln.get("href") or "").split("?")[0]
        m = _ITEM_ID_RE.search(href)
        if not m:
            continue
        iid = m.group(1)
        if iid == exclude_id or iid in seen:
            continue
        seen.add(iid)
        out.append({
            "item_id": iid,
            "title": ln.get("title") or None,
            "product_url": ("https://www.walmart.com" + href) if href.startswith("/")
                           else href,
            "image_url": ln.get("image") or None,
        })
        if len(out) >= limit:
            break
    return out


def run_related_browser(item_id: str, params: dict,
                        instance_cfg: Optional[dict] = None,
                        cancel_check=None, progress_cb=None) -> CollectOutcome:
    from utils.ip_identity import get_identity, stealth_opts_for
    from utils.stealth_browser import StealthBrowserManager

    iid = u.parse_item_id(item_id or params.get("item_id") or "")
    if not iid:
        raise CollectError(ErrorCode.INVALID_INPUT, "invalid item_id")
    pool = get_proxy_pool()
    holder = f"rel_{(instance_cfg or {}).get('instance_id', 'default')}"
    info = pool.get(holder=holder, prefer_ip=params.get("ip"),
                    segment=params.get("segment"),
                    exclude_ips=params.get("exclude_ips"),
                    strategy=params.get("proxy_strategy") or "random",
                    min_interval_seconds=settings.ip_reuse_interval_seconds,
                    country=params.get("country"))
    if info is None:
        raise CollectError(ErrorCode.POOL_EXHAUSTED, "代理池无可用 IP（related browser）")
    ip = getattr(info, "remote_ip", "")
    country = getattr(info, "country", None) or params.get("country")
    server = (info.to_playwright() or {}).get("server") or ""
    opts = stealth_opts_for(ip, country=country)

    mgr = None
    try:
        mgr = StealthBrowserManager(cdp_port=_free_port(),
                                    profile_dir=tempfile.mkdtemp(prefix="wmt_rel_"),
                                    instance_id=holder)
        mgr.ensure_chrome(server)
        ctx = mgr.get_or_create_context(proxy=server, stealth_opts=opts,
                                        identity_ip=ip)
        try:
            from utils.anti_detect import load_cookies
            from utils.ip_identity import cookie_path
            load_cookies(ctx, path=cookie_path(ip))
        except Exception:
            pass
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # 一致性闸门（与 store 链路一致；失败按软失败继续）
        if bool(getattr(settings, "gate_required", True)):
            try:
                page.goto("https://example.com/", wait_until="domcontentloaded",
                          timeout=15000)
                from utils.stealth_gate import run_gate
                gate = run_gate(page, identity=get_identity(ip) or None)
                if not gate.get("ok"):
                    logger.warning(f"[Related] 闸门未过（软失败继续）: "
                                   f"{gate.get('failures')}")
            except Exception as e:
                logger.warning(f"[Related] 闸门异常（软失败继续）: {type(e).__name__}")

        url = u.product_url(iid)
        page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        try:
            page.wait_for_selector('a[href*="/ip/"]', timeout=15_000)
        except Exception:
            pass
        # 触发懒加载
        for _ in range(3):
            try:
                page.mouse.wheel(0, 3500)
            except Exception:
                pass
            page.wait_for_timeout(1800)

        data = page.evaluate(_GROUPS_JS)
        related = {
            "frequently_bought_together": _norm_links(data.get("fbt"), iid),
            "similar_items": _norm_links(data.get("similar"), iid),
            "sponsored": _norm_links([x for x in data.get("all", [])
                                      if x.get("sponsored")], iid),
            "customers_also_viewed": _norm_links(data.get("also_bought"), iid),
            "people_also_searched": [],
            "related_topics": [],
        }
        pool.report_success(info)
        try:
            from utils.anti_detect import save_cookies
            from utils.ip_identity import cookie_path
            save_cookies(ctx, path=cookie_path(ip))
        except Exception:
            pass
        logger.info(
            f"[Related] item={iid} fbt={len(related['frequently_bought_together'])} "
            f"similar={len(related['similar_items'])} "
            f"sponsored={len(related['sponsored'])} "
            f"also={len(related['customers_also_viewed'])}")
        return CollectOutcome(products=related["similar_items"], ok=True,
                              reason="ok",
                              data={"related": related, "item_id": iid},
                              pages_done=1)
    except CollectError:
        raise
    except Exception as e:
        pool.report_fail(info)
        raise CollectError(ErrorCode.EXTRACT_FAILED,
                           f"related browser: {type(e).__name__}: {str(e)[:150]}") from e
    finally:
        try:
            if mgr is not None:
                mgr.close()
        except Exception:
            pass
