"""独立交易：每笔 10 万元，不把组合账户收益当成策略结果。"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pandas as pd
import pytest

_LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_LAB))
sys.path.insert(0, str(_LAB.parent))

from execution_loop import run_execution
from research_lab.lab.optimizer_lite import (
    BASELINE,
    CAPITAL,
    _entry_one,
    _wilson,
    blank_spec,
    build_boards,
    catalog,
    config_hash,
    rejection_reasons,
    summarize,
    synthetic_book,
    trades_known_before,
    trades_signaled_between,
    walk_symbol,
)


def _bars(n=8, price=10.0):
    rows = []
    prev = price
    for index in range(n):
        close = price + index * 0.05
        rows.append({
            "trade_date": f"2024-06-{3 + index:02d}",
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000,
            "prev_close": prev,
            "ma20": close - 1,
            "ma60": close - 2,
            "atr": 0.2,
            "days_listed": 1000,
        })
        prev = close
    return rows


def test_each_symbol_uses_its_own_100000():
    rows = _bars()
    entry = [True] + [False] * (len(rows) - 1)
    left, _, _ = walk_symbol("600001", synthetic_book("600001", rows, {"B01": entry}), entry, "hold_5", "B01")
    right, _, _ = walk_symbol("000001", synthetic_book("000001", rows, {"B01": entry}), entry, "hold_5", "B01")
    assert left and right
    assert left[0]["capital"] == CAPITAL
    assert left[0]["quantity"] == right[0]["quantity"]
    assert left[0]["quantity"] >= 5000


def test_open_trade_blocks_a_second_overlap():
    rows = _bars()
    entry = [True, True] + [False] * (len(rows) - 2)
    trades, still, _ = walk_symbol("600001", synthetic_book("600001", rows, {"B01": entry}), entry, "hold_20", "B01")
    assert trades == []
    assert still["status"] == "open"
    metrics = summarize(trades)
    assert metrics["trade_count"] == 0
    assert metrics["win_rate"] is None


def test_limit_up_does_not_buy():
    rows = _bars(4)
    rows[1]["open"] = 11.0
    rows[1]["prev_close"] = 10.0
    entry = [True, False, False, False]
    trades, _, counts = walk_symbol("600001", synthetic_book("600001", rows, {"B01": entry}), entry, "hold_2", "B01")
    assert trades == []
    assert counts["limit_up"] == 1


def test_breakout_uses_prior_high_not_today():
    rows = []
    for index in range(12):
        high = 30 if index == 11 else 11
        close = 12 if index == 11 else 10
        rows.append({
            "symbol": "600001",
            "trade_date": f"2024-01-{index + 1:02d}",
            "open": close, "high": high, "low": close - 0.2, "close": close, "volume": 100000,
            "ma20": 9, "ma60": 8, "ma120": 7, "ma60_prev10": 7.5, "atr14": 0.4,
            "vol_ma20": 100, "vol_ma5": 80, "vol_ratio_20": 1, "rsi14": 50,
            "volatility_20": 0.01, "prior_high_20": 11, "pullback_confirmed": False,
        })
    frame = _entry_one(pd.DataFrame(rows))
    assert bool(frame.iloc[-1]["B03"]) is True


def test_one_trade_cannot_win_the_board_and_portfolio_result_is_not_independent():
    metrics = summarize([{"sell_date": "2024-02-01", "signal_date": "2024-01-03", "net_return": 1, "net": 100000, "capital": CAPITAL, "holding_sessions": 5, "horizons": {}}])
    assert "样本不足" in rejection_reasons(metrics, "win")
    portfolio = {
        "status": "completed",
        "strategy_id": BASELINE["strategy_id"],
        "spec": blank_spec(),
        "metrics": {"trade_count": 94, "avg_net_return": None, "full_capital": False, "profit_factor_ok": True, "win_rate": 0.54},
    }
    boards = build_boards([portfolio])
    assert boards["win_rate"]["status"] == "NO_QUALIFIED_STRATEGY"
    assert boards["avg_net_return"]["rows"] == []
    assert BASELINE["run_id"].startswith("DYN_")


def test_negative_average_is_not_a_win_rate_winner():
    trades = []
    for index in range(32):
        trades.append({"sell_date": f"2024-03-{(index % 28) + 1:02d}", "signal_date": "2024-01-03", "net_return": 0.01, "net": 1000, "capital": CAPITAL, "holding_sessions": 4, "horizons": {}})
    for index in range(8):
        trades.append({"sell_date": f"2024-04-{(index % 28) + 1:02d}", "signal_date": "2024-01-03", "net_return": -0.2, "net": -20000, "capital": CAPITAL, "holding_sessions": 4, "horizons": {}})
    metrics = summarize(trades)
    assert metrics["win_rate"] > 0.7
    assert metrics["avg_net_return"] < 0
    assert "平均单笔净收益不大于0" in rejection_reasons(metrics, "win")


def test_wilson_interval_and_oos_split_ignore_future_sells():
    low, high = _wilson(15, 30)
    assert low < 0.5 < high
    trades = [
        {"signal_date": "2024-06-01", "sell_date": "2024-08-01", "net_return": 0.1, "net": 1, "capital": CAPITAL, "holding_sessions": 5, "horizons": {}},
        {"signal_date": "2024-12-30", "sell_date": "2025-02-01", "net_return": 0.5, "net": 1, "capital": CAPITAL, "holding_sessions": 5, "horizons": {}},
        {"signal_date": "2025-01-10", "sell_date": "2025-02-15", "net_return": -0.02, "net": -1, "capital": CAPITAL, "holding_sessions": 5, "horizons": {}},
    ]
    assert len(trades_known_before(trades, "2025-01-01")) == 1
    assert [item["signal_date"] for item in trades_signaled_between(trades, "2025-01-01", "2025-03-31")] == ["2025-01-10"]


def test_catalog_has_at_least_100_distinct_configs():
    specs = catalog("A")
    hashes = {config_hash(spec, "2024-01-02", "2026-11-03", "data") for spec in specs}
    assert len(specs) >= 100
    assert len(hashes) == len(specs)
    assert len({spec["entry"] for spec in specs[:100]}) >= 8


def test_fill_matches_execution_engine(tmp_path: Path):
    dates = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06", "2024-06-07", "2024-06-10", "2024-06-11"]
    prices = {
        "2024-06-03": (10.0, 10.2, 9.9, 10.0),
        "2024-06-04": (10.2, 10.4, 10.1, 10.3),
        "2024-06-05": (10.4, 10.6, 10.2, 10.5),
        "2024-06-06": (10.6, 10.8, 10.4, 10.7),
        "2024-06-07": (10.8, 11.0, 10.6, 10.9),
        "2024-06-10": (11.0, 11.2, 10.8, 11.1),
        "2024-06-11": (11.2, 11.4, 11.0, 11.3),
    }
    db = tmp_path / "book.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE daily_bars_raw (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE index_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE security_status_asof (symbol TEXT, trade_date TEXT, board TEXT, st_status TEXT, days_listed INTEGER)")
    conn.execute("CREATE TABLE strategy_signals (symbol TEXT, trade_date TEXT, entry INTEGER, exit_signal TEXT, score REAL, stop_price REAL)")
    prev = 9.8
    rows = []
    for date in dates:
        open_, high, low, close = prices[date]
        conn.execute("INSERT INTO index_bars VALUES ('000001', ?, 1, 1, 1, 1, 1, 1)", (date,))
        conn.execute("INSERT INTO daily_bars_raw VALUES ('600001', ?, ?, ?, ?, ?, 1000000, ?)", (date, open_, high, low, close, close * 1000000))
        conn.execute("INSERT INTO security_status_asof VALUES ('600001', ?, 'SH_MAIN', 'NORMAL', 1000)", (date,))
        conn.execute("INSERT INTO strategy_signals VALUES ('600001', ?, ?, 'HOLD', 1, NULL)", (date, 1 if date == dates[0] else 0))
        rows.append({
            "trade_date": date, "open": open_, "high": high, "low": low, "close": close,
            "volume": 1_000_000, "prev_close": prev, "ma20": close - 1, "ma60": close - 2, "atr": 0.2, "days_listed": 1000,
        })
        prev = close
    conn.commit()
    conn.close()
    result = run_execution({
        "mode": "diagnostic",
        "score_mode": "explicit_signal",
        "strategy_id": "lite_check",
        "suite": "v1.3.1",
        "validity": "SURVIVORSHIP_BIASED",
        "start_date": dates[0],
        "end_date": dates[-1],
        "volume_unit": "share",
        "codes": ["600001"],
        "assumptions": {
            "commission_rate": 0.0003,
            "commission_min": 5.0,
            "slippage_bps": 1.0,
            "price_limit_pct_by_board": {"SH_MAIN": 10},
            "min_buy_lot_by_board": {"SH_MAIN": 100},
            "accept_no_corporate_action_table": True,
        },
        "entry": {"grades": ["A"], "entry_statuses": ["CONFIRMED"]},
        "exit": {"exit_signals": ["EXIT", "ATR_STOP"], "max_holding_trading_days": 5},
        "portfolio": {
            "initial_capital": 100000,
            "max_positions": 1,
            "single_position_limit": 1.0,
            "reserve_cash_rate": 0,
            "sizing": "cap_weight",
            "allow_short": False,
            "allow_leverage": False,
        },
    }, db, tmp_path / "out", run_id="lite_check")
    entry = [True] + [False] * (len(dates) - 1)
    trades, _, _ = walk_symbol("600001", synthetic_book("600001", rows, {"B01": entry}), entry, "hold_5", "B01")
    assert result.status == "completed"
    assert len(trades) == 1
    buy = next(row for row in result.orders if row["side"] == "BUY" and row["status"] == "FILLED")
    sell = next(row for row in result.orders if row["side"] == "SELL" and row["status"] == "FILLED")
    assert trades[0]["buy_date"] == buy["date"]
    assert trades[0]["sell_date"] == sell["date"]
    assert trades[0]["quantity"] == buy["quantity"]
    assert trades[0]["buy_price"] == pytest.approx(buy["price"])
    assert trades[0]["sell_price"] == pytest.approx(sell["price"])
    assert trades[0]["net"] == pytest.approx(result.metrics["final_equity"] - 100000)
