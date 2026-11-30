"""策略实时观察与买卖计划：收盘扫描、信号持久化、模拟持仓与用户手动持仓分离。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..trading_rules_provider import commission, min_buy_lot
from .factory_universe import eligible_stock
from .daily_universe import _board
from .market_store import STORE_PATH
from .optimizer_lite import (
    ASSUMPTIONS,
    CAPITAL,
    ENTRY_TEXT,
    exit_text,
    HOLD_DAYS,
    _buy_fill,
    _sell_fill,
)
from ..data.providers.local_provider import longtou_db
from .v14_engine import (
    ATOM_TEXT,
    STOCK_DIR,
    V14_DIR,
    _names,
    normalize_conditions,
    rule_text,
    show as v14_show,
)

LIVE_DB_NAME = "strategy_live.sqlite"
STATUSES = (
    "WATCH",
    "PRE_ALERT",
    "TRIGGERED",
    "BUY_PENDING",
    "HOLDING",
    "EXIT_PENDING",
    "SKIPPED",
    "CLOSED",
)
BOARD_BUCKETS = (
    "watch",
    "pre_alert",
    "triggered",
    "buy_pending",
    "holding",
    "exit_pending",
    "skipped",
)


def _live_db_path() -> "Path":
    from pathlib import Path

    from .v14_engine import V14_DIR

    return V14_DIR / LIVE_DB_NAME


def _utc_now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _conn() -> sqlite3.Connection:
    path = _live_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS strategy_live_config (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS strategy_signals (
            signal_id TEXT PRIMARY KEY,
            strategy_id TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            symbol TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            status TEXT NOT NULL,
            signal_snapshot TEXT,
            planned_entry_price REAL,
            max_buy_price REAL,
            actual_entry_price REAL,
            actual_entry_date TEXT,
            planned_exit_date TEXT,
            actual_exit_price REAL,
            actual_exit_date TEXT,
            skip_reason TEXT,
            data_version TEXT,
            holding_sessions INTEGER,
            quantity INTEGER,
            simulation INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            UNIQUE(strategy_id, strategy_hash, symbol, signal_date)
        );
        CREATE TABLE IF NOT EXISTS manual_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id TEXT,
            strategy_id TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            symbol TEXT NOT NULL,
            buy_date TEXT NOT NULL,
            buy_price REAL NOT NULL,
            quantity INTEGER NOT NULL,
            amount REAL,
            note TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_signals_strategy ON strategy_signals(strategy_id, strategy_hash, status);
        CREATE TABLE IF NOT EXISTS strategy_watch (
            strategy_id TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT,
            trade_date TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            PRIMARY KEY (strategy_id, strategy_hash, symbol)
        );
        CREATE TABLE IF NOT EXISTS strategy_scan_meta (
            strategy_id TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            as_of TEXT,
            coverage TEXT,
            scanned_at TEXT,
            triggered_new INTEGER,
            PRIMARY KEY (strategy_id, strategy_hash)
        );
        CREATE TABLE IF NOT EXISTS live_quotes (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            price REAL,
            open REAL,
            high REAL,
            low REAL,
            preclose REAL,
            volume_shares REAL,
            amount REAL,
            quote_time TEXT,
            source TEXT,
            fetched_at TEXT
        );
        CREATE TABLE IF NOT EXISTS strategy_pre_alert (
            strategy_id TEXT NOT NULL,
            strategy_hash TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT,
            trade_date TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (strategy_id, strategy_hash, symbol)
        );
        """
    )
    conn.commit()


