"""V1.0 实验层。合成数据和阻断记录都不是策略收益。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

_LAB = Path(__file__).resolve().parents[1]
_BACKEND = _LAB.parent
sys.path.insert(0, str(_LAB))
sys.path.insert(0, str(_BACKEND))

from execution_loop import run_execution
from research_lab.lab.catalog import EXPERIMENTS, engine_overlay
from research_lab.lab.coverage import coverage_report
from research_lab.lab.data_checks import DataValidator
from research_lab.lab.evaluator import evaluate
from research_lab.lab.leaderboard import boards, compare, rank_candidates
from research_lab.lab.metrics import compute_metrics
from research_lab.lab.overfitting import probability_of_overfitting
from research_lab.lab.providers import DataBlocked, build_providers
from research_lab.lab.regimes import classify_regimes, performance_by_regime
from research_lab.lab.registry import Registry
from research_lab.lab.runner import run_batch, run_experiment
from research_lab.lab.strategy import Strategy
from research_lab.lab.suggest import propose
from research_lab.lab.walk_forward import split_walk_forward
from research_lab.trading_rules_provider import RuleError, limit_pct, rule_schedule, stamp_rule
from test_closed_loop import _config, build_db


def _weekdays(start: date, end: date) -> list[str]:
    cursor = start
    values = []
    while cursor <= end:
        if cursor.weekday() < 5:
            values.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return values


def _ready(**overrides):
    payload = {
        "oos": True,
        "oos_return": 0.12,
        "evidence_class": "not_strategy_evidence",
        "price_basis": "synthetic",
        "lookahead_checked": True,
        "lookahead_findings": [],
        "metrics": {
            "max_drawdown": -0.08,
            "calmar": 1.5,
            "profit_factor": 1.4,
            "trade_count": 120,
            "top_trade_profit_share": 0.2,
            "top_year_profit_share": 0.4,
        },
        "cost_stress": {"standard": 0.05, "slippage_1_5x": 0.04, "slippage_2x": 0.03, "adverse_open": 0.02},
        "parameter_results": {"18": 0.02, "19": 0.03, "20": 0.04, "21": 0.03, "22": 0.02},
        "regimes": {key: {"cagr": 0.05} for key in ("bull", "bear", "range", "high_vol", "low_vol")},
    }
    payload.update(overrides)
    return payload


def _bar_row():
    return {
        "symbol": "600000",
        "trade_date": "2024-06-03",
        "open": 10.0,
        "high": 11.0,
        "low": 9.0,
        "close": 10.5,
        "volume": 1000,
        "amount": 10500,
        "adj_factor": 1,
        "list_date": "2010-01-01",
        "delist_date": None,
        "industry_effective_date": "2020-01-01",
        "disclosure_date": "2024-04-30",
        "asof_date": "2024-06-03",
    }


def test_followups_add_one_condition_each():
    base = EXPERIMENTS["E01"]
    assert list(EXPERIMENTS) == [f"E{index:02d}" for index in range(1, 13)]
    assert engine_overlay(base)["require_flags"] == []
    for experiment_id, spec in EXPERIMENTS.items():
        if experiment_id == "E01":
            assert spec["delta"] is None
            continue
        kind, name = spec["delta"].split(":")
        assert spec["parent_id"] == "E01"
        if kind == "entry":
            assert spec["entry_flags"] == base["entry_flags"] + [name]
            assert spec["exit_flags"] == base["exit_flags"]
            assert spec["holding_mode"] == base["holding_mode"]
        elif kind == "exit":
            assert spec["exit_flags"] == base["exit_flags"] + [name]
            assert spec["entry_flags"] == base["entry_flags"]
            assert spec["holding_mode"] == base["holding_mode"]
        else:
            assert kind == "holding"
            assert spec["holding_mode"] == name
            assert spec["entry_flags"] == base["entry_flags"]
            assert spec["exit_flags"] == base["exit_flags"]
    assert engine_overlay(EXPERIMENTS["E02"])["require_flags"] == ["market_not_weak"]


def test_missing_feature_does_not_become_a_buy():
    strategy = Strategy(EXPERIMENTS["E02"])
    assert strategy.generate_signals({"row": {"trend_confirmation": True}})["action"] == "BLOCKED"
    assert strategy.generate_signals({"row": {"trend_confirmation": True, "market_not_weak": False}})["action"] == "FLAT"
    assert strategy.generate_signals({"row": {"trend_confirmation": True, "market_not_weak": True}})["action"] == "BUY"
    sizing = strategy.calculate_position_size({"portfolio": {}})
    assert sizing["status"] == "blocked"
    assert "initial_capital" in sizing["missing"]
    assert strategy.define_universe({})["status"] == "blocked"


def test_metrics_use_equity_not_summed_trades():
    start = date(2020, 1, 1)
    equity = []
    for index in range(245):
        equity.append({
            "date": (start + timedelta(days=index)).isoformat(),
            "total_equity": 100 if index == 0 else 100 + 100 * index / 244,
            "market_value": 0,
        })
    trades = [
        {"date": "2020-01-02", "code": "600000", "side": "BUY", "quantity": 100, "amount": 1000, "commission": 5, "stamp_tax": 0},
        {"date": "2020-02-02", "code": "600000", "side": "SELL", "quantity": 100, "amount": 900, "commission": 5, "stamp_tax": 1},
    ]
    metrics = compute_metrics(equity, trades)
    assert metrics["cagr"] == pytest.approx(1.0)
    assert metrics["expectancy"] < 0
    assert metrics["trade_count"] == 1


def test_grade_cannot_promote_incomplete_or_synthetic_results():
    ready = evaluate(_ready())
    assert ready["grade"] == "A"
    assert ready["candidate"] is False
    promoted = evaluate(_ready(evidence_class="formal_market", price_basis="raw"))
    assert promoted["candidate"] is True
    assert evaluate(_ready(oos=False))["grade"] == "C"
    assert evaluate(_ready(oos_return=-0.02))["grade"] == "D"
    short = _ready()
    short["metrics"] = dict(short["metrics"], trade_count=10)
    judged = evaluate(short)
    assert judged["grade"] == "B"
    assert judged["sample_insufficient"] is True
    cliff = _ready(parameter_results={"18": -0.1, "19": -0.1, "20": 0.4, "21": -0.1, "22": -0.1})
    assert evaluate(cliff)["grade"] == "D"


def test_walk_forward_keeps_a_sealed_tail_and_rejects_short_history():
    short = split_walk_forward(["2024-06-04", "2024-06-03"])
    assert short["status"] == "insufficient"
    assert short["windows"] == []
    folded = split_walk_forward(_weekdays(date(2016, 1, 4), date(2023, 6, 30)))
    assert folded["status"] == "ok", folded["reason"] if "reason" in folded else folded["status"]
    assert folded["windows"]
    sealed = set(folded["sealed"])
    for window in folded["windows"]:
        used = []
        for name in ("train", "validate", "test"):
            segment = window["segments"][name]
            assert segment == sorted(segment)
            assert len(segment) >= 60
            used.extend(segment)
        assert len(used) == len(set(used))
        assert not (set(used) & sealed)
        ordered = _weekdays(date(2016, 1, 4), date(2023, 6, 30))
        train_at = ordered.index(window["segments"]["train"][-1])
        validate_at = ordered.index(window["segments"]["validate"][0])
        assert validate_at - train_at > 5


def test_pbo_flags_a_split_that_reverses_and_not_a_tie():
    reversing = [[1.0, -1.0] if index < 20 else [-1.0, 1.0] for index in range(40)]
    assert probability_of_overfitting(reversing, slices=2)["pbo"] == 1
    assert probability_of_overfitting([[1.0, 1.0] for _ in range(40)], slices=2)["pbo"] == 0
    assert probability_of_overfitting([[1.0, 2.0]], slices=8)["pbo"] is None


def test_regime_label_does_not_use_later_returns():
    values = [0.0] * 119 + [0.003] * 120
    labels = classify_regimes([(f"2020-{index:04d}", value) for index, value in enumerate(values)])["labels"]
    assert labels[119]["trend"] != "bull"
    assert labels[-1]["trend"] == "bull"
    grouped = performance_by_regime(["2020-0000"], [0.1], [{"date": "2020-0000", "trend": None, "volatility": None}])
    assert grouped["regimes"]["bull"]["cagr"] is None


def test_data_checks_reject_bad_bars_and_do_not_pass_without_a_calendar():
    validator = DataValidator()
    passed = validator.validate([_bar_row()], calendar=["2024-06-03"], expected_end="2024-06-03")
    assert passed["ok"] is True
    broken = dict(_bar_row(), high=8)
    assert validator.validate([broken], calendar=["2024-06-03"], expected_end="2024-06-03")["ok"] is False
    assert validator.validate([_bar_row(), _bar_row()], calendar=["2024-06-03"], expected_end="2024-06-03")["ok"] is False
    assert validator.validate([_bar_row()], calendar=None, expected_end="2024-06-03")["ok"] is False


def test_providers_do_not_invent_a_calendar():
    providers = build_providers({"reasons": ["停牌区间没有数据行"], "formal_allowed": False})
    with pytest.raises(DataBlocked) as caught:
        providers["calendar"].sessions("2020-01-01", "2020-12-31")
    assert "2020-01-06" not in str(caught.value)


def test_2026_rules_are_dated_and_not_applied():
    schedule = rule_schedule()
    sse = next(item for item in schedule["exchange_rules"] if "SSE" in item["venues"])
    szse = next(item for item in schedule["exchange_rules"] if "SZSE" in item["venues"])
    assert sse["effective_date"] == "2026-07-06"
    assert szse["effective_date"] == "2026-07-06"
    assert sse["status"] == "not_applied"
    assert szse["status"] == "not_applied"
    assert sse["document"] == "上证发〔2026〕41号"
    assert schedule["price_limits"]["status"] == "not_applied"
    with pytest.raises(RuleError) as caught:
        limit_pct("SH_MAIN", "NORMAL", 1000, "formal", {})
    assert "2026-07-06" in str(caught.value)
    assert stamp_rule("2024-06-04").rate == 0.0005


def test_live_coverage_stays_closed():
    report = coverage_report()
    assert report["formal_allowed"] is False
    assert report["reasons"]


def test_registry_keeps_old_metrics_and_suggestion_has_no_return(tmp_path: Path):
    registry = Registry(tmp_path / "registry.sqlite")
    registry.ensure_suite()
    registry.insert_run({
        "run_id": "E01_fixture",
        "experiment_id": "E01",
        "code_version": "test",
        "config_hash": "test",
        "data_version": "test",
        "started_at": "2026-11-08T00:00:00+08:00",
        "finished_at": "2026-11-08T00:00:01+08:00",
        "run_status": "completed",
        "error_message": None,
        "result_class": "diagnostic_not_official_fills",
    })
    registry.save_metrics("E01_fixture", {"grade": "D", "primary_failure": "oos_return", "candidate": False, "oos_return": 0.08})
    before = registry.get_metrics("E01_fixture")
    with pytest.raises(RuntimeError):
        registry.save_metrics("E01_fixture", {"grade": "A", "oos_return": 0.99})
    created = propose(registry, "E01_fixture")
    assert created["created"] is True
    assert created["experiment"]["experiment_id"] == "H013"
    assert "0.08" not in json.dumps(created, ensure_ascii=False)
    assert created["experiment"]["pending_condition"] is None
    assert registry.get_metrics("E01_fixture") == before
    blocked = run_experiment("H013", registry, tmp_path / "results", coverage={"formal_allowed": True, "data_version": "test", "reasons": []})
    assert blocked["run_status"] == "blocked"
    assert "单一新增条件" in blocked["error_message"]
    assert propose(registry, blocked["run_id"])["created"] is False


def test_formal_gate_does_not_fill_qfq_or_unverified_rules(tmp_path: Path):
    registry = Registry(tmp_path / "registry.sqlite")
    opened = {"formal_allowed": True, "reasons": [], "data_version": "forced"}
    qfq = tmp_path / "qfq.sqlite"
    build_db(qfq, qfq_only=True)
    refused = run_experiment("E01", registry, tmp_path / "qfq-out", coverage=opened, sqlite_path=qfq)
    assert refused["run_status"] == "blocked"
    assert "前复权" in refused["error_message"]
    report = (tmp_path / "qfq-out" / refused["run_id"] / "report.md").read_text(encoding="utf-8")
    assert "样本外年化收益：无" in report
    raw = tmp_path / "raw.sqlite"
    build_db(raw)
    still = run_experiment("E01", registry, tmp_path / "raw-out", coverage=opened, sqlite_path=raw)
    assert still["run_status"] == "blocked"
    assert "未核验" in still["error_message"]


def test_batch_creates_distinct_blocked_runs(tmp_path: Path):
    registry = Registry(tmp_path / "registry.sqlite")
    outcomes = run_batch(registry, tmp_path / "batch")
    assert [item["experiment_id"] for item in outcomes] == [f"E{index:02d}" for index in range(1, 13)]
    assert len({item["run_id"] for item in outcomes}) == 12
    assert all(item["run_status"] == "blocked" for item in outcomes)
    for item in outcomes:
        manifest = json.loads((tmp_path / "batch" / item["run_id"] / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["metrics"] is None
        assert manifest["result_class"] == "blocked_not_a_return"


def test_leaderboard_ignores_non_candidates_and_compare_does_not_sum_returns():
    rows = [
        {"candidate": False, "calmar": 9, "oos_cagr": 9, "max_drawdown": -0.01, "sharpe": 9, "profit_factor": 9, "score": 9},
        {"candidate": True, "calmar": 1.2, "oos_cagr": 0.1, "max_drawdown": -0.1, "sharpe": 1, "profit_factor": 1.3, "score": 2, "daily_returns": [0.01] * 20},
        {"candidate": True, "calmar": 2.0, "oos_cagr": 0.2, "max_drawdown": -0.05, "sharpe": 1.4, "profit_factor": 1.6, "score": 3, "daily_returns": [0.02] * 20},
    ]
    assert boards(rows)["excluded"] == 1
    assert [item["calmar"] for item in rank_candidates(rows, "calmar")] == [2.0, 1.2]
    compared = compare(rows[1:])
    assert compared["combined_return"] is None
    assert compared["correlation"] == pytest.approx(1)
    assert compare(rows[:2])["correlation"] is None


def test_cli_coverage_and_single_run_do_not_print_a_return(tmp_path: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_BACKEND)
    coverage = subprocess.run(
        [sys.executable, "-m", "research_lab.lab.cli", "data", "coverage"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert coverage.returncode == 0, coverage.stderr
    assert json.loads(coverage.stdout)["formal_allowed"] is False
    registry = tmp_path / "registry.sqlite"
    results = tmp_path / "results"
    run = subprocess.run(
        [sys.executable, "-m", "research_lab.lab.cli", "--registry", str(registry), "--results", str(results), "experiment", "run", "--id", "E01"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert run.returncode == 2, run.stderr
    body = json.loads(run.stdout)
    assert body["run_status"] == "blocked"
    text = (results / body["run_id"] / "report.md").read_text(encoding="utf-8")
    assert "样本外年化收益：无" in text
    assert "0.153" not in text


def _set_flags(path: Path, updater) -> None:
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE v318_feature_inputs ADD COLUMN flags_json TEXT")
    updater(conn)
    conn.commit()
    conn.close()


def test_required_flag_blocks_and_exit_flag_uses_the_same_engine(tmp_path: Path):
    missing = tmp_path / "missing.sqlite"
    build_db(missing)
    _set_flags(missing, lambda conn: None)
    cfg = _config(missing, tmp_path / "missing-out")
    cfg["entry"]["require_flags"] = ["market_not_weak"]
    result = run_execution(cfg, missing, tmp_path / "missing-out", run_id="missingflag")
    assert not any(row["status"] == "FILLED" and row["side"] == "BUY" for row in result.orders)
    assert any(row["action"] == "BLOCKED" and str(row["reason"]).startswith("feature_missing") for row in result.signals)

    flagged = tmp_path / "flagged.sqlite"
    build_db(flagged)
    def update(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE v318_feature_inputs SET flags_json=?", (json.dumps({"market_not_weak": False, "atr_stop": False, "trend_intact": True}),))
        conn.execute(
            "UPDATE v318_feature_inputs SET flags_json=? WHERE symbol='600001'",
            (json.dumps({"market_not_weak": True, "atr_stop": False, "trend_intact": True}),),
        )
    _set_flags(flagged, update)
    buy_cfg = _config(flagged, tmp_path / "buy-out")
    buy_cfg["entry"]["require_flags"] = ["market_not_weak"]
    bought = run_execution(buy_cfg, flagged, tmp_path / "buy-out", run_id="oneflag")
    filled = [row for row in bought.orders if row["status"] == "FILLED" and row["side"] == "BUY"]
    assert [row["code"] for row in filled] == ["600001"]

    atr = tmp_path / "atr.sqlite"
    build_db(atr)
    def arm(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE v318_feature_inputs SET flags_json=?", (json.dumps({"atr_stop": False}),))
        conn.execute(
            "UPDATE v318_feature_inputs SET flags_json=? WHERE symbol='600001' AND trade_date='2024-06-05'",
            (json.dumps({"atr_stop": True}),),
        )
    _set_flags(atr, arm)
    atr_cfg = _config(atr, tmp_path / "atr-out")
    atr_cfg["exit"]["exit_flags"] = ["atr_stop"]
    atr_cfg["exit"]["max_holding_trading_days"] = 99
    atr_result = run_execution(atr_cfg, atr, tmp_path / "atr-out", run_id="atrstop")
    assert any(row["code"] == "600001" and row["side"] == "SELL" and "exit_flag:atr_stop" in row["reason"] for row in atr_result.orders)

    held = tmp_path / "held.sqlite"
    build_db(held)
    _set_flags(held, lambda conn: conn.execute("UPDATE v318_feature_inputs SET flags_json=?", (json.dumps({"trend_intact": True}),)))
    hold_cfg = _config(held, tmp_path / "held-out")
    hold_cfg["exit"]["holding_mode"] = "while_trend"
    hold_cfg["exit"]["max_holding_trading_days"] = 1
    hold_result = run_execution(hold_cfg, held, tmp_path / "held-out", run_id="hold")
    assert not any("max_holding" in str(row["reason"]) for row in hold_result.orders)
    assert any(row["date"] == "2024-06-11" and row["code"] == "600001" for row in hold_result.positions)
