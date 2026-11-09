"""同一套指标供选股和策略使用。窗口只看当时及以前的价格。"""
from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd

MA_WINDOWS = (5, 10, 20, 30, 60, 120, 250)
RS_WINDOWS = (20, 60, 120)


def relative_strength(stock_return: Optional[float], benchmark_return: Optional[float]) -> Optional[float]:
    if stock_return is None or benchmark_return is None:
        return None
    if pd.isna(stock_return) or pd.isna(benchmark_return):
        return None
    base = 1.0 + float(benchmark_return)
    if base == 0:
        return None
    return (1.0 + float(stock_return)) / base - 1.0


def _wilder(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()


def add_indicators(frame: pd.DataFrame, benchmark_close: Optional[pd.Series] = None) -> pd.DataFrame:
    out = frame.sort_values("trade_date").copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    volume = out["volume"].astype(float)
    for window in MA_WINDOWS:
        out[f"ma{window}"] = close.rolling(window, min_periods=window).mean()
    for window in (5, 10, 20):
        out[f"vol_ma{window}"] = volume.rolling(window, min_periods=window).mean()
    out["vol_ratio_5"] = volume / out["vol_ma5"]
    out["vol_ratio_20"] = volume / out["vol_ma20"]
    if "amount" in out.columns:
        out["amount_ma20"] = out["amount"].astype(float).rolling(20, min_periods=20).mean()
    prev_close = close.shift(1)
    true_range = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    out["atr14"] = _wilder(true_range, 14)
    out["atr_percent"] = out["atr14"] / close
    returns = close.pct_change()
    out["volatility_20"] = returns.rolling(20, min_periods=20).std()
    out["volatility_60"] = returns.rolling(60, min_periods=60).std()
    for window in (20, 60):
        rolling_max = close.rolling(window, min_periods=window).max()
        out[f"max_drawdown_{window}"] = close / rolling_max - 1.0
    up = high.diff()
    down = -low.diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=out.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=out.index)
    plus_di = 100.0 * _wilder(plus_dm, 14) / out["atr14"]
    minus_di = 100.0 * _wilder(minus_dm, 14) / out["atr14"]
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    out["adx14"] = _wilder(dx, 14)
    gain = _wilder(returns.clip(lower=0), 14)
    loss = _wilder((-returns.clip(upper=0)), 14)
    out["rsi14"] = 100.0 - 100.0 / (1.0 + gain / loss.replace(0, np.nan))
    ema12 = close.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = close.ewm(span=26, adjust=False, min_periods=26).mean()
    out["macd"] = ema12 - ema26
    out["macd_signal"] = out["macd"].ewm(span=9, adjust=False, min_periods=9).mean()
    out["macd_hist"] = out["macd"] - out["macd_signal"]
    out["prior_high_20"] = high.shift(1).rolling(20, min_periods=20).max()
    out["ma60_prev10"] = out["ma60"].shift(10)
    out["return_20"] = close / close.shift(20) - 1.0
    out["return_60"] = close / close.shift(60) - 1.0
    if benchmark_close is not None:
        bench = benchmark_close.reindex(out["trade_date"].astype(str)).astype(float)
        bench.index = out.index
        for window in RS_WINDOWS:
            stock_ret = close / close.shift(window) - 1.0
            bench_ret = bench / bench.shift(window) - 1.0
            out[f"rs{window}"] = [
                relative_strength(s, b) for s, b in zip(stock_ret.tolist(), bench_ret.tolist())
            ]
    else:
        for window in RS_WINDOWS:
            out[f"rs{window}"] = np.nan
    return out


def entry_state(row: pd.Series) -> str:
    close = _num(row, "close")
    ma20 = _num(row, "ma20")
    ma60 = _num(row, "ma60")
    atr = _num(row, "atr14")
    if close is None or ma20 is None or atr is None or atr <= 0:
        return "NO_SIGNAL"
    extension = (close - ma20) / atr
    trend = _trend_ok(row)
    if extension >= 4:
        return "OVEREXTENDED"
    if ma20 is not None and ma60 is not None and close < ma20 and close < ma60:
        return "WEAKENING"
    if bool(row.get("pullback_confirmed")):
        return "PULLBACK_CONFIRMED"
    if bool(row.get("breakout_confirmed")):
        return "BREAKOUT_CONFIRMED"
    if bool(row.get("pullback_waiting")):
        return "PULLBACK_WAITING"
    prior = _num(row, "prior_high_20")
    if trend and prior is not None and prior - atr <= close <= prior:
        return "BREAKOUT_READY"
    if trend:
        return "TREND_CONFIRMED"
    return "NO_SIGNAL"


def _trend_ok(row: pd.Series) -> bool:
    close = _num(row, "close")
    ma20 = _num(row, "ma20")
    ma60 = _num(row, "ma60")
    ma60_prev = _num(row, "ma60_prev10")
    return None not in (close, ma20, ma60, ma60_prev) and close > ma60 and ma20 > ma60 and ma60 > ma60_prev