def rule_hash(spec: Dict[str, Any]) -> str:
    payload = {
        "conditions": normalize_conditions(spec.get("conditions") or []),
        "exit": spec.get("exit"),
        "entry_atoms": sorted(ENTRY_TEXT.keys()),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def strategy_meta(record: Dict[str, Any]) -> Dict[str, Any]:
    spec = record.get("spec") or {}
    conditions = normalize_conditions(spec.get("conditions") or [])
    return {
        "strategy_id": record.get("strategy_id"),
        "strategy_hash": rule_hash(spec),
        "conditions": conditions,
        "exit": spec.get("exit"),
        "buy_rule": rule_text(conditions),
        "sell_rule": exit_text(spec.get("exit")),
        "hold_days": HOLD_DAYS.get(spec.get("exit")),
    }


def get_max_entry_gap_pct() -> Optional[float]:
    raw = os.environ.get("RESEARCH_MAX_ENTRY_GAP_PCT")
    if raw is not None and str(raw).strip() != "":
        try:
            return float(raw)
        except ValueError:
            return None
    conn = _conn()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT value FROM strategy_live_config WHERE key = 'max_entry_gap_pct'",
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def set_max_entry_gap_pct(value: Optional[float]) -> Dict[str, Any]:
    conn = _conn()
    try:
        _ensure_schema(conn)
        if value is None:
            conn.execute("DELETE FROM strategy_live_config WHERE key = 'max_entry_gap_pct'")
        else:
            conn.execute(
                "INSERT INTO strategy_live_config(key, value) VALUES('max_entry_gap_pct', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(float(value)),),
            )
        conn.commit()
    finally:
        conn.close()
    return {"max_entry_gap_pct": get_max_entry_gap_pct(), "note": "未做历史参数优化时不得展示假想的默认最优值。"}


PRESCAN_STATUS = V14_DIR / "prescan_status.json"
SCAN_SCOPE = "沪深A股，已排除 ST、*ST 和北交所；策略本身没有评级条件时，不额外按 A 评级过滤。"
_STATUS_LOCK = threading.Lock()
BOARD_LABEL = {
    "SH_MAIN": "上证主板",
    "SZ_MAIN": "深证主板",
    "SZ_CHINEXT": "创业板",
    "SH_STAR": "科创板",
    "ETF": "ETF",
}


def _limit_prices(symbol: str, preclose: Optional[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    if preclose is None or float(preclose) <= 0:
        return None, None, None
    board = _board(str(symbol))
    pct = (ASSUMPTIONS.get("price_limit_pct_by_board") or {}).get(board)
    if pct is None:
        return None, None, None
    base = float(preclose)
    return round(base * (1 + float(pct) / 100.0), 3), round(base * (1 - float(pct) / 100.0), 3), float(pct)


def _live_quote_map(symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    if not symbols:
        return {}
    conn = _conn()
    try:
        _ensure_schema(conn)
        marks = ",".join("?" * len(symbols))
        rows = conn.execute(
            f"SELECT symbol, name, price, open, high, low, preclose, volume_shares, amount, quote_time, source, fetched_at FROM live_quotes WHERE symbol IN ({marks})",
            tuple(symbols),
        ).fetchall()
    finally:
        conn.close()
    return {str(row["symbol"]): dict(row) for row in rows}


def _industry_map(symbols: Sequence[str]) -> Dict[str, str]:
    profiles = _longtou_profiles(symbols)
    found = {symbol: str(row["industry"]) for symbol, row in profiles.items() if row.get("industry")}
    if found or not symbols or not STORE_PATH.is_file():
        return found
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "symbol_meta" not in tables:
            return found
        marks = ",".join("?" * len(symbols))
        rows = conn.execute(
            f"SELECT symbol, COALESCE(industry_name, '') FROM symbol_meta WHERE symbol IN ({marks})",
            tuple(symbols),
        ).fetchall()
    finally:
        conn.close()
    for sym, name in rows:
        if name and str(sym) not in found:
            found[str(sym)] = str(name)
    return found


def _rows_in(conn: sqlite3.Connection, sql: str, symbols: Sequence[str]) -> List[Tuple[Any, ...]]:
    rows: List[Tuple[Any, ...]] = []
    step = 400
    for start in range(0, len(symbols), step):
        part = list(symbols[start:start + step])
        marks = ",".join("?" * len(part))
        rows.extend(conn.execute(sql.format(marks=marks), tuple(part)).fetchall())
    return rows


def _longtou_profiles(symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    wanted = [str(symbol) for symbol in symbols if symbol]
    if not wanted or not longtou_db().is_file():
        return {}
    conn = sqlite3.connect(f"file:{longtou_db()}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "stock_quotes" not in tables:
            return {}
        quotes = _rows_in(
            conn,
            "SELECT symbol, name, industry_name, price, change_pct, concepts FROM stock_quotes WHERE symbol IN ({marks})",
            wanted,
        )
        members: List[Tuple[Any, ...]] = []
        if "industry_members" in tables:
            members = _rows_in(
                conn,
                "SELECT symbol, industry_name FROM industry_members WHERE symbol IN ({marks})",
                wanted,
            )
        sizes: Dict[str, int] = {}
        names = sorted({str(name) for _symbol, name in members if name})
        if names and "industry_members" in tables:
            sizes = {
                str(name): int(count)
                for name, count in _rows_in(
                    conn,
                    "SELECT industry_name, COUNT(*) FROM industry_members WHERE industry_name IN ({marks}) GROUP BY industry_name",
                    names,
                )
            }
    finally:
        conn.close()
    grouped: Dict[str, List[str]] = {}
    for symbol, name in members:
        if name:
            grouped.setdefault(str(symbol), []).append(str(name))
    profiles: Dict[str, Dict[str, Any]] = {}
    for symbol, name, industry_name, price, change_pct, concepts in quotes:
        code = str(symbol)
        choices = grouped.get(code) or ([str(industry_name)] if industry_name else [])
        industry = ""
        if choices:
            industry = sorted(choices, key=lambda item: (sizes.get(item, 10**9), item))[0]
        profiles[code] = {
            "name": str(name) if name else "",
            "industry": industry,
            "concepts": str(concepts) if concepts else "",
            "price": None if price is None else float(price),
            "change_pct": None if change_pct is None else float(change_pct) / 100.0,
        }
    return profiles


def enrich_live_item(item: Dict[str, Any], quotes: Dict[str, Dict[str, Any]], profiles: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    symbol = str(item.get("symbol") or "")
    snap = item.get("snapshot") or {}
    quote = quotes.get(symbol) or snap.get("quote") or {}
    profile = profiles.get(symbol) or {}
    preclose = quote.get("preclose") if quote.get("preclose") is not None else snap.get("preclose")
    price = quote.get("price")
    if price is None:
        price = profile.get("price")
    if price is None:
        price = snap.get("close")
    change_pct = profile.get("change_pct")
    if change_pct is None and price is not None and preclose not in (None, 0):
        change_pct = float(price) / float(preclose) - 1.0
    industry = profile.get("industry") or ""
    if not industry and snap.get("industry") not in (None, "", "—"):
        industry = str(snap.get("industry"))
    concepts = profile.get("concepts") or ""
    item["name"] = profile.get("name") or item.get("name") or quote.get("name") or symbol
    item["industry"] = industry or "—"
    item["concepts"] = concepts
    item["board_label"] = concepts or BOARD_LABEL.get(_board(symbol), _board(symbol))
    item["current_price"] = price
    item["preclose"] = preclose
    item["change_pct"] = change_pct
    return item


def _enrich_buckets(buckets: Dict[str, List[Dict[str, Any]]]) -> None:
    symbols = sorted({str(item.get("symbol")) for rows in buckets.values() for item in rows if item.get("symbol")})
    quotes = _live_quote_map(symbols)
    profiles = _longtou_profiles(symbols)
    for rows in buckets.values():
        for index, item in enumerate(rows):
            rows[index] = enrich_live_item(dict(item), quotes, profiles)


def _percent_rank(pairs: Sequence[Tuple[str, float]]) -> Dict[str, float]:
    ordered = sorted(pairs, key=lambda item: (-float(item[1]), item[0]))
    total = len(ordered)
    ranks: Dict[str, float] = {}
    index = 0
    while index < total:
        end = index
        while end + 1 < total and ordered[end + 1][1] == ordered[index][1]:
            end += 1
        percent = ((index + 1) + (end + 1)) / 2.0 / total
        for cursor in range(index, end + 1):
            ranks[ordered[cursor][0]] = percent
        index = end + 1
    return ranks


def _rs_ranks(prepared: Dict[str, Any], trade_day: str) -> Dict[str, float]:
    pairs = []
    for code, book in (prepared.get("symbols") or {}).items():
        dates = book.get("dates") or []
        if trade_day not in dates:
            continue
        value = book["rs60"][dates.index(trade_day)]
        if value is not None:
            pairs.append((str(code), float(value)))
    return _percent_rank(pairs)


def _grade_flags(trade_day: str) -> Dict[str, Tuple[bool, bool]]:
    from .daily_universe import UNIVERSE_DB
    from .historical_trend import grade_at_least

    if not UNIVERSE_DB.is_file():
        return {}
    conn = sqlite3.connect(f"file:{UNIVERSE_DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT symbol, trend_grade, is_eligible FROM historical_daily_universe WHERE trade_date = ?",
            (trade_day,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    flags = {}
    for symbol, grade, eligible in rows:
        text = None if grade is None else str(grade)
        ok = bool(eligible) and grade_at_least(text, "A")
        flags[str(symbol)] = (ok, bool(eligible) and grade_at_least(text, "A+"))
    return flags


def _index_on_or_before(dates: Sequence[str], day: str) -> Optional[int]:
    if day in dates:
        return list(dates).index(day)
    found = [index for index, item in enumerate(dates) if item <= day]
    return found[-1] if found else None


def live_universe() -> Dict[str, Any]:
    from .factory_run import load_books

    data = load_books(start="2024-01-02", end="2026-12-31")
    ends = [book["dates"][-1] for book in (data.get("symbols") or {}).values() if book.get("dates")]
    data["as_of"] = max(ends) if ends else None
    data["scope"] = SCAN_SCOPE
    if not data.get("symbols"):
        raise RuntimeError("没有可扫描的沪深 A 股（已排除 ST 和北交所）")
    return data


def _read_prescan_status() -> Dict[str, Any]:
    if not PRESCAN_STATUS.is_file():
        return {"running": False, "done": 0, "total": 0, "hits": {}, "scope": SCAN_SCOPE}
    try:
        data = json.loads(PRESCAN_STATUS.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"running": False, "done": 0, "total": 0, "hits": {}, "scope": SCAN_SCOPE, "error": "预扫描状态文件损坏"}
    if data.get("running") and not _pid_alive(data.get("pid")):
        data["running"] = False
        data["error"] = data.get("error") or "预扫描进程已结束"
    return data


def _write_prescan_status(payload: Dict[str, Any]) -> None:
    PRESCAN_STATUS.parent.mkdir(parents=True, exist_ok=True)
    temporary = PRESCAN_STATUS.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(PRESCAN_STATUS)


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def prescan_status() -> Dict[str, Any]:
    status = _read_prescan_status()
    status["scope"] = status.get("scope") or SCAN_SCOPE
    return status


def _signal_id(strategy_id: str, strategy_hash: str, symbol: str, signal_date: str) -> str:
    raw = f"{strategy_id}|{strategy_hash}|{symbol}|{signal_date}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _day_index(dates: Sequence[str], day: str) -> Optional[int]:
    try:
        return list(dates).index(day)
    except ValueError:
        return None


def _condition_rows(book: Dict[str, Any], prepared: Dict[str, Any], conditions: Sequence[str], index: int) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    close = book["close"][index]
    prev_close = book["prev_close"][index]
    ma20 = book["ma20"][index]
    prev_ma20 = book["ma20"][index - 1] if index > 0 else None
    vol_ratio = book["vol_ratio"][index]
    rs60 = book["rs60"][index]
    for name in conditions:
        label = ATOM_TEXT.get(name, name)
        if name in book.get("entries", {}):
            met = bool(book["entries"][name][index])
            detail = label
            if name == "B01" and None not in (prev_close, close, ma20, prev_ma20):
                detail = (
                    f"昨收 {prev_close:.3f} vs 昨MA20 {prev_ma20:.3f}；"
                    f"今收 {close:.3f} vs 今MA20 {ma20:.3f}"
                )
            rows.append({"id": name, "label": label, "met": met, "detail": detail})
        elif name == "vol_1_2":
            met = vol_ratio is not None and vol_ratio >= 1.2
            rows.append({"id": name, "label": label, "met": met, "detail": None if vol_ratio is None else f"量比 {vol_ratio:.2f}（需≥1.2）"})
        elif name == "vol_1_5":
            met = vol_ratio is not None and vol_ratio >= 1.5
            rows.append({"id": name, "label": label, "met": met, "detail": None if vol_ratio is None else f"量比 {vol_ratio:.2f}（需≥1.5）"})
        elif name == "rs60_positive":
            met = rs60 is not None and rs60 > 0
            rows.append({"id": name, "label": label, "met": met, "detail": None if rs60 is None else f"RS60={rs60:.4f}"})
        elif name == "rs20_positive":
            rs20 = book["rs20"][index]
            met = rs20 is not None and rs20 > 0
            rows.append({"id": name, "label": label, "met": met, "detail": None if rs20 is None else f"RS20={rs20:.4f}"})
        elif name == "rs60_top30":
            rank = book["rs60_rank"][index]
            met = rank is not None and rank <= 0.30
            rows.append({"id": name, "label": label, "met": met, "detail": None if rank is None else f"RS60排名分位 {rank:.2%}（需≤30%）"})
        elif name == "index_ma60":
            met = bool(prepared["market_above_ma60"][index])
            rows.append({"id": name, "label": label, "met": met, "detail": "沪深300收盘高于MA60" if met else "指数未站上MA60"})
        elif name == "grade_A":
            met = bool(book["eligible"][index])
            rows.append({"id": name, "label": label, "met": met, "detail": "趋势评级A及以上" if met else "未达A级"})
        elif name == "grade_aplus":
            met = bool(book["aplus"][index])
            rows.append({"id": name, "label": label, "met": met, "detail": "趋势评级A+" if met else "未达A+"})
        else:
            rows.append({"id": name, "label": label, "met": False, "detail": "未知条件"})
    return rows


def _snapshot(book: Dict[str, Any], prepared: Dict[str, Any], conditions: Sequence[str], index: int, trade_date: str) -> Dict[str, Any]:
    rows = _condition_rows(book, prepared, conditions, index)
    met = sum(1 for row in rows if row["met"])
    close = book["close"][index]
    ma20 = book["ma20"][index]
    gap = None if None in (close, ma20) or ma20 == 0 else (close / ma20 - 1.0)
    return {
        "trade_date": trade_date,
        "close": close,
        "ma20": ma20,
        "ma20_gap_pct": gap,
        "volume_ratio": book["vol_ratio"][index],
        "rs60": book["rs60"][index],
        "conditions": rows,
        "conditions_met": met,
        "conditions_total": len(rows),
    }


def _planned_exit_date(dates: Sequence[str], buy_index: int, exit_name: str) -> Optional[str]:
    hold = HOLD_DAYS.get(exit_name)
    if hold is None or buy_index < 0:
        return None
    sell_signal = buy_index + hold - 1
    sell_exec = sell_signal + 1
    if sell_exec >= len(dates):
        return None
    return str(dates[sell_exec])


def _reference_shares(symbol: str, price: float) -> Dict[str, Any]:
    board = _board(symbol)
    lot = min_buy_lot(board, "diagnostic", ASSUMPTIONS)
    if price is None or price <= 0:
        return {"quantity": 0, "lot": lot, "amount": 0.0, "commission": 0.0, "debit": 0.0, "remain": float(CAPITAL)}
    quantity = int(CAPITAL / price / lot) * lot
    if quantity <= 0:
        return {"quantity": 0, "lot": lot, "amount": 0.0, "commission": 0.0, "debit": 0.0, "remain": float(CAPITAL)}
    amount = quantity * price
    fee = commission(amount, "diagnostic", ASSUMPTIONS)["commission"]
    debit = amount + fee
    return {
        "quantity": quantity,
        "lot": lot,
        "amount": amount,
        "commission": fee,
        "debit": debit,
        "remain": float(CAPITAL) - debit,
        "capital": float(CAPITAL),
    }


def _eligible_symbol(symbol: str, name: Optional[str]) -> bool:
    return eligible_stock(symbol, name)


def _upsert_signal(conn: sqlite3.Connection, payload: Dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO strategy_signals(
            signal_id, strategy_id, strategy_hash, symbol, signal_date, status, signal_snapshot,
            planned_entry_price, max_buy_price, actual_entry_price, actual_entry_date,
            planned_exit_date, actual_exit_price, actual_exit_date, skip_reason, data_version,
            holding_sessions, quantity, simulation, updated_at
        ) VALUES (
            :signal_id, :strategy_id, :strategy_hash, :symbol, :signal_date, :status, :signal_snapshot,
            :planned_entry_price, :max_buy_price, :actual_entry_price, :actual_entry_date,
            :planned_exit_date, :actual_exit_price, :actual_exit_date, :skip_reason, :data_version,
            :holding_sessions, :quantity, :simulation, :updated_at
        )
        ON CONFLICT(strategy_id, strategy_hash, symbol, signal_date) DO UPDATE SET
            status=excluded.status,
            signal_snapshot=excluded.signal_snapshot,
            planned_entry_price=excluded.planned_entry_price,
            max_buy_price=excluded.max_buy_price,
            actual_entry_price=excluded.actual_entry_price,
            actual_entry_date=excluded.actual_entry_date,
            planned_exit_date=excluded.planned_exit_date,
            actual_exit_price=excluded.actual_exit_price,
            actual_exit_date=excluded.actual_exit_date,
            skip_reason=excluded.skip_reason,
            data_version=excluded.data_version,
            holding_sessions=excluded.holding_sessions,
            quantity=excluded.quantity,
            updated_at=excluded.updated_at
        """,
        payload,
    )


def _row_to_item(row: sqlite3.Row, names: Dict[str, str], gap_pct: Optional[float]) -> Dict[str, Any]:
    snapshot = json.loads(row["signal_snapshot"] or "{}")
    symbol = str(row["symbol"])
    status = str(row["status"])
    latest_price = snapshot.get("close")
    buy_price = row["actual_entry_price"]
    pnl = None
    if buy_price and latest_price:
        pnl = float(latest_price) / float(buy_price) - 1.0
    holding = row["holding_sessions"]
    hold_days = HOLD_DAYS.get((snapshot.get("exit") or ""))
    remain = None if hold_days is None or holding is None else max(0, hold_days - int(holding))
    out = {
        "signal_id": row["signal_id"],
        "strategy_id": row["strategy_id"],
        "strategy_hash": row["strategy_hash"],
        "symbol": symbol,
        "name": names.get(symbol, symbol),
        "signal_date": row["signal_date"],
        "status": status,
        "status_label": _status_label(status),
        "snapshot": snapshot,
        "planned_entry_price": row["planned_entry_price"],
        "max_buy_price": row["max_buy_price"],
        "max_entry_gap_pct": gap_pct,
        "actual_entry_price": row["actual_entry_price"],
        "actual_entry_date": row["actual_entry_date"],
        "planned_exit_date": row["planned_exit_date"],
        "actual_exit_price": row["actual_exit_price"],
        "actual_exit_date": row["actual_exit_date"],
        "skip_reason": row["skip_reason"],
        "holding_sessions": holding,
        "holding_remain_sessions": remain,
        "quantity": row["quantity"],
        "simulation": bool(row["simulation"]),
        "latest_price": latest_price,
        "unrealized_return": pnl,
        "reference_capital": float(CAPITAL),
    }
    return out


def _status_label(status: str) -> str:
    mapping = {
        "WATCH": "待观察",
        "PRE_ALERT": "盘中预警",
        "TRIGGERED": "已触发",
        "BUY_PENDING": "等待买入",
        "HOLDING": "持有",
        "EXIT_PENDING": "待卖出",
        "SKIPPED": "已跳过",
        "CLOSED": "已了结",
    }
    return mapping.get(status, status)


def _active_statuses() -> Tuple[str, ...]:
    return ("TRIGGERED", "BUY_PENDING", "HOLDING", "EXIT_PENDING")


def _advance_signal(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    book: Dict[str, Any],
    prepared: Dict[str, Any],
    spec: Dict[str, Any],
    meta: Dict[str, Any],
    as_of: str,
    gap_pct: Optional[float],
) -> None:
    dates = book["dates"]
    status = str(row["status"])
    signal_date = str(row["signal_date"])
    signal_i = _day_index(dates, signal_date)
    as_of_i = _day_index(dates, as_of)
    if signal_i is None or as_of_i is None:
        return
    symbol = str(row["symbol"])
    exit_name = str(spec.get("exit"))
    hold = HOLD_DAYS.get(exit_name)
    max_buy = row["max_buy_price"]
    payload = {key: row[key] for key in row.keys()}
    payload["signal_snapshot"] = row["signal_snapshot"]
    payload["updated_at"] = _utc_now()

    if status in {"TRIGGERED", "BUY_PENDING"}:
        exec_i = signal_i + 1
        if as_of_i < exec_i:
            if status == "TRIGGERED" and exec_i < len(dates):
                payload["status"] = "BUY_PENDING"
                payload["planned_entry_price"] = book["open"][exec_i] if exec_i < len(book["open"]) else None
                _upsert_signal(conn, payload)
            return
        if exec_i >= len(dates):
            return
        open_px = book["open"][exec_i]
        signal_close = book["close"][signal_i]
        if gap_pct is not None and signal_close is not None:
            max_buy = float(signal_close) * (1.0 + float(gap_pct))
            payload["max_buy_price"] = max_buy
        if max_buy is not None and open_px is not None and open_px > max_buy:
            payload["status"] = "SKIPPED"
            payload["skip_reason"] = f"次日开盘 {open_px:.3f} 高于允许上限 {max_buy:.3f}，不追高"
            _upsert_signal(conn, payload)
            return
        fill, reason = _buy_fill(
            dates[exec_i],
            book["prev_close"][exec_i],
            open_px,
            book["volume"][exec_i],
            book["board"],
            book["days_listed"][exec_i],
        )
        if fill is None:
            payload["status"] = "SKIPPED"
            payload["skip_reason"] = reason or "次日无法成交"
            _upsert_signal(conn, payload)
            return
        payload["status"] = "HOLDING"
        payload["actual_entry_date"] = dates[exec_i]
        payload["actual_entry_price"] = fill["fill"]
        payload["quantity"] = fill["quantity"]
        payload["planned_exit_date"] = _planned_exit_date(dates, exec_i, exit_name)
        payload["holding_sessions"] = 1
        snap = json.loads(row["signal_snapshot"] or "{}")
        snap["buy_fill"] = fill
        payload["signal_snapshot"] = json.dumps(snap, ensure_ascii=False)
        _upsert_signal(conn, payload)
        return

    if status == "HOLDING" and row["actual_entry_date"]:
        buy_i = _day_index(dates, str(row["actual_entry_date"]))
        if buy_i is None:
            return
        sessions = as_of_i - buy_i + 1
        payload["holding_sessions"] = sessions
        snap = json.loads(row["signal_snapshot"] or "{}")
        snap["close"] = book["close"][as_of_i]
        snap["trade_date"] = as_of
        payload["signal_snapshot"] = json.dumps(snap, ensure_ascii=False)
        if hold is not None and sessions >= hold:
            payload["status"] = "EXIT_PENDING"
            payload["planned_exit_date"] = _planned_exit_date(dates, buy_i, exit_name)
            payload["skip_reason"] = f"已满 {hold} 个交易日，下一交易日开盘退出"
            _upsert_signal(conn, payload)
            return
        _upsert_signal(conn, payload)
        return

    if status == "EXIT_PENDING" and row["actual_entry_date"]:
        buy_i = _day_index(dates, str(row["actual_entry_date"]))
        if buy_i is None or hold is None:
            return
        sell_signal_i = buy_i + hold - 1
        exec_i = sell_signal_i + 1
        if as_of_i < exec_i:
            _upsert_signal(conn, payload)
            return
        if exec_i >= len(dates):
            return
        quantity = int(row["quantity"] or 0)
        if quantity <= 0:
            return
        fill, reason = _sell_fill(
            dates[exec_i],
            book["prev_close"][exec_i],
            book["open"][exec_i],
            book["volume"][exec_i],
            quantity,
            book["board"],
            book["days_listed"][exec_i],
        )
        if fill is None:
            payload["skip_reason"] = reason or "卖出未成交，等待下一日"
            _upsert_signal(conn, payload)
            return
        payload["status"] = "CLOSED"
        payload["actual_exit_date"] = dates[exec_i]
        payload["actual_exit_price"] = fill["fill"]
        payload["skip_reason"] = exit_text(exit_name)
        _upsert_signal(conn, payload)


def _same_scan(strategy_id: str, strategy_hash: str, trade_day: str) -> bool:
    conn = _conn()
    try:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT as_of FROM strategy_scan_meta WHERE strategy_id=? AND strategy_hash=?",
            (strategy_id, strategy_hash),
        ).fetchone()
    finally:
        conn.close()
    return bool(row and str(row["as_of"]) == trade_day)


def _strategy_id_ok(strategy_id: str) -> bool:
    return len(strategy_id) == 17 and strategy_id.startswith("V") and all(ch in "0123456789abcdef" for ch in strategy_id[1:])


def _json_object_at(raw: str, brace: int) -> Optional[Dict[str, Any]]:
    depth = 0
    in_str = False
    escape = False
    for index in range(brace, len(raw)):
        char = raw[index]
        if in_str:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_str = False
            continue
        if char == '"':
            in_str = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(raw[brace : index + 1])
                except json.JSONDecodeError:
                    return None
                return value if isinstance(value, dict) else None
    return None


_HASH_CACHE: Dict[str, Tuple[int, int, str]] = {}


def _current_strategy_hash(strategy_id: str) -> Optional[str]:
    path = STOCK_DIR / f"{strategy_id}.json"
    if not path.is_file():
        return None
    stat = path.stat()
    cached = _HASH_CACHE.get(strategy_id)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    raw = path.read_text(encoding="utf-8")[:16384]
    marker = raw.find('"spec"')
    brace = raw.find("{", marker) if marker >= 0 else -1
    spec = _json_object_at(raw, brace) if brace >= 0 else None
    if not spec:
        return None
    digest = rule_hash(spec)
    _HASH_CACHE[strategy_id] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def _reuse_annualized(metrics: Dict[str, Any]) -> Optional[float]:
    """与详情页同一口径：卖出后立刻再用同一笔 10 万元折算的年化。"""
    stored = metrics.get("annualized_reuse")
    if isinstance(stored, (int, float)) and not isinstance(stored, bool):
        return float(stored)
    holding = metrics.get("avg_holding_sessions")
    average = metrics.get("avg_net_return")
    if holding in (None, "") or average is None:
        return None
    try:
        holding_value = float(holding)
        average_value = float(average)
    except (TypeError, ValueError):
        return None
    if holding_value <= 0:
        return None
    return (1.0 + average_value) ** (252.0 / holding_value) - 1.0


def _stock_card(strategy_id: str) -> Optional[Dict[str, Any]]:
    path = STOCK_DIR / f"{strategy_id}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    rules = data.get("rules") or {}
    metrics = data.get("metrics") or {}
    return {
        "strategy_id": strategy_id,
        "entry_rule": rules.get("buy"),
        "exit_rule": rules.get("sell"),
        "avg_net_return": metrics.get("avg_net_return"),
        "win_rate": metrics.get("win_rate"),
        "annualized_reuse": _reuse_annualized(metrics),
    }


def buyable_rows() -> Dict[str, Any]:
    """当前已触发买入的股票策略和 ETF 冠军，按历史单笔平均净收益从高到低。"""
    from .v14_engine import etf_champion_buy_state

    stock_rows: List[Dict[str, Any]] = []
    conn = _conn()
    try:
        _ensure_schema(conn)
        grouped = conn.execute(
            "SELECT strategy_id, strategy_hash, COUNT(*) FROM strategy_signals WHERE status = 'TRIGGERED' GROUP BY strategy_id, strategy_hash"
        ).fetchall()
    finally:
        conn.close()
    for strategy_id, digest, count in grouped:
        strategy_id = str(strategy_id)
        if not _strategy_id_ok(strategy_id) or int(count) <= 0:
            continue
        if _current_strategy_hash(strategy_id) != str(digest):
            continue
        card = _stock_card(strategy_id)
        if not card:
            continue
        stock_rows.append({**card, "asset": "stock", "triggered": int(count)})
    etf_state = etf_champion_buy_state()
    etf_rows = [{**row, "asset": "etf", "triggered": 1} for row in etf_state.get("rows") or []]
    rows = stock_rows + etf_rows
    rows.sort(
        key=lambda item: (
            -float(item.get("avg_net_return") if item.get("avg_net_return") is not None else -999),
            -int(item.get("triggered") or 0),
            str(item.get("strategy_id") or ""),
        )
    )
    return {"as_of": etf_state.get("as_of"), "rows": rows}


def triggered_buy_counts(strategy_ids: Sequence[str]) -> Dict[str, int]:
    """与策略详情「已触发」相同：当前规则版本下状态为 TRIGGERED 的股票数。"""
    ids: List[str] = []
    seen = set()
    for raw in strategy_ids:
        strategy_id = str(raw or "").strip()
        if not _strategy_id_ok(strategy_id) or strategy_id in seen:
            continue
        seen.add(strategy_id)
        ids.append(strategy_id)
    counts = {strategy_id: 0 for strategy_id in ids}
    if not ids:
        return counts
    hashes = {strategy_id: _current_strategy_hash(strategy_id) for strategy_id in ids}
    conn = _conn()
    try:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT strategy_id, strategy_hash, COUNT(*) FROM strategy_signals WHERE status = 'TRIGGERED' AND strategy_id IN ({}) GROUP BY strategy_id, strategy_hash".format(
                ",".join("?" * len(ids))
            ),
            ids,
        ).fetchall()
    finally:
        conn.close()
    for strategy_id, digest, count in rows:
        if hashes.get(str(strategy_id)) == str(digest):
            counts[str(strategy_id)] = int(count)
    return counts


def _hit_counts(conn: sqlite3.Connection, strategy_id: str, strategy_hash: str) -> Dict[str, int]:
    counts = {"watch": 0, "triggered": 0, "buy_pending": 0, "holding": 0, "exit_pending": 0}
    watch = conn.execute(
        "SELECT COUNT(*) FROM strategy_watch WHERE strategy_id=? AND strategy_hash=?",
        (strategy_id, strategy_hash),
    ).fetchone()
    counts["watch"] = int(watch[0] if watch else 0)
    for status, count in conn.execute(
        "SELECT status, COUNT(*) FROM strategy_signals WHERE strategy_id=? AND strategy_hash=? GROUP BY status",
        (strategy_id, strategy_hash),
    ):
        key = str(status).lower()
        if key in counts:
            counts[key] = int(count)
    return counts


def _remember_hits(strategy_id: str, counts: Dict[str, int]) -> None:
    with _STATUS_LOCK:
        status = _read_prescan_status()
        hits = dict(status.get("hits") or {})
        hits[strategy_id] = counts
        status["hits"] = hits
        _write_prescan_status(status)


def _merge_status(**fields: Any) -> Dict[str, Any]:
    with _STATUS_LOCK:
        status = _read_prescan_status()
        status.update(fields)
        _write_prescan_status(status)
        return status


def _save_scan(conn: sqlite3.Connection, strategy_id: str, strategy_hash: str, trade_day: str, watch_rows: List[Dict[str, Any]], coverage: Dict[str, Any], triggered_new: int) -> None:
    conn.execute("DELETE FROM strategy_watch WHERE strategy_id=? AND strategy_hash=?", (strategy_id, strategy_hash))
    for row in watch_rows:
        conn.execute(
            "INSERT INTO strategy_watch(strategy_id, strategy_hash, symbol, name, trade_date, snapshot) VALUES (?,?,?,?,?,?)",
            (strategy_id, strategy_hash, row["symbol"], row["name"], row["trade_date"], json.dumps(row["snapshot"], ensure_ascii=False)),
        )
    conn.execute(
        """
        INSERT INTO strategy_scan_meta(strategy_id, strategy_hash, as_of, coverage, scanned_at, triggered_new)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(strategy_id, strategy_hash) DO UPDATE SET
            as_of=excluded.as_of, coverage=excluded.coverage, scanned_at=excluded.scanned_at, triggered_new=excluded.triggered_new
        """,
        (strategy_id, strategy_hash, trade_day, json.dumps(coverage, ensure_ascii=False), _utc_now(), triggered_new),
    )


def _scan_record(record: Dict[str, Any], prepared: Dict[str, Any], names: Dict[str, str], trade_day: str, *, force: bool = False) -> Dict[str, Any]:
    spec = record.get("spec") or {}
    if spec.get("asset") not in (None, "stock"):
        return {"present": False, "reason": "当前仅支持沪深 A 股策略的实时扫描"}
    meta = strategy_meta(record)
    strategy_id = str(record.get("strategy_id"))
    if not force and _same_scan(strategy_id, meta["strategy_hash"], trade_day):
        conn = _conn()
        try:
            _ensure_schema(conn)
            counts = _hit_counts(conn, strategy_id, meta["strategy_hash"])
        finally:
            conn.close()
        _remember_hits(strategy_id, counts)
        return {"present": True, "skipped": True, "as_of": trade_day, "strategy_id": strategy_id, "hits": counts}
    conditions = meta["conditions"]
    need_grade = any(name in conditions for name in ("grade_A", "grade_aplus"))
    grades = _grade_flags(trade_day) if need_grade else {}
    ranks = _rs_ranks(prepared, trade_day)
    gap_pct = get_max_entry_gap_pct()
    local = {"market_above_ma60": []}
    watch_rows: List[Dict[str, Any]] = []
    triggered_today = 0
    scanned = 0
    stale = 0
    conn = _conn()
    try:
        _ensure_schema(conn)
        for code, book in (prepared.get("symbols") or {}).items():
            name = names.get(code)
            if not _eligible_symbol(code, name):
                continue
            dates = book.get("dates") or []
            if trade_day not in dates:
                stale += 1
                continue
            day_index = dates.index(trade_day)
            scanned += 1
            if ranks.get(code) is not None:
                book["rs60_rank"][day_index] = ranks[code]
            if need_grade:
                flags = grades.get(code)
                book["eligible"][day_index] = bool(flags and flags[0])
                book["aplus"][day_index] = bool(flags and flags[1])
            local["market_above_ma60"] = book.get("market_above_ma60") or []
            rows = _condition_rows(book, local, conditions, day_index)
            met = sum(1 for row in rows if row["met"])
            total = len(rows)
            if total and met == total:
                signal_date = trade_day
                existing = conn.execute(
                    "SELECT 1 FROM strategy_signals WHERE strategy_id=? AND strategy_hash=? AND symbol=? AND signal_date=?",
                    (strategy_id, meta["strategy_hash"], code, signal_date),
                ).fetchone()
                active = conn.execute(
                    "SELECT 1 FROM strategy_signals WHERE strategy_id=? AND strategy_hash=? AND symbol=? AND status IN ({})".format(
                        ",".join("?" * len(_active_statuses()))
                    ),
                    (strategy_id, meta["strategy_hash"], code, *_active_statuses()),
                ).fetchone()
                if active and not existing:
                    continue
                snap = _snapshot(book, local, conditions, day_index, signal_date)
                snap["exit"] = spec.get("exit")
                signal_close = book["close"][day_index]
                max_buy = None if gap_pct is None or signal_close is None else float(signal_close) * (1.0 + float(gap_pct))
                snap["reference"] = _reference_shares(code, signal_close or 0.0)
                payload = {
                    "signal_id": _signal_id(strategy_id, meta["strategy_hash"], code, signal_date),
                    "strategy_id": strategy_id,
                    "strategy_hash": meta["strategy_hash"],
                    "symbol": code,
                    "signal_date": signal_date,
                    "status": "TRIGGERED",
                    "signal_snapshot": json.dumps(snap, ensure_ascii=False),
                    "planned_entry_price": book["open"][day_index + 1] if day_index + 1 < len(dates) else None,
                    "max_buy_price": max_buy,
                    "actual_entry_price": None,
                    "actual_entry_date": None,
                    "planned_exit_date": None,
                    "actual_exit_price": None,
                    "actual_exit_date": None,
                    "skip_reason": None,
                    "data_version": trade_day,
                    "holding_sessions": None,
                    "quantity": None,
                    "simulation": 1,
                    "updated_at": _utc_now(),
                }
                _upsert_signal(conn, payload)
                triggered_today += 1
            elif 0 < met < total:
                snap = _snapshot(book, local, conditions, day_index, trade_day)
                snap["exit"] = spec.get("exit")
                watch_rows.append({"symbol": code, "name": name or code, "trade_date": trade_day, "snapshot": snap})
        watch_rows.sort(key=lambda row: (-(row["snapshot"].get("conditions_met") or 0), abs(row["snapshot"].get("ma20_gap_pct") or 9), row["symbol"]))
        watch_rows = watch_rows[:200]
        for row in conn.execute(
            "SELECT * FROM strategy_signals WHERE strategy_id=? AND strategy_hash=? AND status IN ({})".format(
                ",".join("?" * len(_active_statuses()))
            ),
            (strategy_id, meta["strategy_hash"], *_active_statuses()),
        ).fetchall():
            book = (prepared.get("symbols") or {}).get(str(row["symbol"]))
            if book is None:
                continue
            index = _index_on_or_before(book.get("dates") or [], trade_day)
            if index is None:
                continue
            _advance_signal(conn, row, book, local, spec, meta, book["dates"][index], gap_pct)
        coverage = {
            "symbols_prepared": scanned,
            "stale_skipped": stale,
            "universe": len(prepared.get("symbols") or {}),
            "data_end": trade_day,
            "excluded": "ST、*ST、北交所",
            "note": SCAN_SCOPE + "行情日期早于扫描日的股票不生成当日信号。",
        }
        _save_scan(conn, strategy_id, meta["strategy_hash"], trade_day, watch_rows, coverage, triggered_today)
        conn.commit()
        counts = _hit_counts(conn, strategy_id, meta["strategy_hash"])
    finally:
        conn.close()
    _remember_hits(strategy_id, counts)
    return {
        "present": True,
        "strategy_id": strategy_id,
        "as_of": trade_day,
        "triggered_new": triggered_today,
        "scanned": scanned,
        "stale": stale,
        "hits": counts,
    }


def scan_after_close(strategy_id: str, *, as_of: Optional[str] = None) -> Dict[str, Any]:
    record = v14_show(strategy_id)
    if not record.get("present"):
        return {"present": False, "reason": record.get("reason") or "没有这套策略"}
    prepared = live_universe()
    trade_day = str(as_of or prepared.get("as_of") or "")
    if trade_day and trade_day != prepared.get("as_of") and trade_day not in {
        book["dates"][-1] for book in (prepared.get("symbols") or {}).values() if book.get("dates")
    }:
        trade_day = str(prepared.get("as_of") or trade_day)
    result = _scan_record(record, prepared, _names(), trade_day, force=True)
    if not result.get("present"):
        return result
    board = board_payload(strategy_id)
    board["scan"] = result
    board["scanned_at"] = _utc_now()
    return board


def board_payload(
    strategy_id: str,
    *,
    status: Optional[str] = None,
    scan_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    record = v14_show(strategy_id)
    if not record.get("present"):
        return {"present": False, "reason": record.get("reason") or "没有这套策略"}
    meta = strategy_meta(record)
    gap_pct = get_max_entry_gap_pct()
    names = _names()
    buckets: Dict[str, List[Dict[str, Any]]] = {key: [] for key in BOARD_BUCKETS}
    coverage = {
        "symbols_prepared": None,
        "dropped": None,
        "data_end": None,
        "data_version": None,
        "note": "尚未写入扫描结果。排行榜预扫描会在全市场（排除 ST 和北交所）完成后显示在这里。",
    }
    conn = _conn()
    try:
        _ensure_schema(conn)
        meta_row = conn.execute(
            "SELECT as_of, coverage, scanned_at, triggered_new FROM strategy_scan_meta WHERE strategy_id=? AND strategy_hash=?",
            (strategy_id, meta["strategy_hash"]),
        ).fetchone()
        if meta_row and meta_row["coverage"]:
            coverage = json.loads(meta_row["coverage"])
            scan_meta = {
                "as_of": meta_row["as_of"],
                "scanned_at": meta_row["scanned_at"],
                "triggered_new": meta_row["triggered_new"],
            }
        rows = conn.execute(
            "SELECT * FROM strategy_signals WHERE strategy_id=? AND strategy_hash=? ORDER BY signal_date DESC, symbol",
            (strategy_id, meta["strategy_hash"]),
        ).fetchall()
        for row in rows:
            item = _row_to_item(row, names, gap_pct)
            if meta.get("hold_days") is not None and item.get("holding_sessions") is not None:
                item["holding_remain_sessions"] = max(0, int(meta["hold_days"]) - int(item["holding_sessions"]))
            key = item["status"].lower()
            if key == "triggered":
                buckets["triggered"].append(item)
            elif key == "buy_pending":
                buckets["buy_pending"].append(item)
            elif key == "holding":
                buckets["holding"].append(item)
            elif key == "exit_pending":
                buckets["exit_pending"].append(item)
            elif key in {"skipped", "closed"}:
                buckets["skipped"].append(item)
        manual = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM manual_positions WHERE strategy_id=? AND strategy_hash=? ORDER BY id DESC",
                (strategy_id, meta["strategy_hash"]),
            ).fetchall()
        ]
        if not status or status == "WATCH":
            for row in conn.execute(
                "SELECT symbol, name, trade_date, snapshot FROM strategy_watch WHERE strategy_id=? AND strategy_hash=? ORDER BY symbol",
                (strategy_id, meta["strategy_hash"]),
            ).fetchall():
                buckets["watch"].append(
                    {
                        "symbol": row["symbol"],
                        "name": row["name"] or names.get(row["symbol"], row["symbol"]),
                        "status": "WATCH",
                        "status_label": "待观察",
                        "signal_date": row["trade_date"],
                        "snapshot": json.loads(row["snapshot"] or "{}"),
                        "simulation": True,
                    }
                )
        if not status or status == "PRE_ALERT":
            for row in conn.execute(
                "SELECT symbol, name, trade_date, snapshot FROM strategy_pre_alert WHERE strategy_id=? AND strategy_hash=? ORDER BY symbol",
                (strategy_id, meta["strategy_hash"]),
            ).fetchall():
                buckets["pre_alert"].append(
                    {
                        "symbol": row["symbol"],
                        "name": row["name"] or names.get(row["symbol"], row["symbol"]),
                        "status": "PRE_ALERT",
                        "status_label": "盘中预警",
                        "signal_date": row["trade_date"],
                        "snapshot": json.loads(row["snapshot"] or "{}"),
                        "simulation": True,
                        "skip_reason": "盘中预警，收盘后重新确认。",
                    }
                )
    finally:
        conn.close()

    _enrich_buckets(buckets)

    payload = {
        "present": True,
        "strategy": meta,
        "coverage": coverage,
        "max_entry_gap_pct": gap_pct,
        "max_entry_gap_configured": gap_pct is not None,
        "max_entry_gap_note": None if gap_pct is not None else "尚未配置次日最高追高比例，无法计算允许买入上限。",
        "buckets": buckets,
        "manual_positions": manual,
        "pre_alert_note": "盘中预警，收盘后重新确认。临时最新价当作当日收盘价，盘中累计成交量当作当日成交量，不是收盘确认的买入信号。",
        "quote": _quote_poll_status(),
        "contract": "不自动下单；策略模拟持仓与用户手动持仓分离。",
    }
    if scan_meta:
        payload["scan"] = scan_meta
    if status:
        key = status.lower()
        payload["filtered"] = buckets.get(key, [])
    return payload


def save_manual_position(
    strategy_id: str,
    *,
    symbol: str,
    buy_date: str,
    buy_price: float,
    quantity: int,
    amount: Optional[float] = None,
    note: Optional[str] = None,
    signal_id: Optional[str] = None,
) -> Dict[str, Any]:
    record = v14_show(strategy_id)
    if not record.get("present"):
        return {"present": False, "reason": "没有这套策略"}
    meta = strategy_meta(record)
    conn = _conn()
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO manual_positions(
                signal_id, strategy_id, strategy_hash, symbol, buy_date, buy_price, quantity, amount, note, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                signal_id,
                strategy_id,
                meta["strategy_hash"],
                symbol,
                buy_date,
                float(buy_price),
                int(quantity),
                amount,
                note,
                _utc_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {"present": True, "saved": True}


def live_config_payload() -> Dict[str, Any]:
    return {
        "max_entry_gap_pct": get_max_entry_gap_pct(),
        "max_entry_gap_note": "需通过五年历史实验比较后再设定；未设定前不得展示虚构优化默认值。",
    }


def _spawn_prescan(args: Sequence[str]) -> int:
    backend = Path(__file__).resolve().parents[3]
    research = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        item for item in (str(backend / "api"), str(backend / "trend_breakout"), str(research), env.get("PYTHONPATH", "")) if item
    )
    V14_DIR.mkdir(parents=True, exist_ok=True)
    log = open(V14_DIR / "prescan.log", "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "research_lab.lab.strategy_live", *args],
        cwd=str(backend / "trend_breakout"),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return int(proc.pid)


def start_leaderboard_prescan(board: str = "avg_return", limit: int = 40) -> Dict[str, Any]:
    current = prescan_status()
    if current.get("running"):
        return current
    pid = _spawn_prescan(["leaderboard", board, str(int(limit))])
    current.update({
        "running": True,
        "pid": pid,
        "board": board,
        "done": 0,
        "total": int(limit),
        "strategy_id": None,
        "error": None,
        "started_at": _utc_now(),
        "finished_at": None,
        "scope": SCAN_SCOPE,
    })
    _write_prescan_status(current)
    return current


def queue_strategy_scan(strategy_id: str) -> Dict[str, Any]:
    current = prescan_status()
    if current.get("running"):
        current["message"] = "排行榜全市场预扫描进行中，这套策略扫完后会直接出现在策略操作里。"
        return current
    pid = _spawn_prescan(["strategy", strategy_id])
    payload = {
        "present": True,
        "running": True,
        "queued": True,
        "pid": pid,
        "strategy_id": strategy_id,
        "scope": SCAN_SCOPE,
        "message": "已开始全市场扫描，页面不会等待。完成后刷新策略操作。",
    }
    _write_prescan_status({**prescan_status(), **payload, "done": 0, "total": 1, "hits": current.get("hits") or {}})
    return payload


def run_leaderboard_prescan(board: str, limit: int) -> None:
    from .v14_engine import unified_leaderboards

    _write_prescan_status({
        "running": True,
        "pid": os.getpid(),
        "board": board,
        "done": 0,
        "total": 0,
        "strategy_id": None,
        "error": None,
        "started_at": _utc_now(),
        "finished_at": None,
        "as_of": None,
        "scope": SCAN_SCOPE,
        "hits": {},
    })
    try:
        rows = unified_leaderboards(board, "stock", limit).get("rows") or []
        ids = [str(row.get("strategy_id")) for row in rows if str(row.get("strategy_id") or "").startswith("V")]
        _merge_status(total=len(ids), strategy_ids=ids)
        prepared = live_universe()
        names = _names()
        trade_day = str(prepared.get("as_of") or "")
        _merge_status(as_of=trade_day, universe=len(prepared.get("symbols") or {}))
        for index, strategy_id in enumerate(ids, 1):
            _merge_status(strategy_id=strategy_id, done=index - 1)
            record = v14_show(strategy_id)
            if record.get("present"):
                _scan_record(record, prepared, names, trade_day, force=False)
            _merge_status(done=index, strategy_id=strategy_id)
        _merge_status(running=False, finished_at=_utc_now(), strategy_id=None, pid=os.getpid())
    except Exception as exc:
        _merge_status(running=False, error=str(exc), finished_at=_utc_now(), pid=os.getpid())
        raise


def run_strategy_prescan(strategy_id: str) -> None:
    _write_prescan_status({
        "running": True,
        "pid": os.getpid(),
        "board": None,
        "done": 0,
        "total": 1,
        "strategy_id": strategy_id,
        "error": None,
        "started_at": _utc_now(),
        "finished_at": None,
        "scope": SCAN_SCOPE,
        "hits": (_read_prescan_status().get("hits") or {}),
    })
    try:
        record = v14_show(strategy_id)
        if not record.get("present"):
            raise RuntimeError(record.get("reason") or "没有这套策略")
        prepared = live_universe()
        trade_day = str(prepared.get("as_of") or "")
        _scan_record(record, prepared, _names(), trade_day, force=True)
        _merge_status(running=False, done=1, as_of=trade_day, finished_at=_utc_now(), strategy_id=None, universe=len(prepared.get("symbols") or {}))
    except Exception as exc:
        _merge_status(running=False, error=str(exc), finished_at=_utc_now())
        raise


def _quote_poll_status() -> Dict[str, Any]:
    path = V14_DIR / "intraday_poll_status.json"
    if not path.is_file():
        return {"running": False, "note": "实时价轮询尚未启动"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"running": False, "note": "实时价状态无法读取"}
    if data.get("running") and not _pid_alive(data.get("pid")):
        data["running"] = False
    return data if isinstance(data, dict) else {"running": False}


def main(argv: Sequence[str]) -> None:
    if len(argv) >= 2 and argv[1] == "poll":
        from .live_intraday import run_poll_loop
        run_poll_loop()
        return
    if len(argv) >= 4 and argv[1] == "leaderboard":
        run_leaderboard_prescan(argv[2], int(argv[3]))
        return
    if len(argv) >= 3 and argv[1] == "strategy":
        run_strategy_prescan(argv[2])
        return
    raise SystemExit("用法: python -m research_lab.lab.strategy_live poll | leaderboard <board> <limit> | strategy <id>")


if __name__ == "__main__":
    main(sys.argv)
