"""V2 实验结果库。新版本另存，不覆盖已完成实验。"""
from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from .paths import RESULTS_DIR

FACTORY_DIR = RESULTS_DIR / "v2"
FACTORY_DB = FACTORY_DIR / "factory.sqlite"
TRADE_DIR = FACTORY_DIR / "trades"
PAUSE_FILE = FACTORY_DIR / "PAUSE"


def connect() -> sqlite3.Connection:
    FACTORY_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(FACTORY_DB)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def initialize() -> None:
    conn = connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS strategy_definitions (
                strategy_id TEXT PRIMARY KEY,
                strategy_hash TEXT UNIQUE,
                version INTEGER,
                asset TEXT,
                conditions TEXT,
                exit_name TEXT,
                origin TEXT,
                parent_id TEXT,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS strategy_experiments (
                experiment_id TEXT PRIMARY KEY,
                strategy_id TEXT,
                job_id TEXT,
                status TEXT,
                reason TEXT,
                train_count INTEGER,
                train_avg REAL,
                train_win REAL,
                train_pf REAL,
                validate_count INTEGER,
                validate_avg REAL,
                test_count INTEGER,
                test_avg REAL,
                test_win REAL,
                worst_return REAL,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS strategy_validation (
                experiment_id TEXT PRIMARY KEY,
                status TEXT,
                dsr REAL,
                n_trials INTEGER,
                message TEXT
            );
            CREATE TABLE IF NOT EXISTS strategy_lineage (
                child_id TEXT,
                parent_id TEXT,
                change_note TEXT,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS strategy_knowledge (
                knowledge_id TEXT PRIMARY KEY,
                knowledge_type TEXT,
                strategy_id TEXT,
                version INTEGER,
                hypothesis TEXT,
                stats_json TEXT,
                created_at TEXT
            );
            CREATE TABLE IF NOT EXISTS research_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT,
                budget INTEGER,
                done INTEGER,
                failed INTEGER,
                checkpoint INTEGER,
                updated_at TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def save_definition(spec: Dict[str, Any], version: int = 1) -> str:
    initialize()
    conn = connect()
    try:
        found = conn.execute("SELECT strategy_id FROM strategy_definitions WHERE strategy_hash = ?", (spec["hash"],)).fetchone()
        if found:
            return str(found[0])
        conn.execute(
            "INSERT INTO strategy_definitions (strategy_id, strategy_hash, version, asset, conditions, exit_name, origin, parent_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                spec["strategy_id"],
                spec["hash"],
                version,
                spec.get("asset") or "stock",
                json.dumps(spec["conditions"], ensure_ascii=False),
                spec["exit"],
                spec.get("origin") or "random",
                spec.get("parent_id"),
                now(),
            ),
        )
        if spec.get("parent_id"):
            conn.execute(
                "INSERT INTO strategy_lineage (child_id, parent_id, change_note, created_at) VALUES (?,?,?,?)",
                (spec["strategy_id"], spec.get("parent_id"), spec.get("origin") or "", now()),
            )
        conn.commit()
        return spec["strategy_id"]
    finally:
        conn.close()


def existing_hashes() -> set:
    if not FACTORY_DB.is_file():
        return set()
    conn = connect()
    try:
        return {str(row[0]) for row in conn.execute("SELECT strategy_hash FROM strategy_definitions")}
    finally:
        conn.close()


def save_experiment(row: Dict[str, Any], trades: Optional[list] = None) -> None:
    initialize()
    conn = connect()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO strategy_experiments (
                experiment_id, strategy_id, job_id, status, reason, train_count, train_avg, train_win, train_pf,
                validate_count, validate_avg, test_count, test_avg, test_win, worst_return, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["experiment_id"],
                row["strategy_id"],
                row.get("job_id"),
                row.get("status"),
                row.get("reason"),
                row.get("train_count"),
                row.get("train_avg"),
                row.get("train_win"),
                row.get("train_pf"),
                row.get("validate_count"),
                row.get("validate_avg"),
                row.get("test_count"),
                row.get("test_avg"),
                row.get("test_win"),
                row.get("worst_return"),
                now(),
            ),
        )
        if row.get("validation"):
            item = row["validation"]
            conn.execute(
                "INSERT OR REPLACE INTO strategy_validation (experiment_id, status, dsr, n_trials, message) VALUES (?,?,?,?,?)",
                (row["experiment_id"], item.get("status"), item.get("dsr"), item.get("n_trials"), item.get("message")),
            )
        conn.commit()
    finally:
        conn.close()
    if trades is not None:
        TRADE_DIR.mkdir(parents=True, exist_ok=True)
        (TRADE_DIR / f"{row['strategy_id']}.json").write_text(json.dumps(trades, ensure_ascii=False), encoding="utf-8")


def save_knowledge(knowledge_id: str, knowledge_type: str, strategy_id: str, version: int, hypothesis: str, stats: Dict[str, Any]) -> None:
    initialize()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO strategy_knowledge (knowledge_id, knowledge_type, strategy_id, version, hypothesis, stats_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (knowledge_id, knowledge_type, strategy_id, version, hypothesis, json.dumps(stats, ensure_ascii=False), now()),
        )
        conn.commit()
    finally:
        conn.close()


def upsert_job(job_id: str, status: str, budget: int, done: int, failed: int, checkpoint: int) -> None:
    initialize()
    conn = connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO research_jobs (job_id, status, budget, done, failed, checkpoint, updated_at) VALUES (?,?,?,?,?,?,?)",
            (job_id, status, budget, done, failed, checkpoint, now()),
        )
        conn.commit()
    finally:
        conn.close()


def read_job(job_id: str) -> Optional[Dict[str, Any]]:
    if not FACTORY_DB.is_file():
        return None
    conn = connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return None if row is None else dict(row)
    finally:
        conn.close()


def completed_ids(job_id: str) -> set:
    if not FACTORY_DB.is_file():
        return set()
    conn = connect()
    try:
        return {str(row[0]) for row in conn.execute("SELECT strategy_id FROM strategy_experiments WHERE job_id = ?", (job_id,))}
    finally:
        conn.close()


def load_experiments(job_id: Optional[str] = None) -> list:
    if not FACTORY_DB.is_file():
        return []
    conn = connect()
    conn.row_factory = sqlite3.Row
    try:
        if job_id:
            rows = conn.execute("SELECT * FROM strategy_experiments WHERE job_id = ?", (job_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM strategy_experiments").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def backup(target: Path) -> str:
    initialize()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(FACTORY_DB, target)
    return str(target)
