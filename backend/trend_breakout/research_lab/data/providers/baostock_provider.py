"""BaoStock 适配器。未安装时只报告这一个源不可用。"""
from __future__ import annotations

from typing import Any, Dict

from .base import failed


class BaostockProvider:
    name = "BaoStock"

    def status(self) -> Dict[str, Any]:
        try:
            import baostock  # noqa: F401
        except Exception as exc:
            return failed(self.name, "免费历史行情", f"{type(exc).__name__}: {exc}")
        return {
            "name": self.name,
            "ok": True,
            "purpose": "免费历史行情",
            "error": None,
            "fields": [],
            "coverage": None,
            "updated_at": None,
            "modes": {"SCREENING": False, "EXPLORATORY": False, "FORMAL": False},
            "note": "包已安装，但还没有登录并核对字段，不能当成已接通的行情。",
        }
