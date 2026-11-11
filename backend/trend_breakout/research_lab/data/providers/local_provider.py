"""只读检查本机行情。daily_bars 没有口径列时保持未证明，不升格成 RAW。"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Optional

from .base import failed


def repo_root() -> Path:
    return Path(__file__).resolve().parents[5]


def longtou_db() -> Path:
    raw = os.environ.get("RESEARCH_SQLITE_PATH") or os.environ.get("MARKET_DB_PATH")
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = repo_root() / path
        return path
    return repo_root().parent / "longtou-web" / "backend" / "data" / "longtou.sqlite3"


def bfq_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "dividend_v319" / "data" / "bfq_daily"


class LocalProvider:
    name = "Local"

    def status(self) -> Dict[str, Any]:
        path = longtou_db()
        if not path.is_file():
            return failed(self.name, "已有数据", "没有找到本地行情库")
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            return failed(self.name, "已有数据", type(exc).__name__)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            daily = _span(conn, "daily_bars") if "daily_bars" in tables else None
            qfq = _span(conn, "daily_bars_qfq") if "daily_bars_qfq" in tables else None
            index = _span(conn, "index_bars") if "index_bars" in tables else None
        finally:
            conn.close()
        bfq = bfq_dir()
        bfq_files = list(bfq.glob("*.parquet")) if bfq.is_dir() else []
        return {
            "name": self.name,
            "ok": True,
            "purpose": "已有数据",
            "error": None,
            "fields": ["open", "high", "low", "close", "volume", "amount"],
            "coverage": {
                "daily_bars": daily,
                "daily_bars_qfq": qfq,
                "index_bars": index,
                "bfq_parquet_files": len(bfq_files),
            },
            "updated_at": daily["max"] if daily else None,
            "price_basis": {
                "daily_bars": "UNKNOWN",
                "daily_bars_qfq": "QFQ",
                "bfq_parquet": "待用成交额核对后才能标成 RAW",
            },
            "modes": {
                "SCREENING": False,
                "EXPLORATORY": False,
                "FORMAL": False,
            },
            "note": "daily_bars 没有复权标记，不能当成交价。前复权表不能下单。不复权文件要逐个核对成交额后才能进入探索回测。",
        }


def _span(conn: sqlite3.Connection, table: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(f'SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trade_date), MAX(trade_date) FROM "{table}"').fetchone()
    if row is None or not row[0]:
        return None
    return {"rows": int(row[0]), "symbols": int(row[1]), "min": row[2], "max": row[3]}
