# -*- coding: utf-8 -*-
"""xtable_bridge 纯函数/解析测试（不连数据库、不连采集服务）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xtable_bridge import normalize_seller_id  # noqa: E402


def test_normalize_pure_id():
    assert normalize_seller_id("101078127") == "101078127"
    assert normalize_seller_id(" 101078127 ") == "101078127"


def test_normalize_store_url():
    assert normalize_seller_id(
        "https://www.walmart.com/seller/101078127/cp/shopall"
    ) == "101078127"
    assert normalize_seller_id("https://www.walmart.com/seller/102839663") == "102839663"


def test_normalize_empty():
    assert normalize_seller_id("") == ""
    assert normalize_seller_id(None) == ""
