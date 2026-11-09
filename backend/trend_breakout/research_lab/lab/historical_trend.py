"""按交易日重算趋势评级。指标只使用当日及更早的行情。"""
from __future__ import annotations

from typing import Any, Dict, Optional

import pandas as pd

from .features import add_indicators, entry_state, mark_patterns

GRADE_RANK = {"D": 0, "C": 1, "B": 2, "A": 3, "A+": 4}

TREND_V1: Dict[str, Any] = {
    "config_version": "trend_v1",
    "thresholds": {"A+": 85.0, "A": 70.0, "B": 55.0, "C": 40.0},
    "weights": {"trend": 50.0, "relative_strength": 30.0, "adx": 20.0},
    "industry_weight": 0.0,
    "industry_policy": "没有不晚于当日的历史行业记录时，行业不进入评分，也不用当前行业回填",
    "min_listed_sessions": 120,
    "rs_rank_scope": "same_trade_date_only",
}


class UniverseError(ValueError):
    pass


def grade_at_least(grade: Optional[str], minimum: str) -> bool:
    if grade not in GRADE_RANK or minimum not in GRADE_RANK:
        return False
    return GRADE_RANK[grade] >= GRADE_RANK[minimum]


def assign_grade(score: Optional[float], config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    if score is None or pd.isna(score):
        return None
    thresholds = (config or TREND_V1)["thresholds"]
    value = float(score)
    for grade in ("A+", "A", "B", "C"):
        if value >= float(thresholds[grade]):
            return grade
    return "D"


def require_historical_universe(name: str) -> None:
    blocked = {
        "latest_snapshot",
        "today_a_for_all_dates",
        "current_screen_for_history",
    }
    if name in blocked:
        raise UniverseError("禁止用最新交易日的 A 级名单作为全部历史交易日的股票池")


def evaluate_trend(
    symbol: str,
    trade_date: str,
    historical_bars: pd.DataFrame,
    benchmark_data: Optional[pd.DataFrame] = None,
    industry_data: Optional[pd.DataFrame] = None,
    scoring_config: Optional[Dict[str, Any]] = None,
    rs60_rank: Optional[float] = None,
    list_date: Optional[str] = None,
    delist_date: Optional[str] = None,
    st_status: Optional[str] = None,
) -> Dict[str, Any]:
    config = scoring_config or TREND_V1
    bars = _dated(historical_bars)
    bars = bars[(bars["symbol"].astype(str) == str(symbol)) & (bars["trade_date"] <= trade_date)].copy()
    benchmark = None if benchmark_data is None else _dated(benchmark_data)
    if benchmark is not None:
        benchmark = benchmark[benchmark["trade_date"] <= trade_date].drop_duplicates("trade_date")
    industry = _industry_asof(industry_data, symbol, trade_date)
    sessions = int(len(bars))
    features: Dict[str, Any] = {}
    score = None
    grade = None
    state = "NO_SIGNAL"
    has_bar = not bars.empty and str(bars["trade_date"].iloc[-1]) == trade_date
    if has_bar:
        bench_close = None if benchmark is None or benchmark.empty else benchmark.set_index("trade_date")["close"]
        featured = mark_patterns(add_indicators(bars, bench_close))
        row = featured.iloc[-1]
        if str(row["trade_date"]) == trade_date:
            score, parts = _score_v1(row, rs60_rank, config)
            features = parts
            features.update({
                "close": _num(row.get("close")),
                "ma20": _num(row.get("ma20")),
                "ma60": _num(row.get("ma60")),
                "ma120": _num(row.get("ma120")),
                "rs20": _num(row.get("rs20")),
                "rs60": _num(row.get("rs60")),
                "adx14": _num(row.get("adx14")),
                "atr_percent": _num(row.get("atr_percent")),
                "volume_ratio": _num(row.get("vol_ratio_20")),
                "amount_ma20": _num(row.get("amount_ma20")),
                "entry_state": entry_state(row),
            })
            state = features["entry_state"]
            grade = assign_grade(score, config)
    if not has_bar:
        reason = "当日没有行情"
    elif list_date and trade_date < list_date:
        reason = "尚未上市"
    elif delist_date and trade_date > delist_date:
        reason = "已退市"
    elif st_status in {"ST", "*ST"}:
        reason = "当日为风险警示"
    elif sessions < int(config["min_listed_sessions"]):
        reason = "截至当日的交易日不足"
    elif grade is None:
        reason = "指标不足"
    else:
        reason = None
    return {
        "symbol": str(symbol),
        "trade_date": trade_date,
        "trend_score": score,
        "trend_grade": grade,
        "features": features,
        "industry": industry,
        "entry_state": state,
        "listed_sessions": sessions,
        "config_version": config["config_version"],
        "exclusion_reason": reason,
        "st_status": st_status,
    }


def _score_v1(row: pd.Series, rs60_rank: Optional[float], config: Dict[str, Any]):
    trend = _trend_component(row, float(config["weights"]["trend"]))
    relative = _rs_component(row, rs60_rank, float(config["weights"]["relative_strength"]))
    adx = _adx_component(row, float(config["weights"]["adx"]))
    parts = {"trend": trend, "relative_strength": relative, "adx": adx, "rs60_rank": rs60_rank}
    if any(value is None for value in (trend, relative, adx)):
        return None, parts
    return round(float(trend + relative + adx), 4), parts


def _trend_component(row: pd.Series, weight: float) -> Optional[float]:
    close = _num(row.get("close"))
    ma20, ma60, ma120 = _num(row.get("ma20")), _num(row.get("ma60")), _num(row.get("ma120"))
    prev = _num(row.get("ma60_prev10"))
    if None in (close, ma20, ma60, ma120, prev):
        return None
    flags = [close > ma20, close > ma60, close > ma120, ma20 > ma60, ma60 > ma120, ma60 > prev]
    return round(weight * sum(1 for item in flags if item) / len(flags), 4)


def _rs_component(row: pd.Series, rs60_rank: Optional[float], weight: float) -> Optional[float]:
    rs20, rs60 = _num(row.get("rs20")), _num(row.get("rs60"))
    if rs20 is None or rs60 is None or rs60_rank is None or pd.isna(rs60_rank):
        return None
    points = 0.0
    if rs20 > 0:
        points += weight / 3
    if rs60 > 0:
        points += weight / 3
    if float(rs60_rank) <= 0.30:
        points += weight / 3
    return round(points, 4)


def _adx_component(row: pd.Series, weight: float) -> Optional[float]:
    adx = _num(row.get("adx14"))
    if adx is None:
        return None
    if adx >= 25:
        return weight
    if adx >= 20:
        return round(weight * 0.6, 4)
    if adx >= 15:
        return round(weight * 0.3, 4)
    return 0.0


def _industry_asof(frame: Optional[pd.DataFrame], symbol: str, trade_date: str) -> Optional[str]:
    if frame is None or frame.empty:
        return None
    if "effective_date" not in frame.columns:
        return None
    part = frame[frame["symbol"].astype(str) == str(symbol)].copy()
    part = part[part["effective_date"].astype(str) <= trade_date]
    if part.empty:
        return None
    last = part.sort_values("effective_date").iloc[-1]
    value = last.get("industry")
    if value is None or pd.isna(value):
        return None
    return str(value)


def _dated(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["trade_date"] = out["trade_date"].astype(str).str.slice(0, 10)
    return out.sort_values("trade_date")


def _num(value: Any) -> Optional[float]:
    if value is None or pd.isna(value):
        return None
    return float(value)
