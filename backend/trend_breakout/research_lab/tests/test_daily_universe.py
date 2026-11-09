"""历史每日股票池：评级只用当天及以前的行情，账户按连续成交。"""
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
from research_lab.lab.daily_universe import (
    LABELS,
    STORE_PATH,
    assert_same_day_eligibility,
    build_universe_frame,
    compare_frame,
    signals_from_panel,
    _summarize,
    _write_db,
)
from research_lab.lab.historical_trend import (
    UniverseError,
    evaluate_trend,
    grade_at_least,
    require_historical_universe,
)
import research_lab.lab.daily_universe as daily_universe


def _dates():
    return pd.bdate_range("2023-01-02", "2024-03-29").strftime("%Y-%m-%d").tolist()


def _prices():
    dates = _dates()
    crash = dates.index("2023-10-09")
    rows = []
    for symbol in ("600001", "600002", "600003"):
        for index, trade_date in enumerate(dates):
            if symbol == "600002" and index >= crash:
                close = max(4.0, 12 - (index - crash) * 0.05)
            else:
                close = 30 + index * 0.25
            rows.append({
                "symbol": symbol,
                "trade_date": trade_date,
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": 1_000_000,
                "amount": close * 1_000_000,
            })
    benchmark = pd.DataFrame({
        "trade_date": dates,
        "close": [100 + index * 0.02 for index in range(len(dates))],
    })
    return pd.DataFrame(rows), benchmark


def _universe():
    bars, benchmark = _prices()
    dates = _dates()
    names = pd.DataFrame({
        "symbol": ["600001", "600002", "600003"],
        "name": ["ST测试名", "乙", "丙"],
        "industry": ["当前银行", "当前银行", "当前银行"],
    })
    industry = pd.DataFrame({
        "symbol": ["600001", "600001"],
        "effective_date": ["2023-06-01", "2024-03-01"],
        "industry": ["银行", "未来行业"],
    })
    st_rows = pd.DataFrame({"symbol": ["600001"], "trade_date": ["2024-01-04"], "st_status": ["ST"]})
    frame = build_universe_frame(
        bars,
        benchmark,
        start="2023-08-01",
        end="2024-03-29",
        names=names,
        list_dates={"600003": "2024-02-01"},
        delist_dates={"600003": "2024-02-15"},
        st_rows=st_rows,
        industry_history=industry,
    )
    return bars, benchmark, frame


def _members(frame, trade_date):
    day = frame[(frame["trade_date"] == trade_date) & frame["is_eligible"]]
    return set(day["symbol"])


def test_grade_rank_does_not_use_string_order():
    assert grade_at_least("A+", "A") is True
    assert grade_at_least("A", "A") is True
    assert grade_at_least("B", "A") is False
    assert grade_at_least("D", "A") is False
    assert grade_at_least(None, "A") is False


def test_adjacent_days_have_their_own_pools():
    _bars, _benchmark, frame = _universe()
    january_3 = _members(frame, "2024-01-03")
    january_4 = _members(frame, "2024-01-04")
    assert january_3
    assert january_3 != january_4
    assert "600001" in january_3
    assert "600001" not in january_4
    reason = frame[(frame["symbol"] == "600001") & (frame["trade_date"] == "2024-01-04")]["exclusion_reason"].iloc[0]
    assert reason == "当日为风险警示"


def test_changing_the_last_day_does_not_change_an_earlier_pool():
    bars, benchmark, frame = _universe()
    mutated = bars.copy()
    last = mutated["trade_date"].max()
    mutated.loc[mutated["trade_date"] == last, ["open", "high", "low", "close"]] = 1.0
    rebuilt = build_universe_frame(
        mutated,
        benchmark,
        start="2023-08-01",
        end="2024-03-29",
        list_dates={"600003": "2024-02-01"},
        delist_dates={"600003": "2024-02-15"},
        st_rows=pd.DataFrame({"symbol": ["600001"], "trade_date": ["2024-01-04"], "st_status": ["ST"]}),
    )
    assert _members(frame, "2024-01-03") == _members(rebuilt, "2024-01-03")
    assert frame.loc[frame["trade_date"] == "2024-01-03", "trend_grade"].tolist() == rebuilt.loc[rebuilt["trade_date"] == "2024-01-03", "trend_grade"].tolist()


