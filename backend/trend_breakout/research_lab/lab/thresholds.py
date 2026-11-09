"""集中放置研究筛选阈值。它们不是盈利保证。"""
from __future__ import annotations

ANNUAL_SESSIONS = 244
MIN_ANNUALIZE_SESSIONS = 60

GATES = {
    "max_drawdown": 0.20,
    "min_calmar": 1.0,
    "min_profit_factor": 1.2,
    "min_trades": 100,
    "max_trade_profit_share": 0.50,
    "max_year_profit_share": 0.70,
}

REGIME = {
    "lookback_sessions": 120,
    "vol_lookback_sessions": 20,
    "bull_return": 0.20,
    "bear_return": -0.20,
}

COST_STRESS_KEYS = ("standard", "slippage_1_5x", "slippage_2x", "adverse_open")
REGIME_KEYS = ("bull", "bear", "range", "high_vol", "low_vol")
