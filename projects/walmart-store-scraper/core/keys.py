"""幂等 / 缓存键（优化计划书 §3.3）。

natural_key = sha256(site + seller_id + params_digest)
params_digest 只覆盖影响结果集的参数：mode / exclude_clothing / max_pages /
download / page_wait。callback_url、priority、force、cache 不参与。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

# 影响采集结果的参数（改动即缓存失效）
_RESULT_PARAMS = ("mode", "exclude_clothing", "max_pages", "download", "page_wait",
                  "tags", "exclude_keywords", "price_min", "price_max",
                  "categories", "resume_page")


def canonical_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    p = params or {}
    out: Dict[str, Any] = {}
    for key in _RESULT_PARAMS:
        v = p.get(key)
        if isinstance(v, bool):
            out[key] = v
        elif v is None or v == "" or v == []:
            out[key] = None
        elif isinstance(v, list):
            out[key] = sorted(str(x) for x in v)
        elif key in ("max_pages", "page_wait", "resume_page"):
            try:
                out[key] = int(v)
            except (TypeError, ValueError):
                out[key] = str(v)
        elif key in ("price_min", "price_max"):
            try:
                out[key] = float(v)
            except (TypeError, ValueError):
                out[key] = str(v)
        else:
            out[key] = str(v)
    return out


def params_digest(params: Optional[Dict[str, Any]]) -> str:
    payload = json.dumps(canonical_params(params), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def natural_key(site: str, seller_id: str, digest: str) -> str:
    raw = f"{site or 'walmart'}:{seller_id}:{digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
