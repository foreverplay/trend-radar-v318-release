"""正式回测前的行情检查。缺列是未通过，不是自动补齐。"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

REQUIRED_COLUMNS = (
    "symbol",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "adj_factor",
    "list_date",
    "delist_date",
    "industry_effective_date",
    "disclosure_date",
    "asof_date",
)


def _rows(frame: Any) -> List[Dict[str, Any]]:
    if hasattr(frame, "to_dict"):
        return list(frame.to_dict("records"))
    return [dict(row) for row in frame]


def _missing_number(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and value != value:
        return True
    return False


class DataValidator:
    def validate(
        self,
        frame: Any,
        calendar: Optional[Sequence[str]] = None,
        expected_end: Optional[str] = None,
    ) -> Dict[str, Any]:
        rows = _rows(frame)
        issues: List[str] = []
        missing: List[str] = []
        if not rows:
            missing.append("没有行情行")
            return {"ok": False, "issues": issues, "missing": missing}
        columns = set().union(*(row.keys() for row in rows))
        absent = [name for name in REQUIRED_COLUMNS if name not in columns]
        if absent:
            missing.append("缺少列: " + ",".join(absent))
        seen = set()
        dates_by_symbol: Dict[str, set[str]] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "")
            trade_date = str(row.get("trade_date") or "")
            key = (symbol, trade_date)
            if key in seen:
                issues.append(f"重复交易日 {symbol} {trade_date}")
            seen.add(key)
            dates_by_symbol.setdefault(symbol, set()).add(trade_date)
            if not absent:
                self._check_row(row, issues)
        if calendar is None:
            missing.append("没有用来对照的交易日历")
        else:
            for symbol, have in dates_by_symbol.items():
                gap = [day for day in calendar if day not in have]
                if gap:
                    issues.append(f"{symbol} 缺少交易日 {gap[:3]}")
        if expected_end is None:
            missing.append("没有要求核对的结束日期")
        else:
            last = max(str(row.get("trade_date") or "") for row in rows)
            if last < expected_end:
                issues.append(f"行情最后日期 {last} 早于要求的 {expected_end}")
        return {"ok": not issues and not missing, "issues": issues, "missing": missing}

    def _check_row(self, row: Dict[str, Any], issues: List[str]) -> None:
        label = f"{row.get('symbol')} {row.get('trade_date')}"
        numbers = ("open", "high", "low", "close", "volume", "amount", "adj_factor")
        if any(_missing_number(row.get(name)) for name in numbers):
            issues.append(f"{label} 价格、成交或复权因子为空")
            return
        open_px = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])
        volume = float(row["volume"])
        amount = float(row["amount"])
        if high < low or high < open_px or high < close or low > open_px or low > close:
            issues.append(f"{label} OHLC 不合理")
        if volume < 0 or (volume > 0 and amount <= 0):
            issues.append(f"{label} 成交量或成交额异常")
        trade_date = str(row["trade_date"])
        if str(row["list_date"]) > trade_date:
            issues.append(f"{label} 早于上市日")
        delist = row.get("delist_date")
        if not _missing_number(delist) and str(delist) <= trade_date:
            issues.append(f"{label} 已退市")
        if str(row["industry_effective_date"]) > trade_date:
            issues.append(f"{label} 行业生效日晚于交易日")
        if str(row["disclosure_date"]) > str(row["asof_date"]):
            issues.append(f"{label} 财务披露日晚于使用日")
