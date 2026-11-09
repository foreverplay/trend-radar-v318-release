"""市场环境只使用当日及以前的指数收益。"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .thresholds import REGIME, REGIME_KEYS


def _std(values: Sequence[float]) -> float:
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def classify_regimes(returns: Sequence[Tuple[str, float]]) -> Dict[str, Any]:
    lookback = int(REGIME["lookback_sessions"])
    vol_lookback = int(REGIME["vol_lookback_sessions"])
    labels = []
    for index, (day, _) in enumerate(returns):
        if index < lookback - 1:
            labels.append({"date": day, "trend": None, "volatility": None, "reason": "warmup"})
            continue
        window = [value for _, value in returns[index - lookback + 1:index + 1]]
        vol_window = [value for _, value in returns[index - vol_lookback + 1:index + 1]]
        trail = sum(window)
        if trail >= float(REGIME["bull_return"]):
            trend = "bull"
        elif trail <= float(REGIME["bear_return"]):
            trend = "bear"
        else:
            trend = "range"
        volatility = "high_vol" if _std(vol_window) > _std(window) else "low_vol"
        labels.append({"date": day, "trend": trend, "volatility": volatility, "reason": "asof"})
    return {"status": "ok" if len(returns) >= lookback else "insufficient", "labels": labels}


def performance_by_regime(
    dates: Sequence[str],
    strategy_returns: Sequence[float],
    labels: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    if len(dates) != len(strategy_returns) or len(dates) != len(labels):
        return {"status": "invalid", "reason": "日期、收益和环境标签长度不一致"}
    by_date = {item["date"]: item for item in labels}
    grouped: Dict[str, List[float]] = {key: [] for key in REGIME_KEYS}
    for day, value in zip(dates, strategy_returns):
        label = by_date.get(day)
        if not label:
            continue
        if label.get("trend") in grouped:
            grouped[str(label["trend"])].append(float(value))
        if label.get("volatility") in grouped:
            grouped[str(label["volatility"])].append(float(value))
    output: Dict[str, Any] = {}
    for key, values in grouped.items():
        if len(values) < 20:
            output[key] = {"status": "insufficient", "cagr": None, "observations": len(values)}
        else:
            output[key] = {"status": "ok", "cagr": sum(values) / len(values) * 244, "observations": len(values)}
    return {"status": "ok", "regimes": output, "cagr_note": "分组内的日收益均值乘 244，只用于环境对照，不是账户复利年化"}
