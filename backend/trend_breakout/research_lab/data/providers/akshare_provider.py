"""AKShare 只作为辅助源。导入成功不等于已经拿到可成交的全市场历史。"""
from __future__ import annotations

from typing import Any, Dict

from .base import failed


class AkshareProvider:
    name = "AKShare"

    def status(self) -> Dict[str, Any]:
        try:
            import akshare  # noqa: F401
        except Exception as exc:
            return failed(self.name, "辅助行情", f"{type(exc).__name__}: {exc}")
        return {
            "name": self.name,
            "ok": True,
            "purpose": "辅助行情和当前选股",
            "error": None,
            "fields": ["不复权日线", "前复权日线", "指数", "ETF"],
            "coverage": None,
            "updated_at": None,
            "modes": {"SCREENING": False, "EXPLORATORY": False, "FORMAL": False},
            "note": "库可以导入。只有带 adjust='' 且成交额能对上价格的结果才能标成 RAW。不能把接口结果当成正式历史库。",
        }
