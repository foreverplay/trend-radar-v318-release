"""首批 12 个实验。每个后续实验相对 E01 只改一个条件。"""
from __future__ import annotations

from typing import Any, Dict

STRATEGIES = (
    {"strategy_id": "S_TREND", "name": "趋势", "strategy_type": "Trend", "description": "趋势确认后的延续", "version": "1.0"},
    {"strategy_id": "S_PULLBACK", "name": "趋势回踩", "strategy_type": "Pullback", "description": "趋势中的回调介入", "version": "1.0"},
    {"strategy_id": "S_ROTATION", "name": "行业轮动", "strategy_type": "Rotation", "description": "行业强度与个股", "version": "1.0"},
    {"strategy_id": "S_DIVIDEND", "name": "红利趋势", "strategy_type": "Dividend", "description": "股息质量与价格趋势", "version": "1.0"},
    {"strategy_id": "S_REVERSAL", "name": "超跌反转", "strategy_type": "Reversal", "description": "上升趋势里的短期回调", "version": "1.0"},
    {"strategy_id": "S_MOMENTUM", "name": "突破加速", "strategy_type": "Momentum", "description": "平台或放量后的延续", "version": "1.0"},
)


def _spec(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "version": "1.0",
        "parent_id": "E01",
        "strategy_id": "S_TREND",
        "strategy_type": "Trend",
        "status": "research",
        "entry_flags": ["trend_confirmation"],
        "exit_flags": ["structure_break"],
        "holding_mode": "fixed",
        "parameter_space": {},
        "universe": {
            "market": "A_share",
            "boards": None,
            "exclude_st": True,
            "exclude_suspended": True,
            "pit_required": True,
        },
        "execution": {
            "signal_time": "after_close",
            "execution_time": "next_trade_day",
            "price_model": "next_open",
        },
        "portfolio": {
            "initial_capital": None,
            "max_positions": None,
            "max_position_weight": None,
            "max_industry_weight": None,
            "reserve_cash_rate": None,
            "sizing": None,
        },
        "validation": {"method": "walk_forward", "embargo_sessions": 5},
    }
    base.update(overrides)
    return base


EXPERIMENTS = {
    "E01": _spec(
        experiment_id="E01",
        name="纯趋势策略",
        hypothesis="趋势确认本身是否具有正向预测能力",
        parent_id=None,
        delta=None,
    ),
    "E02": _spec(
        experiment_id="E02",
        name="趋势加大盘环境",
        hypothesis="过滤弱势大盘是否能减少错误交易",
        delta="entry:market_not_weak",
        entry_flags=["trend_confirmation", "market_not_weak"],
    ),
    "E03": _spec(
        experiment_id="E03",
        name="趋势加行业强度",
        hypothesis="强行业是否具有更好的持续上涨表现",
        strategy_id="S_ROTATION",
        strategy_type="Rotation",
        delta="entry:sector_strong",
        entry_flags=["trend_confirmation", "sector_strong"],
    ),
    "E04": _spec(
        experiment_id="E04",
        name="趋势加个股相对强度",
        hypothesis="强于大盘的个股是否具有超额收益",
        delta="entry:relative_strength",
        entry_flags=["trend_confirmation", "relative_strength"],
    ),
    "E05": _spec(
        experiment_id="E05",
        name="趋势加平台突破",
        hypothesis="平台突破是否具有更好的交易期望",
        strategy_id="S_MOMENTUM",
        strategy_type="Momentum",
        delta="entry:platform_breakout",
        entry_flags=["trend_confirmation", "platform_breakout"],
    ),
    "E06": _spec(
        experiment_id="E06",
        name="趋势加缩量回踩",
        hypothesis="上升趋势中的缩量回踩是否改善盈亏比",
        strategy_id="S_PULLBACK",
        strategy_type="Pullback",
        delta="entry:pullback_shrink_volume",
        entry_flags=["trend_confirmation", "pullback_shrink_volume"],
    ),
    "E07": _spec(
        experiment_id="E07",
        name="趋势加波动率收缩",
        hypothesis="波动率收缩后的扩张是否具有优势",
        delta="entry:volatility_contraction",
        entry_flags=["trend_confirmation", "volatility_contraction"],
    ),
    "E08": _spec(
        experiment_id="E08",
        name="趋势加成交量确认",
        hypothesis="成交量能否提高突破质量",
        strategy_id="S_MOMENTUM",
        strategy_type="Momentum",
        delta="entry:volume_confirm",
        entry_flags=["trend_confirmation", "volume_confirm"],
    ),
    "E09": _spec(
        experiment_id="E09",
        name="趋势加动态止损",
        hypothesis="动态止损能否改善回撤",
        delta="exit:atr_stop",
        exit_flags=["structure_break", "atr_stop"],
        parameter_space={"atr_multiple": [1.8, 1.9, 2.0, 2.1, 2.2], "center": 2.0},
    ),
    "E10": _spec(
        experiment_id="E10",
        name="趋势加动态持仓",
        hypothesis="动态持仓能否改善大行情捕获能力",
        delta="holding:while_trend",
        holding_mode="while_trend",
    ),
    "E11": _spec(
        experiment_id="E11",
        name="红利质量加趋势",
        hypothesis="优质红利股票是否存在独立交易优势",
        strategy_id="S_DIVIDEND",
        strategy_type="Dividend",
        delta="entry:dividend_quality",
        entry_flags=["trend_confirmation", "dividend_quality"],
    ),
    "E12": _spec(
        experiment_id="E12",
        name="长期趋势加短期反转",
        hypothesis="上升趋势中的短期回调是否具有更好的介入机会",
        strategy_id="S_REVERSAL",
        strategy_type="Reversal",
        delta="entry:short_reversal",
        entry_flags=["trend_confirmation", "short_reversal"],
    ),
}

SUITE_V1 = tuple(f"E{index:02d}" for index in range(1, 13))


def engine_overlay(spec: Dict[str, Any]) -> Dict[str, Any]:
    """基线的趋势确认和结构退出仍由原引擎的评级、EXIT 信号承担。"""
    return {
        "require_flags": [name for name in spec["entry_flags"] if name != "trend_confirmation"],
        "exit_flags": [name for name in spec["exit_flags"] if name != "structure_break"],
        "holding_mode": spec["holding_mode"],
        "exit_signals": ["EXIT"],
    }


def public_summary(spec: Dict[str, Any]) -> Dict[str, Any]:
    delta = spec.get("delta") or "基线"
    return {
        "experiment_id": spec["experiment_id"],
        "name": spec["name"],
        "strategy_type": spec["strategy_type"],
        "hypothesis": spec["hypothesis"],
        "delta": delta,
        "status": spec["status"],
    }
