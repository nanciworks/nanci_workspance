# -*- coding: utf-8 -*-
"""一次性校准探针：抓 1P/3P 商品页原始 __NEXT_DATA__，定位编码/履约/销量真实路径。

用法：python scripts/probe_item_fields.py [item_id ...]
默认探测一组已知 1P + 3P 样本。产物：data/_calib/probe_<id>.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import walmart_urls as u  # noqa: E402
from engines.discovery_engine import _next_data, _request  # noqa: E402
from engines.http_engine import _acquire, _drop  # noqa: E402

# 已知样本：1P（Walmart 自营卖家 F55CDC…）与 3P
DEFAULT_IDS = ["2175060465", "106259311", "10719986", "16136959475"]
WMT_SELLER = "F55CDC31AB754BB68FE0B39041159D63"


def _find_paths(node, wanted, path="", out=None, depth=0):
    if out is None:
        out = []
    if depth > 12:
        return out
    if isinstance(node, dict):
        for k, v in node.items():
            p = f"{path}.{k}"
            if k.lower() in wanted:
                sv = json.dumps(v, ensure_ascii=False)[:120] if not isinstance(v, str) else v[:120]
                if sv not in ("null", '""', "[]", "{}"):
                    out.append((p, sv))
            if isinstance(v, (dict, list)):
                _find_paths(v, wanted, p, out, depth + 1)
    elif isinstance(node, list):
        for i, v in enumerate(node[:30]):
            if isinstance(v, (dict, list)):
                _find_paths(v, wanted, f"{path}[{i}]", out, depth + 1)
    return out


def main() -> int:
    ids = sys.argv[1:] or DEFAULT_IDS
    st = _acquire("probe_calib", None, None, None, None)
    sess, info = st["session"], st["info"]
    want = {"upc", "gtin", "gtin13", "ean", "isbn", "mpn", "productcode",
            "manufacturerproductid", "model", "partnumber",
            "fulfillmenttypeclassification", "itemclassification", "sellertype",
            "salesvelocity", "wfsenabled", "isretailitem", "itemtype"}
    for iid in ids:
        html = _request(sess, u.product_url(iid), info, None, "probe_calib")
        data = _next_data(html)
        p = (data.get("props", {}).get("pageProps", {}).get("initialData", {})
             .get("data", {}).get("product", {}))
        print("=" * 70)
        print(f"item {iid}  seller={p.get('sellerId')}  "
              f"{'1P' if p.get('sellerId') == WMT_SELLER else '3P'}")
        for k in ("upc", "fulfillmentTypeClassification", "itemClassification",
                  "sellerType", "fulfillmentType", "wfsEnabled", "model",
                  "manufacturerProductId", "productTypeId", "salesUnit", "itemTypeV2"):
            print(f"  product.{k} = {p.get(k)!r}")
        hits = _find_paths(data, want)
        seen = set()
        for path, val in hits:
            key = path.rsplit(".", 1)[-1]
            if key in seen and len(seen) > 40:
                continue
            print(f"  {path} = {val}")
            if len(seen) > 60:
                break
            seen.add(key)
        out = ROOT / "data" / "_calib" / f"probe_{iid}.json"
        out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    _drop("probe_calib")
    return 0


if __name__ == "__main__":
    sys.exit(main())
