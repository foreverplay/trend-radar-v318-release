"""米筐 RQData。没有安装或没有账号时不能假定接口已授权。"""
from __future__ import annotations

import os
from typing import Any, Dict

from .base import failed


class RqdataProvider:
    name = "RQData"

    def status(self) -> Dict[str, Any]:
        try:
            import rqdatac  # noqa: F401
        except Exception as exc:
            report = failed(self.name, "正式历史研究", f"{type(exc).__name__}: {exc}")
            report["note"] = "安装 rqdatac 并配置 RQDATA_KEY 后才能检测授权。未检测前不使用它的数据。"
            return report
        if not os.environ.get("RQDATA_KEY"):
            return failed(self.name, "正式历史研究", "已安装但没有 RQDATA_KEY，不能假定账号有行情、ST、行业或财务权限")
        return {
            "name": self.name,
            "ok": False,
            "purpose": "正式历史研究",
            "error": "账号权限还没有逐个接口测试",
            "fields": [],
            "coverage": None,
            "updated_at": None,
            "modes": {"SCREENING": False, "EXPLORATORY": False, "FORMAL": False},
            "note": "有密钥也不等于有 PIT 财务、历史 ST 和历史行业权限。",
        }
