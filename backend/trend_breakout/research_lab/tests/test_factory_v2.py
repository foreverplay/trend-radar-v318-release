"""V2 策略工厂：定义去重、时间隔离、暂停后续跑。"""
from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_lab.lab import factory_run, factory_store
from research_lab.lab.factory_dsl import generate_specs, strategy_hash, strategy_id
from research_lab.lab.factory_stats import deflated_sharpe, split_trades
from research_lab.lab.optimizer_lite import ENTRY_TEXT


def _dates(count: int) -> list:
    found = []
    cursor = date(2024, 1, 2)
    while len(found) < count:
        if cursor.weekday() < 5:
            found.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return found


def _book(count: int = 12) -> dict:
    dates = _dates(count)
    price = [10.0 + index * 0.05 for index in range(count)]
    entries = {name: [False] * count for name in ENTRY_TEXT}
    entries["B01"] = [True] * count
    entries["B12"] = [False] * count
    return {
        "dates": dates,
        "board": "SH_MAIN",
        "open": price,
        "high": [item + 0.1 for item in price],
        "low": [item - 0.1 for item in price],
        "close": price,
        "volume": [1_000_000] * count,
        "prev_close": [9.9] + price[:-1],
        "ma20": [9.0] * count,
        "ma60": [8.0] * count,
        "atr": [0.2] * count,
        "vol_ratio": [1.0] * count,
        "days_listed": list(range(100, 100 + count)),
        "grade": [None] * count,
        "rs20": [None] * count,
        "rs60": [None] * count,
        "rs60_rank": [None] * count,
        "eligible": [False] * count,
        "aplus": [False] * count,
        "entries": entries,
        "market_above_ma60": [False] * count,
    }


def _isolate(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    for module in (factory_store, factory_run):
        monkeypatch.setattr(module, "FACTORY_DIR", folder)
        monkeypatch.setattr(module, "PAUSE_FILE", folder / "PAUSE")
    monkeypatch.setattr(factory_store, "FACTORY_DB", folder / "factory.sqlite")
    monkeypatch.setattr(factory_store, "TRADE_DIR", folder / "trades")


def test_generator_makes_at_least_1000_unique_definitions():
    specs = generate_specs(1000)
    assert len(specs) == 1000
    assert len({item["hash"] for item in specs}) == 1000
    assert strategy_id(strategy_hash(["B01"], "hold_5")) == strategy_id(strategy_hash(["B01"], "hold_5"))


def test_later_year_trades_are_not_training_samples():
    parts = split_trades([
        {"signal_date": "2024-06-01", "net_return": 0.01},
        {"signal_date": "2025-03-01", "net_return": 0.02},
        {"signal_date": "2026-02-01", "net_return": -0.03},
    ])
    assert [item["signal_date"] for item in parts["train"]] == ["2024-06-01"]
    assert parts["test"][0]["signal_date"] == "2026-02-01"
    assert deflated_sharpe([0.01, 0.02, -0.01, 0.03, 0.0, 0.01, -0.02, 0.04], 10) is not None


def test_pause_keeps_a_checkpoint_and_resume_finishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(factory_run, "run_etf_sample", lambda limit=20: {"rows": [], "rule": "测试不跑 ETF"})
    prepared = {"symbols": {"000001": _book()}, "market_above_ma60": []}
    (tmp_path / "PAUSE").write_text("pause\n", encoding="utf-8")
    paused = factory_run.run_job(2, job_id="unit", prepared=prepared)
    assert paused["status"] == "paused"
    (tmp_path / "PAUSE").unlink()
    finished = factory_run.run_job(2, job_id="unit", prepared=prepared)
    assert finished["experiments"] >= 1
    assert (tmp_path / "factory.sqlite").is_file()
    copied = factory_store.backup(tmp_path / "backup.sqlite")
    assert Path(copied).is_file()
