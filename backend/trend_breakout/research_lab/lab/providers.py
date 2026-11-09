"""数据入口。正式查询在覆盖检查通过前一律拒绝。"""
from __future__ import annotations

from typing import Any, Dict

from .coverage import coverage_report


class DataBlocked(RuntimeError):
    pass


class _BlockedProvider:
    def __init__(self, report: Dict[str, Any], name: str):
        self.report = report
        self.name = name

    def _refuse(self) -> None:
        reason = self.report["reasons"][0] if self.report.get("reasons") else "数据覆盖不足"
        raise DataBlocked(f"{self.name}: {reason}")

    def query(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


class MarketDataProvider(_BlockedProvider):
    def get_daily_bars(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


class SecurityMasterProvider(_BlockedProvider):
    def status_on(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


class SectorDataProvider(_BlockedProvider):
    def industry_on(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


class FinancialDataProvider(_BlockedProvider):
    def disclosed_on(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


class TradingCalendarProvider(_BlockedProvider):
    def sessions(self, *_args: Any, **_kwargs: Any) -> Any:
        self._refuse()


def build_providers(report: Dict[str, Any] | None = None) -> Dict[str, _BlockedProvider]:
    current = report or coverage_report()
    return {
        "market": MarketDataProvider(current, "MarketDataProvider"),
        "security_master": SecurityMasterProvider(current, "SecurityMasterProvider"),
        "sector": SectorDataProvider(current, "SectorDataProvider"),
        "financial": FinancialDataProvider(current, "FinancialDataProvider"),
        "calendar": TradingCalendarProvider(current, "TradingCalendarProvider"),
    }