def test_historical_grade_ignores_future_bars_and_future_industry():
    bars, benchmark, frame = _universe()
    trade_date = "2024-01-03"
    row = frame[(frame["symbol"] == "600001") & (frame["trade_date"] == trade_date)].iloc[0]
    industry = pd.DataFrame({
        "symbol": ["600001", "600001"],
        "effective_date": ["2023-06-01", "2024-03-01"],
        "industry": ["银行", "未来行业"],
    })
    first = evaluate_trend("600001", trade_date, bars, benchmark, industry, rs60_rank=float(row["rs60_rank"]))
    future = bars.copy()
    future.loc[future["trade_date"] > trade_date, "close"] = 1.0
    second = evaluate_trend("600001", trade_date, future, benchmark, industry, rs60_rank=float(row["rs60_rank"]))
    assert first["trend_score"] == pytest.approx(second["trend_score"])
    assert first["trend_grade"] == second["trend_grade"]
    assert first["trend_score"] == pytest.approx(row["trend_score"])
    assert first["trend_grade"] == row["trend_grade"]
    history = bars[(bars["symbol"] == "600001") & (bars["trade_date"] <= trade_date)].tail(20)
    assert first["features"]["ma20"] == pytest.approx(history["close"].mean())
    assert first["industry"] == "银行"
    later = evaluate_trend("600001", "2024-03-20", bars, benchmark, industry, rs60_rank=0.5)
    assert later["industry"] == "未来行业"
    undated = pd.DataFrame({"symbol": ["600001"], "industry": ["当前银行"]})
    assert evaluate_trend("600001", trade_date, bars, benchmark, undated, rs60_rank=0.5)["industry"] is None
    assert row["name"] == "ST测试名"
    assert row["exclusion_reason"] is None or pd.isna(row["exclusion_reason"])


def test_listing_and_delisting_bound_membership():
    _bars, _benchmark, frame = _universe()
    early = frame[(frame["symbol"] == "600003") & (frame["trade_date"] < "2024-02-01")]
    assert not early["is_eligible"].any()
    assert set(early["exclusion_reason"]) == {"尚未上市"}
    late = frame[(frame["symbol"] == "600003") & (frame["trade_date"] > "2024-02-15")]
    assert not late["is_eligible"].any()
    assert set(late["exclusion_reason"]) == {"已退市"}
    window = frame[(frame["symbol"] == "600003") & (frame["trade_date"] >= "2024-02-01") & (frame["trade_date"] <= "2024-02-15") & frame["is_eligible"]]
    assert not window.empty


def test_daily_counts_can_change_and_a_day_can_be_empty():
    _bars, _benchmark, frame = _universe()
    report = compare_frame(frame, "2024-01-03", "2024-02-20", "A")
    counts = [item["count"] for item in report["changes"]]
    assert len(set(counts)) > 1
    assert "2024-01-03" in {item["trade_date"] for item in report["changes"]}
    assert "2024-01-04" in {item["trade_date"] for item in report["changes"]}


def test_ineligible_day_creates_no_buy_and_grade_loss_is_not_an_automatic_sale():
    panel = pd.DataFrame([{
        "symbol": "600001",
        "trade_date": "2024-01-03",
        "close": 20.0,
        "prev_close": 10.0,
        "ma20": 11.0,
        "prev_ma20": 12.0,
        "ma60": 9.0,
        "prior_high_20": 15.0,
        "prior_high_40": 16.0,
        "vol_ratio_20": 2.0,
        "pullback_confirmed": False,
        "exit_ma20": False,
        "atr_percent": 0.02,
    }])
    pool = pd.DataFrame([{
        "symbol": "600001",
        "trade_date": "2024-01-03",
        "is_eligible": False,
        "trend_grade": "B",
        "trend_score": 40.0,
    }])
    blocked = signals_from_panel(panel, pool, ["600001"], ["2024-01-03"], "B05", "trend")
    assert int(blocked.iloc[0]["entry"]) == 0
    assert blocked.iloc[0]["exit_signal"] == "HOLD"
    grade_exit = signals_from_panel(panel, pool, ["600001"], ["2024-01-03"], "B05", "grade")
    assert grade_exit.iloc[0]["exit_signal"] == "EXIT"


