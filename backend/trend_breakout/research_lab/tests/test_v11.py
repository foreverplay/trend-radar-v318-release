"""V1.1 的指标、成交接入和数据阻断。不把缺失数据写成收益。"""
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
from research_lab.data.providers import provider_report
from research_lab.lab.executable import _e15_reason, run_suite
from research_lab.lab.features import relative_strength, score_row


def _assumptions():
    return {
        "commission_rate": 0.0003,
        "commission_min": 5.0,
        "slippage_bps": 0,
        "price_limit_pct_by_board": {"SH_MAIN": 10},
        "min_buy_lot_by_board": {"SH_MAIN": 100},
        "accept_no_corporate_action_table": True,
    }


def _build(path: Path, day2_open: float, day2_low: float, signals):
    dates = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06"]
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_bars_raw (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE index_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE security_status_asof (symbol TEXT, trade_date TEXT, board TEXT, st_status TEXT, days_listed INTEGER)")
    conn.execute("CREATE TABLE strategy_signals (symbol TEXT, trade_date TEXT, entry INTEGER, exit_signal TEXT, score REAL, stop_price REAL)")
    prices = {
        "2024-06-03": (10.0, 10.2, 9.8, 10.0),
        "2024-06-04": (day2_open, max(day2_open, 10.4), day2_low, 10.2),
        "2024-06-05": (10.2, 10.5, 10.0, 10.3),
        "2024-06-06": (10.3, 10.4, 10.1, 10.2),
    }
    for date in dates:
        conn.execute("INSERT INTO index_bars VALUES ('000001', ?, 1, 1, 1, 1, 1, 1)", (date,))
        open_px, high, low, close = prices[date]
        conn.execute(
            "INSERT INTO daily_bars_raw VALUES ('600001', ?, ?, ?, ?, ?, 10000, ?)",
            (date, open_px, high, low, close, close * 10000),
        )
        conn.execute("INSERT INTO security_status_asof VALUES ('600001', ?, 'SH_MAIN', 'NORMAL', 1000)", (date,))
    for row in signals:
        conn.execute("INSERT INTO strategy_signals VALUES ('600001', ?, ?, ?, ?, ?)", row)
    conn.commit()
    conn.close()


def _config(path: Path):
    return {
        "mode": "diagnostic",
        "score_mode": "explicit_signal",
        "strategy_id": "E01",
        "suite": "v1.1",
        "validity": "SURVIVORSHIP_BIASED",
        "start_date": "2024-06-03",
        "end_date": "2024-06-06",
        "volume_unit": "share",
        "codes": ["600001"],
        "assumptions": _assumptions(),
        "entry": {"grades": ["A"], "entry_statuses": ["CONFIRMED"]},
        "exit": {"exit_signals": ["EXIT", "ATR_STOP"], "max_holding_trading_days": 40},
        "portfolio": {
            "initial_capital": 1_000_000,
            "max_positions": 10,
            "single_position_limit": 0.10,
            "risk_per_trade": 0.005,
            "sizing": "fixed_risk",
            "allow_short": False,
            "allow_leverage": False,
        },
    }


def test_relative_strength_uses_the_stated_ratio():
    assert relative_strength(0.10, 0.05) == pytest.approx((1.10 / 1.05) - 1)


def test_score_stays_blank_when_industry_is_missing():
    row = pd.Series({
        "close": 10, "ma20": 9, "ma60": 8, "ma120": 7, "ma60_prev10": 7.5,
        "rs20": 0.1, "rs60": 0.1, "rs60_rank": 0.2,
        "amount_ma20": 200_000_000, "vol_ratio_20": 1.0, "atr_percent": 0.02,
        "entry_state": "TREND_CONFIRMED",
    })
    assert score_row(row)["total"] is None


def test_explicit_signal_buys_next_day_and_sizes_from_stop(tmp_path: Path):
    db = tmp_path / "book.sqlite"
    _build(db, 10.0, 9.9, [
        ("2024-06-03", 1, "HOLD", 1, 8.0),
        ("2024-06-04", 0, "HOLD", 0, None),
        ("2024-06-05", 0, "EXIT", 0, None),
        ("2024-06-06", 0, "HOLD", 0, None),
    ])
    result = run_execution(_config(db), db, tmp_path / "out", run_id="explicit01")
    assert result.status == "completed"
    buys = [row for row in result.orders if row["side"] == "BUY" and row["status"] == "FILLED"]
    sells = [row for row in result.orders if row["side"] == "SELL" and row["status"] == "FILLED"]
    assert buys[0]["date"] == "2024-06-04"
    assert buys[0]["signal_date"] == "2024-06-03"
    assert buys[0]["quantity"] == 2500
    assert sells[0]["date"] == "2024-06-06"
    assert result.manifest["validity"] == "SURVIVORSHIP_BIASED"
    assert not any(row["date"] == "2024-06-04" and row["side"] == "SELL" and row["status"] == "FILLED" for row in result.orders)


def test_limit_up_is_not_a_buy(tmp_path: Path):
    db = tmp_path / "limit.sqlite"
    _build(db, 11.0, 11.0, [("2024-06-03", 1, "HOLD", 1, 8.0), ("2024-06-04", 0, "HOLD", 0, None), ("2024-06-05", 0, "HOLD", 0, None), ("2024-06-06", 0, "HOLD", 0, None)])
    result = run_execution(_config(db), db, tmp_path / "limit-out", run_id="limit01")
    assert any(row["reason"] == "limit_up" for row in result.orders)
    assert not any(row["status"] == "FILLED" and row["side"] == "BUY" for row in result.orders)


def test_stop_touch_sells_on_the_following_open(tmp_path: Path):
    db = tmp_path / "stop.sqlite"
    _build(db, 10.0, 7.5, [
        ("2024-06-03", 1, "HOLD", 1, 8.0),
        ("2024-06-04", 0, "HOLD", 0, None),
        ("2024-06-05", 0, "HOLD", 0, None),
        ("2024-06-06", 0, "HOLD", 0, None),
    ])
    result = run_execution(_config(db), db, tmp_path / "stop-out", run_id="stop01")
    sells = [row for row in result.orders if row["side"] == "SELL" and row["status"] == "FILLED"]
    assert sells[0]["date"] == "2024-06-05"
    assert sells[0]["price"] == pytest.approx(10.2)
    assert "ATR_STOP" in sells[0]["reason"]


def test_missing_financials_do_not_fail_the_other_strategies(tmp_path: Path, monkeypatch):
    import research_lab.lab.executable as executable
    monkeypatch.setattr(executable, "STORE_PATH", tmp_path / "missing.sqlite")
    summary = run_suite("auto", tmp_path)
    by_id = {item["strategy_id"]: item for item in summary["runs"]}
    assert "资产负债率" in _e15_reason()
    assert by_id["E15"]["run_status"] == "blocked"
    assert by_id["E01"]["run_status"] == "blocked"
    assert by_id["E13"]["run_status"] == "blocked"
    assert summary["failed"] == 0
    assert summary["completed"] == 0


def test_one_provider_failure_keeps_the_others():
    report = provider_report()
    names = {item["name"]: item for item in report["providers"]}
    assert names["BaoStock"]["ok"] is False
    assert "Local" in names
    assert "AKShare" in names
    assert len(report["providers"]) == 4
