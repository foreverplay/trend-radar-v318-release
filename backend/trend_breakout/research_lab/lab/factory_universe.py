"""V2 股票池口径：不含 ST、不含北交所。"""
from __future__ import annotations

import re
from typing import Optional

_BJ_PREFIX = ("43", "83", "87", "92")


def is_st_name(name: Optional[str]) -> bool:
    text = str(name or "").strip().upper()
    if not text:
        return False
    if re.search(r"\*?ST", text):
        return True
    if text.startswith("S") and "ST" in text[:4]:
        return True
    return False


def is_bj_code(code: Optional[str], exchange: Optional[str] = None) -> bool:
    if str(exchange or "").upper() == "BJ":
        return True
    text = str(code or "").strip()
    if len(text) != 6 or not text.isdigit():
        return False
    return text.startswith(_BJ_PREFIX)


def eligible_stock(code: Optional[str], name: Optional[str] = None, exchange: Optional[str] = None) -> bool:
    if is_bj_code(code, exchange):
        return False
    if is_st_name(name):
        return False
    return True