def score_row(row: pd.Series) -> dict:
    """六项满分分别是 25、25、20、15、10、5。缺指标时总分留空，不补 0。"""
    parts = {
        "trend": _trend_points(row),
        "relative_strength": _rs_points(row),
        "industry": _industry_points(row),
        "volume": _volume_points(row),
        "volatility": _volatility_points(row),
        "entry": _entry_points(row),
    }
    if any(value is None for value in parts.values()):
        total = None
    else:
        total = round(sum(parts.values()), 2)
    return {"components": parts, "total": total}


def _trend_points(row: pd.Series) -> Optional[float]:
    flags = []
    close = _num(row, "close")
    for name in ("ma20", "ma60", "ma120"):
        value = _num(row, name)
        if close is None or value is None:
            return None
        flags.append(close > value)
    ma20, ma60, ma120 = _num(row, "ma20"), _num(row, "ma60"), _num(row, "ma120")
    prev = _num(row, "ma60_prev10")
    if None in (ma20, ma60, ma120, prev):
        return None
    flags.extend([ma20 > ma60, ma60 > ma120, ma60 > prev])
    return round(25.0 * sum(1 for item in flags if item) / len(flags), 2)


def _rs_points(row: pd.Series) -> Optional[float]:
    rs20, rs60 = _num(row, "rs20"), _num(row, "rs60")
    rank = _num(row, "rs60_rank")
    if None in (rs20, rs60, rank):
        return None
    points = 0.0
    if rs60 > 0:
        points += 10
    if rs20 > 0:
        points += 8
    if rank <= 0.30:
        points += 7
    return points


def _industry_points(row: pd.Series) -> Optional[float]:
    rs20, rs60 = _num(row, "industry_rs20"), _num(row, "industry_rs60")
    rank = _num(row, "industry_rank20")
    if None in (rs20, rs60, rank):
        return None
    points = 0.0
    if rs20 > 0 and rs60 > 0:
        points += 12
    if rank <= 0.30:
        points += 8
    return points


def _volume_points(row: pd.Series) -> Optional[float]:
    amount = _num(row, "amount_ma20")
    ratio = _num(row, "vol_ratio_20")
    if amount is None or ratio is None:
        return None
    points = 8.0 if amount >= 100_000_000 else 3.0
    if 0.8 <= ratio <= 2.5:
        points += 7
    elif ratio > 2.5:
        points += 3
    return points


def _volatility_points(row: pd.Series) -> Optional[float]:
    atr_pct = _num(row, "atr_percent")
    if atr_pct is None:
        return None
    if 0.015 <= atr_pct <= 0.06:
        return 10.0
    if atr_pct < 0.015:
        return 6.0
    if atr_pct <= 0.09:
        return 4.0
    return 1.0


def _entry_points(row: pd.Series) -> Optional[float]:
    state = row.get("entry_state")
    if not isinstance(state, str):
        return None
    if state in {"PULLBACK_CONFIRMED", "BREAKOUT_CONFIRMED"}:
        return 5.0
    if state in {"PULLBACK_WAITING", "BREAKOUT_READY", "TREND_CONFIRMED"}:
        return 2.0
    return 0.0


def mark_patterns(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    close = out["close"].astype(float)
    trend = (close > out["ma60"]) & (out["ma20"] > out["ma60"]) & (out["ma60"] > out["ma60_prev10"])
    recent_low = out["low"].rolling(8, min_periods=8).min()
    near_ma = (recent_low - out["ma20"]).abs() <= out["atr14"]
    holds_ma60 = recent_low >= out["ma60"] - 0.3 * out["atr14"]
    shrink = out["volume"].rolling(5, min_periods=5).mean() < out["vol_ma20"]
    pulled = close < close.shift(1).rolling(8, min_periods=8).max()
    out["pullback_waiting"] = (trend & near_ma & holds_ma60 & shrink & pulled).fillna(False).astype(bool)
    previous_pullback = out["pullback_waiting"].shift(1)
    previous_pullback = previous_pullback.where(previous_pullback.notna(), False).astype(bool)
    out["pullback_confirmed"] = (
        previous_pullback
        & (close > out["high"].shift(1))
        & (close > out["ma20"])
        & (out["volume"] >= out["vol_ma5"])
    ).fillna(False).astype(bool)
    stretch = (close - out["ma20"]) / out["atr14"]
    out["breakout_confirmed"] = (
        trend
        & (close > out["prior_high_20"])
        & (out["vol_ratio_20"] >= 1.3)
        & (stretch <= 2.0)
    ).fillna(False).astype(bool)
    return out


def market_regime(index_frame: pd.DataFrame) -> str:
    if index_frame.empty or "ma60" not in index_frame.columns or "ma60_prev10" not in index_frame.columns:
        return "UNKNOWN"
    last = index_frame.iloc[-1]
    close, ma60, prev = _num(last, "close"), _num(last, "ma60"), _num(last, "ma60_prev10")
    if None in (close, ma60, prev):
        return "UNKNOWN"
    if close > ma60 and ma60 > prev:
        return "STRONG"
    if close < ma60 and ma60 < prev:
        return "WEAK"
    return "NEUTRAL"


def _num(row: pd.Series, name: str) -> Optional[float]:
    if name not in row.index:
        return None
    value = row[name]
    if value is None or pd.isna(value):
        return None
    return float(value)
