"""从账户权益计算收益。年化不用单笔收益相加代替。"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from .thresholds import ANNUAL_SESSIONS, MIN_ANNUALIZE_SESSIONS


def _std(values: List[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    var = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(var)


def _closed_trades(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    open_lots: Dict[str, List[Dict[str, Any]]] = {}
    closed = []
    unmatched = False
    ordered = sorted(trades, key=lambda item: (str(item.get("date")), 0 if item.get("side") == "BUY" else 1, str(item.get("code"))))
    for trade in ordered:
        code = str(trade.get("code"))
        if trade.get("side") == "BUY":
            open_lots.setdefault(code, []).append(trade)
            continue
        if trade.get("side") != "SELL":
            unmatched = True
            continue
        lots = open_lots.get(code) or []
        if not lots or lots[0].get("quantity") != trade.get("quantity"):
            unmatched = True
            continue
        buy = lots.pop(0)
        net = float(trade["amount"]) - float(buy["amount"]) - float(buy.get("commission") or 0) - float(trade.get("commission") or 0) - float(trade.get("stamp_tax") or 0)
        closed.append({
            "code": code,
            "buy_date": buy.get("date"),
            "sell_date": trade.get("date"),
            "net": net,
            "holding_days": _days(str(buy.get("date")), str(trade.get("date"))),
        })
    return {"closed": closed, "unmatched": unmatched}


def _days(start: str, end: str) -> Optional[int]:
    try:
        sy, sm, sd = (int(part) for part in start.split("-"))
        ey, em, ed = (int(part) for part in end.split("-"))
    except (TypeError, ValueError):
        return None
    from datetime import date
    return (date(ey, em, ed) - date(sy, sm, sd)).days


def _share(values: List[float]) -> Optional[float]:
    positive = [value for value in values if value > 0]
    if not positive:
        return None
    return max(positive) / sum(positive)


def compute_metrics(equity: List[Dict[str, Any]], trades: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    if len(equity) < 2:
        return {"status": "insufficient", "reason": "权益曲线不足两个点", "cagr": None, "max_drawdown": None, "trade_count": None}
    initial = float(equity[0]["total_equity"])
    final = float(equity[-1]["total_equity"])
    if initial <= 0 or any(float(row["total_equity"]) <= 0 for row in equity):
        return {"status": "invalid", "reason": "权益必须为正，不能静默修成可年化序列", "cagr": None, "max_drawdown": None}
    returns = [float(equity[index]["total_equity"]) / float(equity[index - 1]["total_equity"]) - 1 for index in range(1, len(equity))]
    peak = float(equity[0]["total_equity"])
    max_dd = 0.0
    for row in equity:
        equity_value = float(row["total_equity"])
        peak = max(peak, equity_value)
        max_dd = min(max_dd, equity_value / peak - 1)
    sessions = len(returns)
    cagr = None
    if sessions >= MIN_ANNUALIZE_SESSIONS and final > 0:
        cagr = (final / initial) ** (ANNUAL_SESSIONS / sessions) - 1
    deviation = _std(returns)
    downside = _std([min(value, 0.0) for value in returns])
    sharpe = None if deviation in (None, 0) or sessions < MIN_ANNUALIZE_SESSIONS else (sum(returns) / len(returns)) / deviation * math.sqrt(ANNUAL_SESSIONS)
    sortino = None if downside in (None, 0) or sessions < MIN_ANNUALIZE_SESSIONS else (sum(returns) / len(returns)) / downside * math.sqrt(ANNUAL_SESSIONS)
    calmar = None if cagr is None or max_dd >= 0 else cagr / abs(max_dd)
    exposures = []
    for row in equity:
        total = float(row["total_equity"])
        if "market_value" in row and total > 0:
            exposures.append(float(row["market_value"]) / total)
    result: Dict[str, Any] = {
        "status": "ok",
        "initial_equity": initial,
        "final_equity": final,
        "sessions": sessions,
        "cagr": cagr,
        "cagr_basis": f"权益期末/期初，按 {ANNUAL_SESSIONS} 个交易日年化；短于 {MIN_ANNUALIZE_SESSIONS} 日不发布",
        "max_drawdown": max_dd,
        "calmar": calmar,
        "sharpe": sharpe,
        "sortino": sortino,
        "risk_free": 0,
        "risk_free_note": "夏普和索提诺超额收益用 0，没有套用一条历史无风险利率",
        "exposure": None if not exposures else sum(exposures) / len(exposures),
        "annualization_withheld": cagr is None,
    }
    if trades is None:
        result["trade_count"] = None
        return result
    paired = _closed_trades(trades)
    if paired["unmatched"]:
        result.update({"trade_count": None, "pairing": "unmatched", "win_rate": None, "profit_factor": None})
        return result
    closed = paired["closed"]
    wins = [item["net"] for item in closed if item["net"] > 0]
    losses = [item["net"] for item in closed if item["net"] < 0]
    gross_loss = abs(sum(losses))
    by_year: Dict[str, float] = {}
    for item in closed:
        year = str(item["sell_date"])[:4]
        by_year[year] = by_year.get(year, 0.0) + item["net"]
    notionals = [abs(float(item.get("amount") or 0)) for item in trades]
    average_equity = sum(float(row["total_equity"]) for row in equity) / len(equity)
    holdings = [item["holding_days"] for item in closed if item["holding_days"] is not None]
    result.update({
        "pairing": "fifo_equal_quantity",
        "trade_count": len(closed),
        "win_rate": None if not closed else len(wins) / len(closed),
        "profit_factor": None if gross_loss == 0 else sum(wins) / gross_loss,
        "avg_win": None if not wins else sum(wins) / len(wins),
        "avg_loss": None if not losses else sum(losses) / len(losses),
        "expectancy": None if not closed else sum(item["net"] for item in closed) / len(closed),
        "average_holding_days": None if not holdings else sum(holdings) / len(holdings),
        "holding_day_basis": "calendar",
        "turnover": None if average_equity <= 0 else (sum(notionals) / 2) / average_equity,
        "turnover_basis": "期间双边名义金额的一半，除以平均权益，不另做年化",
        "top_trade_profit_share": _share([item["net"] for item in closed]),
        "top_year_profit_share": _share(list(by_year.values())),
    })
    return result
