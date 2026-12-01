"""多国 persona：locale / languages / 时区按池归属对齐（离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils import ip_identity as ident  # noqa: E402


def test_country_profiles():
    us = ident._build_identity("10.99.1.1", country="US")
    assert us["locale"] == "en-US"
    assert us["fingerprint"]["languages"] == ["en-US", "en"]

    de = ident._build_identity("10.99.1.2", country="DE")
    assert de["locale"] == "de-DE"
    assert de["fingerprint"]["languages"] == ["de-DE", "en"]
    assert de["timezone"] == "Europe/Berlin"

    gb = ident._build_identity("10.99.1.3", country="GB")
    assert gb["locale"] == "en-GB"
    assert gb["timezone"] == "Europe/London"


def test_unknown_country_falls_back_us():
    d = ident._build_identity("10.99.1.4", country="FR")
    assert d["locale"] == "en-US"