def test_zero_grade_day_stays_in_the_calendar():
    frame = pd.DataFrame([
        {"trade_date": "2024-01-03", "symbol": "600001", "trend_grade": "A", "exclusion_reason": None, "is_eligible": True},
        {"trade_date": "2024-01-04", "symbol": "600001", "trend_grade": "C", "exclusion_reason": "趋势评级C低于A", "is_eligible": False},
    ])
    report = compare_frame(frame, "2024-01-03", "2024-01-04", "A")
    assert [item["count"] for item in report["changes"]] == [1, 0]
    assert report["changes"][1]["exited"] == ["600001"]


def test_same_inputs_reproduce_the_same_pool():
    bars, benchmark, frame = _universe()
    again = build_universe_frame(
        bars,
        benchmark,
        start="2023-08-01",
        end="2024-03-29",
        list_dates={"600003": "2024-02-01"},
        delist_dates={"600003": "2024-02-15"},
        st_rows=pd.DataFrame({"symbol": ["600001"], "trade_date": ["2024-01-04"], "st_status": ["ST"]}),
    )
    assert frame["data_version"].iloc[0] == again["data_version"].iloc[0]
    left = frame[["trade_date", "symbol", "trend_grade", "is_eligible"]].reset_index(drop=True)
    right = again[["trade_date", "symbol", "trend_grade", "is_eligible"]].reset_index(drop=True)
    pd.testing.assert_frame_equal(left, right)


def test_latest_snapshot_and_painted_eligibility_are_refused():
    _bars, _benchmark, frame = _universe()
    assert_same_day_eligibility(frame)
    painted = frame.copy()
    painted.loc[painted.index[0], "is_eligible"] = True
    painted.loc[painted.index[0], "trend_grade"] = "B"
    painted.loc[painted.index[0], "exclusion_reason"] = None
    with pytest.raises(UniverseError, match="当天评级"):
        assert_same_day_eligibility(painted)
    broadcast = frame.copy()
    broadcast["pool_scope"] = "latest_snapshot"
    with pytest.raises(UniverseError, match="最新交易日"):
        assert_same_day_eligibility(broadcast)
    with pytest.raises(UniverseError, match="最新交易日"):
        require_historical_universe("latest_snapshot")
    with pytest.raises(UniverseError, match="最新交易日"):
        daily_universe.search_dynamic("2024-01-01", "2024-03-31", "latest_snapshot")


def test_sample_labels_are_limited_and_biased(tmp_path, monkeypatch):
    _bars, _benchmark, frame = _universe()
    summary = _summarize(frame, "2023-08-01", "2024-03-29", "A", "sh000300")
    assert summary["labels"] == ["LIMITED_UNIVERSE", "SURVIVORSHIP_BIASED"]
    assert "LIMITED_UNIVERSE" in summary["message"]
    assert "SURVIVORSHIP_BIASED" in summary["message"]
    monkeypatch.setattr(daily_universe, "DATA_DIR", tmp_path)
    monkeypatch.setattr(daily_universe, "UNIVERSE_DB", tmp_path / "historical_daily_universe.sqlite")
    _write_db(frame, "2023-08-01", "2024-03-29", "A", "sh000300")
    conn = sqlite3.connect(tmp_path / "historical_daily_universe.sqlite")
    labels = conn.execute("SELECT labels FROM universe_meta").fetchone()[0]
    conn.close()
    assert "LIMITED_UNIVERSE" in labels
    assert "SURVIVORSHIP_BIASED" in labels
    assert LABELS == ("LIMITED_UNIVERSE", "SURVIVORSHIP_BIASED")
    if STORE_PATH.is_file():
        store = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
        count = store.execute("SELECT COUNT(DISTINCT symbol) FROM daily_bars_raw WHERE security_type = 'STOCK'").fetchone()[0]
        store.close()
        assert count == 33


