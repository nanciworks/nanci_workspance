"""search sponsored 标记 + related 浏览器链接归一（离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from browser.product_extractor import extract_products_from_data  # noqa: E402
from browser.related_collect import _norm_links  # noqa: E402


def _item(iid: str, sponsored: bool):
    return {
        "usItemId": iid,
        "name": f"Item {iid}",
        "imageInfo": {"thumbnailUrl": f"https://i5.walmartimages.com/{iid}.jpeg"},
        "canonicalUrl": f"/ip/Item-{iid}/{iid}",
        "priceInfo": {"currentPrice": 9.99, "linePriceDisplay": "$9.99"},
        "isSponsoredFlag": sponsored,
        "sponsoredProduct": {"spQs": "token"} if sponsored else None,
    }


def test_search_sponsored_flag():
    data = {"props": {"pageProps": {"initialData": {"searchResult": {
        "itemStacks": [{"items": [_item("111", True), _item("222", False)],
                        "count": 2}]
    }}}}}
    pl = extract_products_from_data(data, "", 1)
    by_id = {p["product_url"].rsplit("/", 1)[-1]: p for p in pl}
    assert by_id["111"]["sponsored"] is True
    assert by_id["222"]["sponsored"] is False


def test_related_links_normalized_and_filtered():
    links = [
        {"href": "/ip/Item-111111111/111111111?athAsset=x", "title": "A",
         "image": "a.jpg"},
        {"href": "/ip/Item-222222222/222222222", "title": "B", "image": "b.jpg"},
        {"href": "/ip/Item-222222222/222222222", "title": "B dup", "image": None},
        {"href": "/ip/bad", "title": "no id", "image": None},
    ]
    out = _norm_links(links, exclude_id="111111111")
    assert [x["item_id"] for x in out] == ["222222222"]
    assert out[0]["product_url"] == "https://www.walmart.com/ip/Item-222222222/222222222"
