"""SSR __NEXT_DATA__ 提取策略测试（真实样本 fixture，离线）。"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from browser.product_extractor import (  # noqa: E402
    ProductList,
    extract_products,
    extract_products_from_next_data,
)

FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "next_data_sample.json")
    .read_text(encoding="utf-8"))


class FakePage:
    """只实现 __NEXT_DATA__ 读取；DOM 相关调用返回 None（模拟无 DOM 数据）。"""

    def __init__(self, payload):
        self.payload = payload

    def evaluate(self, script, arg=None):
        if "__NEXT_DATA__" in script:
            return json.dumps(self.payload) if self.payload is not None else None
        return None


def test_next_data_mapping_and_meta():
    items = extract_products_from_next_data(
        FakePage(FIXTURE), "101078127", 1, mode="all")
    assert isinstance(items, ProductList)
    assert len(items) == 3
    assert items.total_count == 145
    assert items.strategy == "next_data"
    first = items[0]
    assert first["title"].startswith("Bienzoe Women")
    assert first["image_url"].startswith("https://i5.walmartimages.com/")
    assert "odnHeight=576" in first["image_url"]
    assert first["product_url"].startswith("https://www.walmart.com/ip/")
    assert first["price"] == "$38.99"
    assert first["page"] == 1
    assert "Rollback" in items[1]["tags"]


def test_next_data_seller_filter():
    payload = copy.deepcopy(FIXTURE)
    stacks = payload["props"]["pageProps"]["initialData"]["contentLayout"]["modules"][0][
        "configs"]["itemStacks"]["itemStacks"]
    for it in stacks[0]["items"]:
        it["catalogSellerId"] = "999999"
    items = extract_products_from_next_data(
        FakePage(payload), "101078127", 1, mode="all")
    assert len(items) == 0
    assert items.raw_count == 3


def test_next_data_tagged_mode():
    items = extract_products_from_next_data(
        FakePage(FIXTURE), "101078127", 1, mode="tagged")
    assert len(items) == 2
    assert all("Rollback" in p["tags"] for p in items)


def test_extract_products_prefers_next_data():
    items = extract_products(FakePage(FIXTURE), "101078127", 1, mode="all")
    assert len(items) == 3
    assert getattr(items, "strategy", "") == "next_data"


def test_exclude_clothing_still_returns_meta():
    items = extract_products_from_next_data(
        FakePage(FIXTURE), "101078127", 1, mode="all", exclude_clothing=True)
    assert len(items) == 0
    assert items.raw_count == 3


def test_dom_fallback_when_no_next_data():
    items = extract_products(FakePage(None), "101078127", 1, mode="all")
    assert len(items) == 0
