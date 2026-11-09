"""实验登记。已有指标不能被后一次运行覆盖。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .catalog import EXPERIMENTS, STRATEGIES


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


class Registry:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS strategies (
                    strategy_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    strategy_type TEXT NOT NULL,
                    description TEXT NOT NULL,
                    version TEXT NOT NULL,
                    current_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    strategy_id TEXT NOT NULL,
                    hypothesis TEXT NOT NULL,
                    experiment_config TEXT NOT NULL,
                    parameter_space TEXT NOT NULL,
                    dataset_version TEXT NOT NULL,
                    date_range TEXT,
                    validation_method TEXT NOT NULL,
                    execution_config TEXT NOT NULL,
                    experiment_status TEXT NOT NULL,
                    parent_id TEXT,
                    delta TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    code_version TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    data_version TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    run_status TEXT NOT NULL,
                    error_message TEXT,
                    result_class TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS backtest_metrics (
                    run_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_versions (
                    version_id TEXT PRIMARY KEY,
                    strategy_id TEXT NOT NULL,
                    code_version TEXT NOT NULL,
                    parameter_version TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
        self._ready = True

    def ensure_suite(self) -> None:
        if not self._ready:
            self.initialize()
        now = _now()
        with self._connect() as conn:
            for item in STRATEGIES:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO strategies (
                        strategy_id, name, strategy_type, description, version,
                        current_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'research', ?, ?)
                    """,
                    (item["strategy_id"], item["name"], item["strategy_type"], item["description"], item["version"], now, now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO strategy_versions (
                        version_id, strategy_id, code_version, parameter_version, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (f"{item['strategy_id']}:{item['version']}", item["strategy_id"], item["version"], item["version"], now),
                )
            for spec in EXPERIMENTS.values():
                self._insert_experiment(conn, spec, now, ignore=True)

    def insert_experiment(self, spec: Dict[str, Any]) -> None:
        if not self._ready:
            self.initialize()
        if self.get_experiment(spec["experiment_id"]):
            raise RuntimeError(f"实验编号已存在: {spec['experiment_id']}")
        with self._connect() as conn:
            self._insert_experiment(conn, spec, _now(), ignore=False)

    def _insert_experiment(self, conn: sqlite3.Connection, spec: Dict[str, Any], now: str, ignore: bool) -> None:
        verb = "INSERT OR IGNORE" if ignore else "INSERT"
        conn.execute(
            f"""
            {verb} INTO experiments (
                experiment_id, strategy_id, hypothesis, experiment_config, parameter_space,
                dataset_version, date_range, validation_method, execution_config,
                experiment_status, parent_id, delta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spec["experiment_id"],
                spec["strategy_id"],
                spec["hypothesis"],
                _dump(spec),
                _dump(spec.get("parameter_space") or {}),
                spec.get("dataset_version") or "unversioned",
                spec.get("date_range"),
                (spec.get("validation") or {}).get("method") or spec.get("validation_method") or "walk_forward",
                _dump(spec.get("execution") or {}),
                spec.get("status") or "research",
                spec.get("parent_id"),
                spec.get("delta"),
                now,
            ),
        )

    def insert_run(self, row: Dict[str, Any]) -> None:
        if not self._ready:
            self.initialize()
        if self.get_run(row["run_id"]):
            raise RuntimeError(f"run_id 已存在，拒绝覆盖: {row['run_id']}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, experiment_id, code_version, config_hash, data_version,
                    started_at, finished_at, run_status, error_message, result_class
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["run_id"], row["experiment_id"], row["code_version"], row["config_hash"],
                    row["data_version"], row["started_at"], row["finished_at"], row["run_status"],
                    row.get("error_message"), row["result_class"],
                ),
            )

    def save_metrics(self, run_id: str, payload: Dict[str, Any]) -> None:
        if self.get_metrics(run_id) is not None:
            raise RuntimeError(f"不能覆盖已有实验指标: {run_id}")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO backtest_metrics (run_id, payload, created_at) VALUES (?, ?, ?)",
                (run_id, _dump(payload), _now()),
            )

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        if not self.path.exists():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_metrics(self, run_id: str) -> Optional[Dict[str, Any]]:
        if not self.path.exists():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM backtest_metrics WHERE run_id = ?", (run_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def get_experiment(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        if not self.path.exists():
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()
        return dict(row) if row else None

    def list_experiment_ids(self) -> List[str]:
        if not self.path.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute("SELECT experiment_id FROM experiments ORDER BY experiment_id").fetchall()
        return [row["experiment_id"] for row in rows]

    def list_runs(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY started_at, run_id").fetchall()
        return [dict(row) for row in rows]
