"""各数据源分开报告。一个源失败时，其他源的状态照常返回。"""
from __future__ import annotations

from typing import Any, Dict, List

from .akshare_provider import AkshareProvider
from .baostock_provider import BaostockProvider
from .local_provider import LocalProvider
from .rqdata_provider import RqdataProvider

PROVIDERS = (LocalProvider, BaostockProvider, AkshareProvider, RqdataProvider)


def provider_report() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for cls in PROVIDERS:
        try:
            rows.append(cls().status())
        except Exception as exc:
            rows.append({
                "name": getattr(cls, "name", cls.__name__),
                "ok": False,
                "purpose": "",
                "error": f"{type(exc).__name__}: {exc}",
                "fields": [],
                "coverage": None,
                "updated_at": None,
                "modes": {"SCREENING": False, "EXPLORATORY": False, "FORMAL": False},
            })
    return {
        "providers": rows,
        "note": "某个数据源连接失败时，其余数据源继续报告。正式模式不会因为探索行情可用就自动放开。",
    }
