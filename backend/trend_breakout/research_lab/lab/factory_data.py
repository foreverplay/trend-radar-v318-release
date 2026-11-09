"""V2.0 数据门禁。缺字段时正式全市场实验保持阻断，不把现有样本写成全市场结果。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from research_lab.config import CORPORATE_ACTIONS_FILE, DELIST_FILE, INDUSTRY_HISTORY_FILE

from .coverage import coverage_report
from .factory_universe import eligible_stock
from .market_store import STORE_PATH

# 停牌按当日 0% 涨跌幅处理，不单独要停牌表；指数成分暂不要求；北交所不入池；ETF 统一按 T+1。
MISSING_FIELDS = (
    ("adj_factor", "复权因子"),
    ("list_date", "上市日期"),
    ("delist_date", "退市日期和已退市标的的日K"),
    ("industry_history", "历史行业分类"),
    ("corporate_actions", "除权除息"),
    ("pit_amount", "每个历史交易日当时的成交额门槛，不能用今天的成交额回填"),
)

POLICY_WAIVERS = (
    "名称含 ST 或 *ST 的股票不计入股票池，也不计入全市场进度。",
    "停牌不单独建模，按当日 0% 涨跌幅继续推进持有和信号。",
    "历史指数成分暂不作为数据门禁。",
    "北交所股票不入池。",
    "ETF 统一按 T+1 处理，不按品种区分当日回转。",
)


def grade_inventory(inventory: Dict[str, Any]) -> Dict[str, Any]:
    columns = set(inventory.get("columns") or [])
    stock_basis = set(inventory.get("stock_basis") or [])
    etf_basis = set(inventory.get("etf_basis") or [])
    stock_symbols = int(inventory.get("eligible_stock_symbols") or inventory.get("stock_symbols") or 0)
    etf_symbols = int(inventory.get("etf_symbols") or 0)
    blockers: List[Dict[str, str]] = []
    if "RAW" not in stock_basis or stock_basis - {"RAW"}:
        blockers.append({"code": "PRICE_BASIS", "detail": "股票成交价不是已证明的不复权 RAW，不能做正式回测。"})
    if etf_symbols and ("RAW" not in etf_basis or etf_basis - {"RAW"}):
        blockers.append({"code": "ETF_PRICE_BASIS", "detail": "ETF 成交价不是已证明的不复权 RAW。"})
    if "amount" not in columns:
        blockers.append({"code": "AMOUNT", "detail": "没有成交额，不能做流动性筛选，也不能核对价格口径。"})
    for code, detail in MISSING_FIELDS:
        if not inventory.get(code):
            blockers.append({"code": code.upper(), "detail": f"缺少{detail}。"})
    if stock_symbols < 1000:
        blockers.append({"code": "FULL_MARKET", "detail": f"已核对不复权日K的股票只有 {stock_symbols} 只，正式全市场至少要 1000 只。"})
    if not inventory.get("includes_delisted"):
        blockers.append({"code": "DELISTED_BARS", "detail": "终止上市股票的不复权日K还不足 30 只，不能消除幸存者偏差。"})
    exploratory = stock_symbols > 0 and stock_basis == {"RAW"} and "amount" in columns
    etf_exploratory = etf_symbols > 0 and etf_basis == {"RAW"} and "amount" in columns
    return {
        "formal_status": "BLOCKED_DATA" if blockers else "ALLOWED",
        "stock_grade": "B" if exploratory else "D",
        "etf_grade": "B" if etf_exploratory else "D",
        "exploratory_stock": exploratory,
        "exploratory_etf": etf_exploratory,
        "blockers": blockers,
        "stock_symbols": stock_symbols,
        "eligible_stock_symbols": stock_symbols,
        "etf_symbols": etf_symbols,
    }


def trailing_amount(values: Sequence[float], window: int = 20) -> List[Optional[float]]:
    """每个交易日只用截至当日的成交额。不足窗口时没有门槛。"""
    output: List[Optional[float]] = []
    for index in range(len(values)):
        if index + 1 < window:
            output.append(None)
            continue
        chunk = values[index + 1 - window:index + 1]
        if any(item is None for item in chunk):
            output.append(None)
        else:
            output.append(sum(float(item) for item in chunk) / window)
    return output


def reference_flags(listings: int, listed_dates: int, delisted_rows: int, delisted_with_bars: int, industry_rows: int, action_rows: int, stock_symbols: int, factor_symbols: int, has_amount: bool) -> Dict[str, Any]:
    return {
        "list_date": listings >= 1000 and listed_dates >= int(listings * 0.9),
        "delist_date": delisted_rows >= 50,
        "includes_delisted": delisted_with_bars >= 30,
        "industry_history": industry_rows >= 1000,
        "corporate_actions": action_rows >= 1000,
        "pit_amount": has_amount,
        "adj_factor": factor_symbols >= 1000 and stock_symbols > 0 and factor_symbols >= int(stock_symbols * 0.8),
    }


def _csv_count(path: Any, required: Sequence[str]) -> int:
    if not path.is_file():
        return 0
    frame = pd.read_csv(path, dtype=str).fillna("")
    if any(column not in frame.columns for column in required):
        return 0
    return int(len(frame))


def _eligible_stock_count(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        """
        SELECT b.symbol, COALESCE(m.name, '')
        FROM daily_bars_raw b
        LEFT JOIN symbol_meta m ON m.symbol = b.symbol
        WHERE b.security_type = 'STOCK'
        GROUP BY b.symbol
        """
    ).fetchall()
    return sum(1 for code, name in rows if eligible_stock(str(code), str(name)))


def _stored_flags(conn: sqlite3.Connection, stock_symbols: int, has_amount: bool) -> Dict[str, Any]:
    listings = listed_dates = delisted_rows = 0
    delisted_codes: List[str] = []
    if DELIST_FILE.is_file():
        frame = pd.read_csv(DELIST_FILE, dtype=str).fillna("")
        if {"code", "list_date", "delist_date"} <= set(frame.columns):
            keep = frame[frame.apply(lambda row: eligible_stock(row.get("code"), row.get("name"), row.get("exchange")), axis=1)]
            listings = int(len(keep))
            listed_dates = int((keep["list_date"] != "").sum())
            delisted = keep[keep["delist_date"] != ""]
            delisted_rows = int(len(delisted))
            delisted_codes = [str(item) for item in delisted["code"].tolist()]
    delisted_with_bars = 0
    if delisted_codes:
        marks = ",".join("?" for _ in delisted_codes)
        delisted_with_bars = int(conn.execute(
            f"SELECT COUNT(DISTINCT symbol) FROM daily_bars_raw WHERE security_type = 'STOCK' AND symbol IN ({marks})",
            delisted_codes,
        ).fetchone()[0])
    factor_symbols = 0
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "adj_factor" in tables:
        factor_symbols = int(conn.execute("SELECT COUNT(DISTINCT symbol) FROM adj_factor").fetchone()[0])
    return reference_flags(
        listings,
        listed_dates,
        delisted_rows,
        delisted_with_bars,
        _csv_count(INDUSTRY_HISTORY_FILE, ("code", "industry", "effective_date")),
        _csv_count(CORPORATE_ACTIONS_FILE, ("code", "ex_date", "action_type")),
        stock_symbols,
        factor_symbols,
        has_amount,
    )


def _basis(conn: sqlite3.Connection, security_type: str) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT price_basis FROM daily_bars_raw WHERE security_type = ?",
        (security_type,),
    ).fetchall()
    return [str(row[0] or "") for row in rows]


def inspect_store(path: Optional[Any] = None) -> Dict[str, Any]:
    store = STORE_PATH if path is None else path
    coverage = coverage_report()
    if not store.is_file():
        graded = grade_inventory({"columns": [], "stock_basis": [], "etf_basis": []})
        graded.update({"present": False, "reason": "没有研究行情库", "coverage_formal_allowed": coverage["formal_allowed"]})
        return graded
    conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(daily_bars_raw)")]
        counts = {}
        for kind in ("STOCK", "ETF"):
            symbols, rows, first, last = conn.execute(
                "SELECT COUNT(DISTINCT symbol), COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bars_raw WHERE security_type = ?",
                (kind,),
            ).fetchone()
            counts[kind] = {"symbols": int(symbols or 0), "rows": int(rows or 0), "start": first, "end": last, "basis": _basis(conn, kind)}
        index_rows = conn.execute("SELECT COUNT(*) FROM index_bars").fetchone()[0]
        eligible = _eligible_stock_count(conn)
        flags = _stored_flags(conn, eligible, "amount" in columns)
    finally:
        conn.close()
    inventory = {
        "columns": columns,
        "stock_symbols": counts["STOCK"]["symbols"],
        "eligible_stock_symbols": eligible,
        "stock_basis": counts["STOCK"]["basis"],
        "etf_symbols": counts["ETF"]["symbols"],
        "etf_basis": counts["ETF"]["basis"],
        "includes_delisted": flags["includes_delisted"],
    }
    inventory.update(flags)
    graded = grade_inventory(inventory)
    graded.update({
        "present": True,
        "stock": counts["STOCK"],
        "etf": counts["ETF"],
        "index_rows": int(index_rows or 0),
        "flags": flags,
        "coverage_formal_allowed": bool(coverage["formal_allowed"]),
        "coverage_reasons": coverage["reasons"],
        "policy_waivers": list(POLICY_WAIVERS),
        "note": "已写入的上市退市、申万行业、已实施分红送转和当日成交额会取消对应阻断。ST 和北交所不入池；停牌、指数成分、ETF 回转按用户口径不再卡门禁。",
    })
    return graded
