"""URL 构造 / ID 解析底座测试（离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import walmart_urls as u


def test_parse_item_id_digits_and_url():
    assert u.parse_item_id("123456789") == "123456789"
    assert u.parse_item_id("https://www.walmart.com/ip/Some-Product/123456789") == "123456789"
    assert u.parse_item_id("https://www.walmart.com/ip/123456789") == "123456789"
    with pytest.raises(ValueError):
        u.parse_item_id("https://www.walmart.com/seller/123")
    with pytest.raises(ValueError):
        u.parse_item_id("")


def test_parse_seller_id():
    assert u.parse_seller_id("101529697") == "101529697"
    assert u.parse_seller_id("https://www.walmart.com/seller/101529697/cp/shopall") == "101529697"
    with pytest.raises(ValueError):
        u.parse_seller_id("abc")


def test_product_url():
    assert u.product_url("123456789") == "https://www.walmart.com/ip/123456789"


def test_search_url():
    assert u.search_url("earbuds") == "https://www.walmart.com/search?q=earbuds"
    url = u.search_url("earbuds", page=2, sort="price_low", price_min=10, price_max=50)
    assert "q=earbuds" in url and "page=2" in url and "sort=price_low" in url
    assert "min_price=10" in url and "max_price=50" in url
    with pytest.raises(ValueError):
        u.search_url("  ")


def test_category_url_presets_and_custom():
    assert u.category_url("bestsellers") == "https://www.walmart.com/shop/best-sellers"
    assert u.category_url("clearance") == "https://www.walmart.com/shop/deals/clearance"
    assert u.category_url("rollback") == "https://www.walmart.com/shop/deals/rollbacks"
    assert u.category_url("https://www.walmart.com/cp/electronics") == "https://www.walmart.com/cp/electronics"
    assert u.category_url("/shop/deals") == "https://www.walmart.com/shop/deals"
    assert u.category_url("electronics").startswith("https://www.walmart.com/cp/")
    with pytest.raises(ValueError):
        u.category_url("")


def test_suggest_url():
    assert u.suggest_url("ear") == "https://www.walmart.com/typeahead/v3/complete?term=ear"
    assert "cat=123" in u.suggest_url("ear", category_id="123")
    with pytest.raises(ValueError):
        u.suggest_url("")


def test_with_page():
    assert u.with_page("https://www.walmart.com/search?q=x", 1) == "https://www.walmart.com/search?q=x"
    assert u.with_page("https://www.walmart.com/search?q=x", 3).endswith("&page=3")
    assert u.with_page("https://www.walmart.com/shop/deals", 2).endswith("?page=2")


def test_task_types_complete():
    assert set(u.TASK_TYPES) == {"store", "product", "search", "category",
                                 "suggest", "related", "lookup"}
