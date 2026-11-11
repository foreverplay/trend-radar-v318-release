"""数据源适配器的共同返回结构。连接失败只影响该源。"""
from __future__ import annotations

from typing import Any, Dict


class DataProvider:
    name = "base"

    def status(self) -> Dict[str, Any]:
        raise NotImplementedError


def failed(name: str, purpose: str, error: str) -> Dict[str, Any]:
    return {
        "name": name,
        "ok": False,
        "purpose": purpose,
        "error": error,
        "fields": [],
        "coverage": None,
        "updated_at": None,
        "modes": {"SCREENING": False, "EXPLORATORY": False, "FORMAL": False},
    }
