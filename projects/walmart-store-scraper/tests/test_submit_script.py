"""便利脚本 build_payload 单测（离线，不发请求）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import test_submit as ts


def test_build_payload_store_default():
    p = ts.build_payload("store", "101529697")
    assert p == {"task_type": "store", "store_url": "101529697"}


def test_build_payload_product_and_related():
    assert ts.build_payload("product", "123456789")["item_id"] == "123456789"
    assert ts.build_payload("related", "123456789")["task_type"] == "related"


def test_build_payload_search_with_sort():
    p = ts.build_payload("search", "earbuds", sort="price_low", max_pages=3)
    assert p["keyword"] == "earbuds" and p["sort"] == "price_low" and p["max_pages"] == 3


def test_build_payload_category_suggest_lookup():
    assert ts.build_payload("category", "bestsellers")["category"] == "bestsellers"
    assert ts.build_payload("suggest", "ear")["prefix_keyword"] == "ear"
    assert ts.build_payload("lookup", "123456789")["items"] == ["123456789"]


def test_build_payload_engine():
    assert ts.build_payload("store", "1", engine="http")["engine"] == "http"


def test_build_payload_unknown_raises():
    with pytest.raises(ValueError):
        ts.build_payload("bogus", "x")


def test_default_targets_cover_all_types():
    for tt in ("store", "product", "search", "category", "suggest", "related", "lookup"):
        assert tt in ts.DEFAULT_TARGETS and ts.DEFAULT_TARGETS[tt]