def _book(path: Path, signals):
    dates = ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06"]
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_bars_raw (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE index_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE security_status_asof (symbol TEXT, trade_date TEXT, board TEXT, st_status TEXT, days_listed INTEGER)")
    conn.execute("CREATE TABLE strategy_signals (symbol TEXT, trade_date TEXT, entry INTEGER, exit_signal TEXT, score REAL, stop_price REAL)")
    for date in dates:
        conn.execute("INSERT INTO index_bars VALUES ('000001', ?, 100, 100, 100, 100, 1000, 100000)", (date,))
        for symbol in ("600001", "600002"):
            conn.execute(
                "INSERT INTO daily_bars_raw VALUES (?, ?, 100, 101, 99, 100, 10000, 1000000)",
                (symbol, date),
            )
            conn.execute("INSERT INTO security_status_asof VALUES (?, ?, 'SH_MAIN', 'NORMAL', 1000)", (symbol, date))
    for symbol, rows in signals.items():
        for row in rows:
            conn.execute("INSERT INTO strategy_signals VALUES (?, ?, ?, ?, ?, ?)", (symbol, *row))
    conn.commit()
    conn.close()


def _portfolio(capital, positions, limit):
    return {
        "mode": "diagnostic",
        "score_mode": "explicit_signal",
        "strategy_id": "DYN_TEST",
        "suite": "v1.2",
        "validity": "LIMITED_UNIVERSE_SURVIVORSHIP_BIASED",
        "start_date": "2024-06-03",
        "end_date": "2024-06-06",
        "volume_unit": "share",
        "codes": ["600001", "600002"],
        "assumptions": {
            "commission_rate": 0.0003,
            "commission_min": 5.0,
            "slippage_bps": 0,
            "price_limit_pct_by_board": {"SH_MAIN": 10},
            "min_buy_lot_by_board": {"SH_MAIN": 100},
            "accept_no_corporate_action_table": True,
        },
        "entry": {"grades": ["A"], "entry_statuses": ["CONFIRMED"]},
        "exit": {"exit_signals": ["EXIT", "ATR_STOP"], "max_holding_trading_days": None},
        "portfolio": {
            "initial_capital": capital,
            "max_positions": positions,
            "single_position_limit": limit,
            "reserve_cash_rate": 0,
            "sizing": "equal_weight",
            "allow_short": False,
            "allow_leverage": False,
        },
    }


def test_empty_signal_day_stays_in_cash(tmp_path: Path):
    db = tmp_path / "cash.sqlite"
    quiet = [("2024-06-03", 0, "HOLD", 0, None), ("2024-06-04", 0, "HOLD", 0, None), ("2024-06-05", 0, "HOLD", 0, None), ("2024-06-06", 0, "HOLD", 0, None)]
    _book(db, {"600001": quiet, "600002": quiet})
    result = run_execution(_portfolio(100000, 10, 0.10), db, tmp_path / "out", run_id="cash01")
    assert result.status == "completed"
    assert result.metrics["n_fills"] == 0
    assert result.metrics["final_equity"] == pytest.approx(100000)
    assert result.equity[-1]["positions_count"] == 0


def test_position_remains_when_exit_signal_does_not_fire(tmp_path: Path):
    db = tmp_path / "hold.sqlite"
    hold = [("2024-06-03", 1, "HOLD", 80, None), ("2024-06-04", 0, "HOLD", 40, None), ("2024-06-05", 0, "HOLD", 40, None), ("2024-06-06", 0, "HOLD", 40, None)]
    quiet = [("2024-06-03", 0, "HOLD", 0, None), ("2024-06-04", 0, "HOLD", 0, None), ("2024-06-05", 0, "HOLD", 0, None), ("2024-06-06", 0, "HOLD", 0, None)]
    _book(db, {"600001": hold, "600002": quiet})
    result = run_execution(_portfolio(100000, 10, 0.10), db, tmp_path / "hold-out", run_id="hold01")
    assert result.status == "completed"
    assert any(row["status"] == "FILLED" and row["side"] == "BUY" and row["code"] == "600001" for row in result.orders)
    assert not any(row["status"] == "FILLED" and row["side"] == "SELL" for row in result.orders)
    assert any(row["date"] == "2024-06-06" and row["code"] == "600001" and row["quantity"] > 0 for row in result.positions)


def test_trailing_stop_uses_the_previous_close_not_the_same_low(tmp_path: Path):
    db = tmp_path / "trail.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE daily_bars_raw (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE index_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
    conn.execute("CREATE TABLE security_status_asof (symbol TEXT, trade_date TEXT, board TEXT, st_status TEXT, days_listed INTEGER)")
    conn.execute("CREATE TABLE strategy_signals (symbol TEXT, trade_date TEXT, entry INTEGER, exit_signal TEXT, score REAL, stop_price REAL)")
    bars = {
        "2024-06-03": (10, 10.2, 9.8, 10),
        "2024-06-04": (10, 12.2, 9.5, 12),
        "2024-06-05": (12, 12.2, 10.5, 12),
        "2024-06-06": (12, 12.2, 11.5, 12),
    }
    signals = {
        "2024-06-03": (1, "HOLD", 80, 8),
        "2024-06-04": (0, "HOLD", 80, 11),
        "2024-06-05": (0, "HOLD", 80, 11),
        "2024-06-06": (0, "HOLD", 80, 11),
    }
    for date, prices in bars.items():
        conn.execute("INSERT INTO index_bars VALUES ('000001', ?, 1, 1, 1, 1, 1, 1)", (date,))
        conn.execute("INSERT INTO daily_bars_raw VALUES ('600001', ?, ?, ?, ?, ?, 10000, 100000)", (date, *prices))
        conn.execute("INSERT INTO security_status_asof VALUES ('600001', ?, 'SH_MAIN', 'NORMAL', 1000)", (date,))
        conn.execute("INSERT INTO strategy_signals VALUES ('600001', ?, ?, ?, ?, ?)", (date, *signals[date]))
    conn.commit()
    conn.close()
    config = _portfolio(100000, 10, 0.10)
    config["codes"] = ["600001"]
    result = run_execution(config, db, tmp_path / "trail-out", run_id="trail01")
    sells = [row for row in result.orders if row["status"] == "FILLED" and row["side"] == "SELL"]
    assert sells
    assert sells[0]["date"] == "2024-06-06"
    assert "ATR_STOP" in sells[0]["reason"]


def test_one_pool_of_cash_is_not_spent_twice(tmp_path: Path):
    db = tmp_path / "once.sqlite"
    first = [("2024-06-03", 1, "HOLD", 90, None), ("2024-06-04", 0, "HOLD", 0, None), ("2024-06-05", 0, "HOLD", 0, None), ("2024-06-06", 0, "HOLD", 0, None)]
    second = [("2024-06-03", 1, "HOLD", 10, None), ("2024-06-04", 0, "HOLD", 0, None), ("2024-06-05", 0, "HOLD", 0, None), ("2024-06-06", 0, "HOLD", 0, None)]
    _book(db, {"600001": first, "600002": second})
    result = run_execution(_portfolio(20000, 2, 1.0), db, tmp_path / "once-out", run_id="once01")
    filled = [row for row in result.orders if row["status"] == "FILLED" and row["side"] == "BUY"]
    assert len(filled) == 1
    assert filled[0]["code"] == "600001"
    spent = sum(row["quantity"] * row["price"] + row["commission"] for row in filled)
    assert spent <= 20000
    assert min(row["cash"] for row in result.equity) >= -1e-6
