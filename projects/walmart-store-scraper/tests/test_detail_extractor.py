"""商品详情 / 关联 / 联想解析测试（合成 __NEXT_DATA__ fixture，离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from browser import detail_extractor as de


def _product(**kw):
    p = {
        "usItemId": "123456789",
        "name": "Anker Soundcore Q20i Headphones",
        "brandName": "Anker",
        "canonicalUrl": "/ip/Anker-Soundcore-Q20i/123456789",
        "upc": "012345678905",
        "gtin": "00012345678905",
        "ean": "012345678905",
        "isbn": "9780123456789",
        "mpn": "A3004",
        "imageInfo": {"allImages": [
            {"url": "https://i5.walmartimages.com/asr/a.jpeg"},
            {"url": "https://i5.walmartimages.com/asr/b.jpeg"},
        ]},
        "priceInfo": {"currentPrice": 8.46, "wasPrice": 12.99,
                      "linePriceDisplay": "$8.46", "currency": "USD"},
        "averageRating": 4.5,
        "numberOfReviews": 120,
        "badges": {"tags": ["Best Seller", "1000+ bought since yesterday",
                            "500+ in people's carts", "Rollback"]},
        "variantOptions": [
            {"usItemId": "111", "name": "Black",
             "priceInfo": {"currentPrice": 9.99}, "availabilityStatus": "IN_STOCK"},
        ],
        "specifications": [
            {"name": "General", "attributes": [{"name": "Color", "value": "Black"}]},
        ],
        "shortDescription": "Noise cancelling headphones",
        "departmentName": "Electronics",
    }
    p.update(kw)
    return p


def _wrap(product, extra=None):
    data = {"product": product}
    if extra:
        data.update(extra)
    return {"props": {"pageProps": {"initialData": {"data": data}}}}


def test_identifiers():
    d = de.extract_product_detail(_wrap(_product()))
    ids = d["identifiers"]
    assert ids["upc"] == "012345678905"
    assert ids["gtin"] == "00012345678905"
    assert ids["ean"] == "012345678905"
    assert ids["isbn"] == "9780123456789"
    assert ids["mpn"] == "A3004"


def test_sales_velocity_and_badges():
    d = de.extract_product_detail(_wrap(_product()))
    sv = d["sales_velocity"]
    assert sv["bought_recent"] == 1000
    assert sv["in_carts"] == 500
    assert sv["window"] == "since yesterday"
    assert "Best Seller" in d["badges"] and "Rollback" in d["badges"]


def test_fulfillment_1p_wfs_3p():
    p1 = _product(sellerId="0", sellerName="")
    assert de.extract_product_detail(_wrap(p1))["fulfillment_type"] == "1P"
    pw = _product(sellerId="999", sellerName="SomeSeller", fulfillmentType="WFS")
    assert de.extract_product_detail(_wrap(pw))["fulfillment_type"] == "WFS"
    p3 = _product(sellerId="999", sellerName="SomeSeller", fulfillmentType="SELLER")
    d3 = de.extract_product_detail(_wrap(p3))
    assert d3["fulfillment_type"] == "3P"
    assert d3["seller_name"] == "SomeSeller"


def test_pro_seller_badge():
    p = _product(sellerId="999", sellerName="S",
                 badges={"tags": ["Pro Seller Badge"]})
    d = de.extract_product_detail(_wrap(p))
    assert d["fulfillment"]["pro_seller"] is True
    assert any("pro seller" in b.lower() for b in d["fulfillment"]["seller_badges"])


def test_images_price_rating_variants_specs():
    d = de.extract_product_detail(_wrap(_product()))
    assert len(d["images"]) == 2
    assert d["images"][0].startswith("https://i5.walmartimages.com/")
    assert d["price"] == 8.46 and d["was_price"] == 12.99
    assert d["rating"] == 4.5 and d["review_count"] == 120
    assert d["variants"][0]["item_id"] == "111"
    assert d["specs"]["Color"] == "Black"
    assert d["product_url"] == "https://www.walmart.com/ip/Anker-Soundcore-Q20i/123456789"
    assert d["title"].startswith("Anker")


def test_missing_product_returns_none():
    assert de.extract_product_detail({"props": {"pageProps": {}}}) is None
    assert de.extract_product_detail({}) is None


def test_related_modules():
    item = {"usItemId": "222", "name": "Widget", "canonicalUrl": "/ip/Widget/222",
            "imageInfo": {"thumbnailUrl": "https://i5.walmartimages.com/x.jpeg"},
            "priceInfo": {"currentPrice": 5.0}}
    extra = {
        "frequentlyBoughtTogether": {"items": [item]},
        "similarItems": {"items": [dict(item, usItemId="333")]},
        "sponsoredCarousel": {"items": [dict(item, usItemId="444", sponsored=True)]},
        "customersAlsoViewed": {"items": [dict(item, usItemId="555")]},
        "peopleAlsoSearched": {"terms": [{"query": "blue widget"}, {"query": "red widget"}]},
    }
    r = de.extract_related(_wrap(_product(), extra))
    assert r["frequently_bought_together"][0]["item_id"] == "222"
    assert r["similar_items"][0]["item_id"] == "333"
    assert r["sponsored"][0]["item_id"] == "444"
    assert r["customers_also_viewed"][0]["item_id"] == "555"
    assert r["people_also_searched"] == ["blue widget", "red widget"]


def test_suggestions_formats():
    assert de.extract_suggestions({"queries": [{"query": "earbuds"}, {"query": "headphones"}]}) \
        == ["earbuds", "headphones"]
    assert de.extract_suggestions(["a", "b", "a"]) == ["a", "b"]
    assert de.extract_suggestions("single") == ["single"]
    assert de.extract_suggestions({"suggestions": [{"term": "x"}]}) == ["x"]


# ---- 2026-11-13 真实校准回归 ----

def test_sales_velocity_k_m_suffix():
    """真实徽章是 10K+/1K+ 形态，纯数字路径也要兼容 1.2M。"""
    p = _product(badges={"tags": ["10K+ bought since yesterday"]})
    d = de.extract_product_detail(_wrap(p))
    assert d["sales_velocity"]["bought_recent"] == 10000
    assert d["sales_velocity"]["window"] == "since yesterday"
    p2 = _product(badges={"tags": ["In 1.2K people's carts"]})
    assert de.extract_product_detail(_wrap(p2))["sales_velocity"]["in_carts"] == 1200


def test_classification_real_signals():
    """真实 1P 页不带 sellerName：靠 sellerType/sellerId/wfsEnabled 判定。"""
    d1 = de.extract_product_detail(_wrap(_product(
        sellerId="F55CDC31AB754BB68FE0B39041159D63", sellerType="INTERNAL",
        fulfillmentType="FC")))
    assert d1["fulfillment_classification"] == "1P"
    assert d1["fulfillment"]["seller_type"] == "INTERNAL"
    dw = de.extract_product_detail(_wrap(_product(
        sellerId="D5E0BED9760147699CE8AE4FD096D470", sellerType="EXTERNAL",
        fulfillmentType="FC", wfsEnabled=True)))
    assert dw["fulfillment_classification"] == "WFS"
    d3 = de.extract_product_detail(_wrap(_product(
        sellerId="0924F161DC8745219E163710F7DFC9A6", sellerType="EXTERNAL",
        fulfillmentType="MARKETPLACE")))
    assert d3["fulfillment_classification"] == "3P"


def test_gtin_derived_and_mpn_from_product_id():
    """1P 真页只有 upc（12位）：gtin 推导；mpn 落在 manufacturerProductId/model。"""
    p = _product()
    for k in ("gtin", "mpn", "ean", "isbn"):
        p.pop(k, None)
    p["manufacturerProductId"] = "800DC-4"
    d = de.extract_product_detail(_wrap(p))
    assert d["identifiers"]["gtin"] == "012345678905"  # = 12 位 upc
    assert d["identifiers"]["mpn"] == "800DC-4"


def test_specs_flat_list_and_variants_criteria():
    """真实页规格是扁平 [{name,value}]；变体在 variantCriteria + variantsMap。"""
    p = _product()
    p["specifications"] = [{"name": "Scent", "value": "Ocean"},
                           {"name": "Size", "value": "24 oz"}]
    p.pop("variantOptions", None)
    p["variantCriteria"] = [{
        "name": "Pack Size",
        "variantList": [{"name": "Single", "products": ["111"],
                         "availabilityStatus": "AVAILABLE"}],
    }]
    p["variantsMap"] = {"111": {"usItemId": "111",
                                "priceInfo": {"currentPrice": {"price": 9.99}}}}
    d = de.extract_product_detail(_wrap(p))
    assert d["specs"]["Scent"] == "Ocean" and d["specs"]["Size"] == "24 oz"
    assert d["variants"][0]["item_id"] == "111"
    assert d["variants"][0]["price"] == 9.99
    assert d["variants"][0]["availability"] == "AVAILABLE"
