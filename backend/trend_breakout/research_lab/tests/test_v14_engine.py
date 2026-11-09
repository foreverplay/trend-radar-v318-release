"""V1.4 搜索空间和已保存独立成交的核对。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_lab.lab.optimizer_lite import _sell_fill
from research_lab.lab.v14_engine import FAST_EXITS, _hash, _pace, audit_strategy, fast_specs, filter_catalog, grid_specs


def test_grid_reaches_10000_unique_configs():
    specs = grid_specs(10000)
    hashes = {_hash(spec, "2024-01-02", "2026-11-03", "data") for spec in specs}
    assert len(specs) == 10000
    assert len(hashes) == 10000
    assert max(len(spec["conditions"]) for spec in specs) <= 3


def test_saved_b01_trades_recompute_from_prices_and_fees():
    payload = audit_strategy("Ld5f4b158b6da126a")
    assert payload["present"] is True
    assert payload["trades"] == 47
    assert payload["problem_count"] == 0
    assert payload["recomputed_matches"] is True
    assert payload["capital_per_trade"] == 100000


def test_fast_specs_only_use_short_holds():
    specs = fast_specs(5000)
    assert len(specs) > 1000
    assert len({_hash(spec, "2024-01-02", "2026-11-03", "data") for spec in specs}) == len(specs)
    assert {spec["exit"] for spec in specs} <= set(FAST_EXITS)
    assert max(len(spec["conditions"]) for spec in specs) <= 3


def test_library_filter_keeps_positive_return_and_can_rank_annualized_or_worst_loss():
    rows = [
        {"strategy_id": "short", "conditions": ["B01"], "trade_count": 40, "avg_net_return": 0.012, "win_rate": 0.6, "payoff": 1.2, "worst_return": -0.08, "avg_holding_sessions": 5, "annualized_reuse": 0.8, "hanging": False},
        {"strategy_id": "steady", "conditions": ["B01", "grade_A"], "trade_count": 40, "avg_net_return": 0.02, "win_rate": 0.7, "payoff": 1.1, "worst_return": -0.03, "avg_holding_sessions": 40, "annualized_reuse": 0.13, "hanging": False},
        {"strategy_id": "loss", "conditions": ["B03"], "trade_count": 40, "avg_net_return": -0.01, "win_rate": 0.4, "payoff": 0.8, "worst_return": -0.01, "avg_holding_sessions": 5, "annualized_reuse": -0.4, "hanging": False},
        {"strategy_id": "hanging", "conditions": ["B01"], "trade_count": 40, "avg_net_return": 0.2, "win_rate": 1, "payoff": None, "worst_return": 0.01, "avg_holding_sessions": 5, "annualized_reuse": 9, "hanging": True},
    ]
    annual = filter_catalog(rows, "annualized", positive=True, min_trades=30)
    drawdown = filter_catalog(rows, "drawdown", positive=True, min_trades=30)
    graded = filter_catalog(rows, "annualized", positive=True, grade="A")
    assert [item["strategy_id"] for item in annual["rows"]] == ["short", "steady"]
    assert drawdown["rows"][0]["strategy_id"] == "steady"
    assert [item["strategy_id"] for item in graded["rows"]] == ["steady"]
    assert "账户" in drawdown["note"]


def test_five_day_positive_trade_annualizes_above_a_long_hold():
    short = {"metrics": {"avg_net_return": 0.012}, "trades": [{"holding_sessions": 5}] * 30}
    long = {"metrics": {"avg_net_return": 0.052}, "trades": [{"holding_sessions": 80}] * 30}
    _pace(short)
    _pace(long)
    assert short["metrics"]["annualized_reuse"] > long["metrics"]["annualized_reuse"]
    assert short["metrics"]["avg_holding_sessions"] == 5


def test_etf_sell_does_not_charge_stock_stamp_tax():
    fill, reason = _sell_fill("2024-06-04", 10.0, 10.2, 1_000_000, 1000, "ETF", 1000)
    assert reason is None
    assert fill["stamp_tax"] == 0
    stock, _stock_reason = _sell_fill("2024-06-04", 10.0, 10.2, 1_000_000, 1000, "SH_MAIN", 1000)
    assert stock["stamp_tax"] > 0
