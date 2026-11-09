"""V1.4：独立 10 万元的大规模规则搜索、ETF 分标的研究和高收益交易反向挖掘。

不建立组合账户。没有行情的 ETF 不会被写成收益。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import random
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from .daily_universe import RESULTS_DIR, _board, _feature_panel, _load_benchmark
from .market_store import ETF_NAMES, STORE_PATH
from .optimizer_lite import (
    ASSUMPTIONS,
    CAPITAL,
    ENTRY_TEXT,
    EXIT_TEXT,
    LABELS,
    MIN_TRADES,
    _buy_fill,
    _column,
    _entry_columns,
    _load_context,
    _num,
    _sell_fill,
    _write_json,
    blank_spec,
    frozen_reference,
    prepare,
    rejection_reasons,
    summarize,
    trades_signaled_between,
    validation_status,
    walk_symbol,
)
from ..trading_rules_provider import commission, stamp_tax

SEED = 20261109
V14_DIR = RESULTS_DIR / "v14"
STOCK_DIR = V14_DIR / "stock" / "strategies"
ETF_DIR = V14_DIR / "etf"
REVERSE_DIR = V14_DIR / "reverse" / "strategies"
SUMMARY_FILE = V14_DIR / "summary.json"
CATALOG_FILE = V14_DIR / "catalog.json"
PROGRESS_FILE = V14_DIR / "progress.json"
LOCK_FILE = V14_DIR / "stock.lock"
KNOWN_ETF = ("510300", "510880", "515180")
# 这三只是股票或红利 ETF。成交按次日开盘，对应 T+1。
ETF_RULE_NOTE = "510300、510880、515180 按股票型或红利 ETF 的 T+1 处理：信号日收盘后，下一交易日开盘成交，卖出不收股票印花税。涨跌停使用诊断假设 10%。债券、黄金、跨境、货币 ETF 的当日回转还没有按品种和生效日期接入，也没有对应的不复权日K。"
ATOMS: List[Tuple[str, str]] = [(key, text) for key, text in ENTRY_TEXT.items()] + [
    ("vol_1_2", "成交量不低于20日均量的1.2倍"),
    ("vol_1_5", "成交量不低于20日均量的1.5倍"),
    ("rs60_positive", "RS60为正"),
    ("rs20_positive", "RS20为正"),
    ("rs60_top30", "RS60处于当日样本前30%"),
    ("index_ma60", "沪深300收盘高于自己的MA60"),
    ("grade_A", "趋势评级为A及以上"),
    ("grade_aplus", "趋势评级为A+"),
]
ATOM_TEXT = dict(ATOMS)
BASE_EXITS = ["hold_5", "hold_10", "hold_20", "hold_40", "hold_60", "hold_80", "ma20", "ma60", "atr_2", "trail_high_2", "profit_10", "trend_atr"]
_STOCK_LOCK = threading.Lock()


def _sid(digest: str) -> str:
    return "V" + digest[:16]


def _hash(spec: Dict[str, Any], start: str, end: str, version: str) -> str:
    payload = {
        "asset": spec.get("asset"),
        "symbol": spec.get("symbol"),
        "conditions": sorted(spec.get("conditions") or []),
        "exit": spec.get("exit"),
        "start": start,
        "end": end,
        "data_version": version,
        "method": "v14_independent_100000",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


FAST_EXITS = ["hold_5", "hold_10", "hold_20"]


def fast_specs(limit: int, asset: str = "stock", symbol: Optional[str] = None) -> List[Dict[str, Any]]:
    atoms = [name for name, _text in ATOMS]
    specs: List[Dict[str, Any]] = []
    for size in (1, 2, 3):
        for combo in itertools.combinations(atoms, size):
            for exit_name in FAST_EXITS:
                specs.append({"asset": asset, "symbol": symbol, "conditions": list(combo), "exit": exit_name, "capital": CAPITAL})
                if len(specs) >= limit:
                    return specs
    return specs


def grid_specs(limit: int, asset: str = "stock", symbol: Optional[str] = None) -> List[Dict[str, Any]]:
    atoms = [name for name, _text in ATOMS]
    exits = list(EXIT_TEXT)
    specs: List[Dict[str, Any]] = []
    for size in (1, 2, 3):
        for combo in itertools.combinations(atoms, size):
            for exit_name in exits:
                specs.append({"asset": asset, "symbol": symbol, "conditions": list(combo), "exit": exit_name, "capital": CAPITAL})
                if len(specs) >= limit:
                    return specs
    return specs


def random_specs(limit: int, seed: int, existing: Iterable[str] = (), asset: str = "stock", symbol: Optional[str] = None, atoms: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    atoms = list(atoms or [name for name, _text in ATOMS])
    exits = list(EXIT_TEXT)
    seen = set(existing)
    chosen = []
    guard = 0
    while len(chosen) < limit and guard < limit * 40:
        guard += 1
        size = 1 if rng.random() < 0.25 else 2 if rng.random() < 0.7 else 3
        spec = {"asset": asset, "symbol": symbol, "conditions": sorted(rng.sample(atoms, size)), "exit": rng.choice(exits), "capital": CAPITAL}
        digest = _hash(spec, "", "", "")
        if digest in seen:
            continue
        seen.add(digest)
        chosen.append(spec)
    return chosen


def rule_text(conditions: Sequence[str]) -> str:
    return " 且 ".join(ATOM_TEXT.get(name, name) for name in conditions)


def _mask(book: Dict[str, Any], prepared: Dict[str, Any], conditions: Sequence[str]) -> List[bool]:
    count = len(book["dates"])
    mask = [True] * count
    for name in conditions:
        if name in book.get("entries", {}):
            mask = [left and bool(book["entries"][name][i]) for i, left in enumerate(mask)]
        elif name == "vol_1_2":
            mask = [left and book["vol_ratio"][i] is not None and book["vol_ratio"][i] >= 1.2 for i, left in enumerate(mask)]
        elif name == "vol_1_5":
            mask = [left and book["vol_ratio"][i] is not None and book["vol_ratio"][i] >= 1.5 for i, left in enumerate(mask)]
        elif name == "rs60_positive":
            mask = [left and book["rs60"][i] is not None and book["rs60"][i] > 0 for i, left in enumerate(mask)]
        elif name == "rs20_positive":
            mask = [left and book["rs20"][i] is not None and book["rs20"][i] > 0 for i, left in enumerate(mask)]
        elif name == "rs60_top30":
            mask = [left and book["rs60_rank"][i] is not None and book["rs60_rank"][i] <= 0.30 for i, left in enumerate(mask)]
        elif name == "index_ma60":
            mask = [left and prepared["market_above_ma60"][i] for i, left in enumerate(mask)]
        elif name == "grade_A":
            mask = [left and book["eligible"][i] for i, left in enumerate(mask)]
        elif name == "grade_aplus":
            mask = [left and book["aplus"][i] for i, left in enumerate(mask)]
    return mask


def _excursions(trade: Dict[str, Any], book: Dict[str, Any]) -> Dict[str, Optional[float]]:
    dates = book["dates"]
    try:
        start = dates.index(trade["buy_date"])
        end = dates.index(trade["sell_date"])
    except ValueError:
        return {"mfe": None, "mae": None, "high_during": None, "low_during": None, "giveback": None}
    highs = [value for value in book["high"][start:end + 1] if value is not None]
    lows = [value for value in book["low"][start:end + 1] if value is not None]
    buy = float(trade["buy_price"])
    high = max(highs) if highs else None
    low = min(lows) if lows else None
    mfe = None if high is None or buy <= 0 else high / buy - 1.0
    mae = None if low is None or buy <= 0 else low / buy - 1.0
    giveback = None if mfe is None else mfe - float(trade["net_return"])
    return {"mfe": mfe, "mae": mae, "high_during": high, "low_during": low, "giveback": giveback}


def _run(prepared: Dict[str, Any], spec: Dict[str, Any], codes: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    label = rule_text(spec["conditions"])
    trades: List[Dict[str, Any]] = []
    opens = []
    chosen = codes or list(prepared["symbols"])
    for code in chosen:
        book = prepared["symbols"][code]
        done, still, _counts = walk_symbol(code, book, _mask(book, prepared, spec["conditions"]), spec["exit"], label, with_horizons=False)
        for trade in done:
            trade.update(_excursions(trade, book))
            trade["buy_rule"] = label
            trade["sell_rule"] = EXIT_TEXT.get(spec["exit"], spec["exit"])
        trades.extend(done)
        if still:
            opens.append(still)
    trades.sort(key=lambda item: (item["buy_date"], item["symbol"]))
    metrics = summarize(trades)
    metrics["total_net_profit"] = float(sum(item["net"] for item in trades))
    metrics["open_count"] = len(opens)
    later = summarize(trades_signaled_between(trades, "2025-01-01", str(prepared.get("end") or "2099-12-31")))
    metrics["oos_trade_count"] = later["trade_count"]
    metrics["oos_avg_net_return"] = later["avg_net_return"]
    metrics["oos_win_rate"] = later["win_rate"]
    metrics["validation_status"] = validation_status(metrics)
    return {"trades": trades, "open_trades": opens, "metrics": metrics}


def _slim(trade: Dict[str, Any]) -> Dict[str, Any]:
    keys = (
        "symbol", "signal_date", "buy_date", "buy_price", "quantity", "sell_signal_date", "sell_date", "sell_price",
        "buy_commission", "sell_commission", "stamp_tax", "net", "net_return", "capital", "buy_reason", "sell_reason",
        "holding_sessions", "buy_rule", "sell_rule", "mfe", "mae", "high_during", "low_during", "giveback",
    )
    return {key: trade.get(key) for key in keys}


def _public(record: Dict[str, Any], rank: Optional[int] = None) -> Dict[str, Any]:
    metrics = record.get("metrics") or {}
    rules = record.get("rules") or {}
    return {
        "rank": rank,
        "strategy_id": record.get("strategy_id"),
        "symbol": (record.get("spec") or {}).get("symbol"),
        "strategy_name": rules.get("name"),
        "entry_rule": rules.get("buy"),
        "exit_rule": rules.get("sell"),
        "avg_net_return": metrics.get("avg_net_return"),
        "median_net_return": metrics.get("median_return"),
        "total_net_profit": metrics.get("total_net_profit"),
        "avg_net_profit": metrics.get("avg_net_profit"),
        "win_rate": metrics.get("win_rate"),
        "win_rate_low": metrics.get("win_rate_low"),
        "win_rate_high": metrics.get("win_rate_high"),
        "payoff": metrics.get("payoff"),
        "profit_factor": metrics.get("profit_factor"),
        "completed_trades": metrics.get("trade_count"),
        "max_single_loss": metrics.get("max_single_loss"),
        "worst_return": metrics.get("worst_return"),
        "best_return": metrics.get("best_return"),
        "validation_status": metrics.get("validation_status"),
        "avg_holding_sessions": metrics.get("avg_holding_sessions"),
        "annualized_reuse": metrics.get("annualized_reuse"),
        "rounds_per_year": metrics.get("rounds_per_year"),
        "sample_start": record.get("start"),
        "sample_end": record.get("end"),
        "small_sample": int(metrics.get("trade_count") or 0) < MIN_TRADES,
        "initial_capital_per_trade": CAPITAL,
    }


def _pace(record: Dict[str, Any]) -> None:
    # 同一笔 10 万元卖出后立刻再做下一笔时，持有越短，单笔正收益折成的年化越高。
    metrics = record.setdefault("metrics", {})
    holds = [float(item["holding_sessions"]) for item in record.get("trades") or [] if item.get("holding_sessions") not in (None, "")]
    if not holds:
        return
    average_hold = sum(holds) / len(holds)
    metrics["avg_holding_sessions"] = average_hold
    average_return = metrics.get("avg_net_return")
    if average_return is None or average_hold <= 0:
        return
    metrics["rounds_per_year"] = 252.0 / average_hold
    metrics["annualized_reuse"] = (1.0 + float(average_return)) ** (252.0 / average_hold) - 1.0


def _is_fast(item: Dict[str, Any]) -> bool:
    if item.get("status") != "completed" or _hanging_winners(item):
        return False
    metrics = item.get("metrics") or {}
    if rejection_reasons(metrics, "win"):
        return False
    if float(metrics.get("win_rate") or 0) < 0.55:
        return False
    holding = metrics.get("avg_holding_sessions")
    return holding is not None and float(holding) <= 20


def _hanging_winners(item: Dict[str, Any]) -> bool:
    # 固定止盈只卖掉已经盈利的交易。还没达到目标的持仓如果留在外面，胜率和平均收益会被抬高。
    metrics = item.get("metrics") or {}
    open_count = int(item.get("open_count") or metrics.get("open_count") or 0)
    losses = int(metrics.get("loss_count") or 0)
    exit_name = str((item.get("spec") or {}).get("exit") or "")
    if open_count <= 0:
        return False
    return losses == 0 or exit_name.startswith("profit_")


def _fast_board(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    accepted = [item for item in records if _is_fast(item)]
    accepted.sort(key=lambda item: item.get("strategy_id") or "")
    accepted.sort(key=lambda item: float((item.get("metrics") or {}).get("annualized_reuse") or -10**9), reverse=True)
    if not accepted:
        return {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
    return {
        "status": "OK",
        "message": "胜率至少 55%，平均持有不超过 20 个交易日，平均收益为正。年化假设卖出后立刻用同一笔 10 万元再做下一笔；下一笔信号没有马上出现时，实际做不到这个年化。",
        "rows": [_public(item, index + 1) for index, item in enumerate(accepted[:12])],
    }


def _boards(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    for item in records:
        _pace(item)
    qualified = [item for item in records if item.get("status") == "completed" and not rejection_reasons(item.get("metrics") or {}, "return") and not _hanging_winners(item)]
    explore = [item for item in records if item.get("status") == "completed" and 0 < int((item.get("metrics") or {}).get("trade_count") or 0) < MIN_TRADES]

    def pack(rows: List[Dict[str, Any]], key: str, kind: str) -> Dict[str, Any]:
        accepted = []
        for item in rows:
            metrics = item.get("metrics") or {}
            if kind == "win" and rejection_reasons(metrics, "win"):
                continue
            if kind != "win" and rejection_reasons(metrics, "return"):
                continue
            accepted.append(item)
        accepted.sort(key=lambda item: item.get("strategy_id") or "")
        accepted.sort(key=lambda item: float((item.get("metrics") or {}).get(key) or -10**9), reverse=True)
        if not accepted:
            return {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
        return {"status": "OK", "message": "这些数字来自每笔独立的10万元成交。", "rows": [_public(item, index + 1) for index, item in enumerate(accepted[:30])]}

    explore.sort(key=lambda item: float((item.get("metrics") or {}).get("avg_net_return") or -10**9), reverse=True)
    return {
        "avg_net_return": pack(qualified, "avg_net_return", "return"),
        "total_net_profit": pack(qualified, "total_net_profit", "return"),
        "win_rate": pack(qualified, "win_rate", "win"),
        "fast": _fast_board(records),
        "explore": {
            "status": "OK" if explore else "NO_QUALIFIED_STRATEGY",
            "message": "交易少于30笔，只放在探索榜，不进入合格策略。",
            "rows": [_public(item, index + 1) for index, item in enumerate(explore[:20])],
        },
    }


def _names() -> Dict[str, str]:
    found = dict(ETF_NAMES)
    if not STORE_PATH.is_file():
        return found
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "symbol_meta" not in tables:
            return found
        columns = {row[1] for row in conn.execute("PRAGMA table_info(symbol_meta)")}
        if "name" not in columns:
            return found
        for symbol, name in conn.execute("SELECT symbol, name FROM symbol_meta"):
            if name:
                found[str(symbol)] = str(name)
    finally:
        conn.close()
    return found


def audit_strategy(strategy_id: str = "Ld5f4b158b6da126a") -> Dict[str, Any]:
    path = RESULTS_DIR / "v13_lite" / "strategies" / f"{strategy_id}.json"
    if not path.is_file():
        return {"present": False, "reason": "没有这套独立交易记录"}
    data = json.loads(path.read_text(encoding="utf-8"))
    trades = data.get("trades") or []
    problems = []
    by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    for trade in trades:
        if float(trade.get("capital") or 0) != CAPITAL:
            problems.append(f"{trade.get('symbol')} {trade.get('buy_date')} 本金不是100000")
        quantity = int(trade.get("quantity") or 0)
        if quantity <= 0 or quantity % 100 != 0:
            problems.append(f"{trade.get('symbol')} {trade.get('buy_date')} 股数不符合100股整数倍")
        buy_amount = quantity * float(trade["buy_price"])
        sell_amount = quantity * float(trade["sell_price"])
        buy_fee = commission(buy_amount, "diagnostic", ASSUMPTIONS)["commission"]
        sell_fee = commission(sell_amount, "diagnostic", ASSUMPTIONS)["commission"]
        tax = stamp_tax(str(trade["sell_date"]), sell_amount, True, "diagnostic", ASSUMPTIONS)["stamp_tax"]
        net = (sell_amount - sell_fee - tax) - (buy_amount + buy_fee)
        if abs(net - float(trade["net"])) > 0.05:
            problems.append(f"{trade.get('symbol')} {trade.get('buy_date')} 净利润与价格和费用不一致")
        if not (str(trade.get("signal_date")) < str(trade.get("buy_date")) < str(trade.get("sell_date"))):
            problems.append(f"{trade.get('symbol')} 买卖日期顺序不对")
        by_symbol.setdefault(str(trade["symbol"]), []).append(trade)
    for symbol, rows in by_symbol.items():
        rows.sort(key=lambda item: item["buy_date"])
        for prev, nxt in zip(rows, rows[1:]):
            if str(nxt["buy_date"]) < str(prev["sell_date"]):
                problems.append(f"{symbol} 在 {nxt['buy_date']} 出现重叠持仓")
    metrics = summarize(trades)
    stored = data.get("metrics") or {}
    same = abs(float(metrics["avg_net_return"]) - float(stored.get("avg_net_return"))) <= 1e-9 and metrics["trade_count"] == stored.get("trade_count")
    return {
        "present": True,
        "strategy_id": strategy_id,
        "trades": len(trades),
        "problems": problems[:20],
        "problem_count": len(problems),
        "recomputed_matches": same,
        "avg_net_return": metrics["avg_net_return"],
        "win_rate": metrics["win_rate"],
        "total_net_profit": float(sum(item["net"] for item in trades)),
        "capital_per_trade": CAPITAL,
        "message": "每笔成交用买入价、卖出价、股数和费用重新算过净利润。" if not problems and same else "核对没有通过。",
    }


def _stock_prepared() -> Dict[str, Any]:
    context = _load_context("2024-01-02", "2026-11-03")
    if context.get("run_status") == "blocked":
        raise RuntimeError(context.get("reason") or "股票池没有准备好")
    return prepare(context)


def _etf_prepared(symbol: str) -> Dict[str, Any]:
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        frame = pd.read_sql_query(
            "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars_raw WHERE symbol = ? AND security_type = 'ETF' ORDER BY trade_date",
            conn,
            params=(symbol,),
        )
    finally:
        conn.close()
    if frame.empty:
        raise RuntimeError(f"{symbol} 没有核对过的不复权日K")
    featured = _entry_columns(_feature_panel(frame, [symbol]))
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    part = featured.drop_duplicates("trade_date").set_index("trade_date")
    dates = [day for day in part.index if _num(part.at[day, "close"]) is not None]
    book = {
        "code": symbol,
        "board": _board(symbol),
        "dates": dates,
        "open": _column(part, dates, "open", "num"),
        "high": _column(part, dates, "high", "num"),
        "low": _column(part, dates, "low", "num"),
        "close": _column(part, dates, "close", "num"),
        "volume": _column(part, dates, "volume", "num"),
        "prev_close": _column(part, dates, "prev_close", "num"),
        "ma20": _column(part, dates, "ma20", "num"),
        "ma60": _column(part, dates, "ma60", "num"),
        "atr": _column(part, dates, "atr14", "num"),
        "vol_ratio": _column(part, dates, "vol_ratio_20", "num"),
        "days_listed": [int(part.at[day, "listed_days"]) for day in dates],
        "grade": [None] * len(dates),
        "score": [None] * len(dates),
        "rs20": [None] * len(dates),
        "rs60": [None] * len(dates),
        "rs60_rank": [None] * len(dates),
        "eligible": [True] * len(dates),
        "aplus": [False] * len(dates),
        "entries": {name: _column(part, dates, name, "bool") for name in ENTRY_TEXT if name != "B12"},
    }
    book["entries"]["B12"] = [False] * len(dates)
    benchmark, benchmark_name = _load_benchmark()
    flags = [False] * len(dates)
    if benchmark is not None and not benchmark.empty:
        from .features import add_indicators
        from .daily_universe import _normalize_bars
        featured_index = add_indicators(_normalize_bars(benchmark), None)
        featured_index["trade_date"] = featured_index["trade_date"].astype(str).str.slice(0, 10)
        lookup = {}
        for _, row in featured_index.iterrows():
            close = _num(row.get("close"))
            ma60 = _num(row.get("ma60"))
            lookup[str(row["trade_date"])] = close is not None and ma60 is not None and close > ma60
        flags = [bool(lookup.get(day, False)) for day in dates]
    amounts = _column(part, dates, "amount", "num") if "amount" in part.columns else [None] * len(dates)
    return {
        "dates": dates,
        "symbols": {symbol: book},
        "market_above_ma60": flags,
        "benchmark": benchmark_name,
        "data_version": "raw_store_etf",
        "start": dates[0],
        "end": dates[-1],
        "amounts": amounts,
    }


def _write_record(folder: Path, prepared: Dict[str, Any], spec: Dict[str, Any], origin: str) -> Dict[str, Any]:
    digest = _hash(spec, str(prepared.get("start")), str(prepared.get("end")), str(prepared.get("data_version")))
    sid = _sid(digest)
    result = _run(prepared, spec, [spec["symbol"]] if spec.get("symbol") else None)
    stored_spec = dict(spec)
    stored_spec["entry"] = (spec.get("conditions") or ["B01"])[0]
    record = {
        "strategy_id": sid,
        "hash": digest,
        "status": "completed",
        "origin": origin,
        "spec": stored_spec,
        "rules": {"name": f"{rule_text(spec['conditions'])} / {spec['exit']}", "buy": rule_text(spec["conditions"]), "sell": EXIT_TEXT.get(spec["exit"], spec["exit"]), "filter": "单标的独立10万元"},
        "metrics": result["metrics"],
        "trades": [_slim(item) for item in result["trades"]],
        "open_count": len(result["open_trades"]),
        "labels": list(LABELS) if spec.get("asset") == "stock" else ["ETF_RAW", "LISTED_SAMPLE_ONLY"],
        "start": prepared.get("start"),
        "end": prepared.get("end"),
        "benchmark": prepared.get("benchmark"),
    }
    _write_json(folder / f"{sid}.json", record)
    return record


def _load_dir(folder: Path, pattern: str = "V*.json") -> List[Dict[str, Any]]:
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob(pattern)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


def _existing_hashes(folder: Path) -> set:
    return {item.get("hash") for item in _load_dir(folder) if item.get("hash")}


def search_stock(budget: int = 10000, mode: str = "grid") -> Dict[str, Any]:
    if budget < 1 or budget > 20000:
        return {"status": "blocked", "reason": "股票搜索预算要在 1 到 20000 之间", "added": 0}
    if not _STOCK_LOCK.acquire(blocking=False):
        return {"status": "running", "started": False, "added": 0, "message": "已有一轮股票搜索在运行"}
    owned = False
    try:
        if _lock_alive():
            return {"status": "running", "started": False, "added": 0, "message": "已有一轮股票搜索在运行"}
        V14_DIR.mkdir(parents=True, exist_ok=True)
        LOCK_FILE.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        owned = True
        prepared = _stock_prepared()
        existing = _existing_hashes(STOCK_DIR)
        if mode == "fast":
            pool = fast_specs(budget + len(existing))
        elif mode == "random":
            pool = random_specs(budget * 3, SEED + 17)
        else:
            pool = grid_specs(budget + len(existing))
        specs = []
        for spec in pool:
            digest = _hash(spec, str(prepared["start"]), str(prepared["end"]), str(prepared["data_version"]))
            if digest in existing:
                continue
            existing.add(digest)
            specs.append(spec)
            if len(specs) >= budget:
                break
        added = 0
        best = None
        for index, spec in enumerate(specs, start=1):
            record = _write_record(STOCK_DIR, prepared, spec, mode)
            added += 1
            metrics = record["metrics"]
            _pace(record)
            if mode == "fast":
                better = _is_fast(record) and (best is None or float(metrics.get("annualized_reuse") or -999) > float(best.get("annualized_reuse") or -999))
            else:
                better = int(metrics.get("trade_count") or 0) >= MIN_TRADES and not _hanging_winners(record) and (best is None or float(metrics.get("avg_net_return") or -999) > float(best.get("avg_net_return") or -999))
            if better:
                best = _public(record, 1)
            if index % 50 == 0 or index == len(specs):
                _write_json(PROGRESS_FILE, {"running": True, "asset": "stock", "mode": mode, "done": index, "budget": len(specs), "added": added, "best": best, "updated_at": datetime.now().isoformat(timespec="seconds")})
                print(f"v14 stock {index}/{len(specs)} {record['strategy_id']} trades={metrics.get('trade_count')}", flush=True)
        summary = build_summary()
        _write_json(PROGRESS_FILE, {"running": False, "asset": "stock", "mode": mode, "done": added, "budget": len(specs), "added": added, "best": best, "updated_at": datetime.now().isoformat(timespec="seconds")})
        summary["added"] = added
        return summary
    finally:
        if owned and LOCK_FILE.is_file():
            LOCK_FILE.unlink()
        _STOCK_LOCK.release()


def _lock_alive() -> bool:
    if not LOCK_FILE.is_file():
        return False
    try:
        pid = int(json.loads(LOCK_FILE.read_text(encoding="utf-8")).get("pid") or 0)
        os.kill(pid, 0)
        return pid != os.getpid()
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def start_stock_search(budget: int = 10000, mode: str = "grid") -> Dict[str, Any]:
    if _lock_alive() or _STOCK_LOCK.locked():
        return {"started": False, "running": True, "message": "已有一轮股票搜索在运行"}
    thread = threading.Thread(target=search_stock, args=(budget, mode), daemon=True)
    thread.start()
    return {"started": True, "running": True, "budget": budget, "mode": mode, "message": "股票搜索已在后台运行。完成后排行榜会更新。"}


def search_etf(baseline: int = 120, adaptive: int = 0) -> Dict[str, Any]:
    names = _names()
    rows = []
    for symbol in KNOWN_ETF:
        try:
            prepared = _etf_prepared(symbol)
        except RuntimeError as exc:
            rows.append({"symbol": symbol, "name": names.get(symbol, symbol), "present": False, "reason": str(exc)})
            continue
        folder = ETF_DIR / symbol
        specs = []
        entries = [name for name in ENTRY_TEXT if name != "B12"][:10]
        for entry in entries:
            for exit_name in BASE_EXITS:
                specs.append({"asset": "etf", "symbol": symbol, "conditions": [entry], "exit": exit_name, "capital": CAPITAL})
        specs = specs[:baseline]
        if adaptive:
            etf_atoms = [name for name, _text in ATOMS if name not in {"grade_A", "grade_aplus", "rs60_positive", "rs20_positive", "rs60_top30", "B12"}]
            specs.extend(random_specs(adaptive, SEED + int(symbol[-3:]), (), "etf", symbol, etf_atoms))
        existing = _existing_hashes(folder)
        added = 0
        for spec in specs:
            if _hash(spec, str(prepared["start"]), str(prepared["end"]), str(prepared["data_version"])) in existing:
                continue
            _write_record(folder, prepared, spec, "etf_baseline" if len(spec["conditions"]) == 1 else "etf_adaptive")
            added += 1
        records = _load_dir(folder)
        boards = _boards(records)
        champion = (boards["avg_net_return"]["rows"] or [None])[0]
        amounts = [value for value in prepared.get("amounts") or [] if value]
        rows.append({
            "symbol": symbol,
            "name": names.get(symbol, symbol),
            "present": True,
            "category": "宽基ETF" if symbol == "510300" else "红利ETF",
            "start": prepared["start"],
            "end": prepared["end"],
            "stored": len(records),
            "added": added,
            "amount_median": None if not amounts else float(pd.Series(amounts).median()),
            "champion": champion,
            "boards": {key: {"status": value["status"], "message": value["message"], "rows": value["rows"][:8]} for key, value in boards.items()},
            "rule_note": ETF_RULE_NOTE,
        })
        print(f"v14 etf {symbol} stored={len(records)} added={added}", flush=True)
    payload = {
        "present": True,
        "covered_symbols": list(KNOWN_ETF),
        "universe_note": "当前研究库只有这3只ETF的不复权日K。没有下载全市场ETF，也没有用今天的成交额决定它们过去能不能参与。已退市ETF清单还没有接入。",
        "rule_note": ETF_RULE_NOTE,
        "rows": rows,
    }
    _write_json(V14_DIR / "etf_summary.json", payload)
    build_summary()
    return payload


def _parent_conditions(spec: Dict[str, Any]) -> List[str]:
    if spec.get("conditions"):
        return list(spec["conditions"])
    found = [spec.get("entry")] if spec.get("entry") in ATOM_TEXT else []
    if spec.get("vol_min") == 1.2:
        found.append("vol_1_2")
    if spec.get("vol_min") == 1.5:
        found.append("vol_1_5")
    if spec.get("rs60_positive"):
        found.append("rs60_positive")
    if spec.get("rs20_positive"):
        found.append("rs20_positive")
    if spec.get("rs60_top"):
        found.append("rs60_top30")
    if spec.get("market") == "above_ma60":
        found.append("index_ma60")
    if spec.get("min_grade") == "A+":
        found.append("grade_aplus")
    elif spec.get("min_grade") == "A":
        found.append("grade_A")
    return found[:3] or ["B01"]


def evolve(population: int = 100, generations: int = 1, seed: int = SEED) -> Dict[str, Any]:
    if population < 1 or population > 2000 or generations < 1 or generations > 20:
        return {"status": "blocked", "reason": "进化搜索每代最多2000组，最多20代", "added": 0}
    parents = []
    for record in _load_dir(RESULTS_DIR / "v13_lite" / "strategies", "L*.json") + _load_dir(STOCK_DIR):
        metrics = record.get("metrics") or {}
        if int(metrics.get("trade_count") or 0) < MIN_TRADES:
            continue
        parents.append({"conditions": _parent_conditions(record.get("spec") or {}), "exit": (record.get("spec") or {}).get("exit") or "hold_60", "avg": metrics.get("avg_net_return") or -1})
    if len(parents) < 2:
        return {"status": "blocked", "reason": "可繁殖的父代少于2套", "added": 0}
    parents.sort(key=lambda item: float(item["avg"]), reverse=True)
    prepared = _stock_prepared()
    rng = random.Random(seed)
    atoms = [name for name, _text in ATOMS]
    existing = _existing_hashes(STOCK_DIR)
    added = 0
    for generation in range(generations):
        made = 0
        guard = 0
        while made < population and guard < population * 30:
            guard += 1
            left = parents[rng.randrange(min(20, len(parents)))]
            right = parents[rng.randrange(len(parents))]
            mixed = []
            for name in list(left["conditions"]) + list(right["conditions"]):
                if name not in mixed:
                    mixed.append(name)
            if rng.random() < 0.35 and mixed:
                mixed[rng.randrange(len(mixed))] = rng.choice(atoms)
            if rng.random() < 0.2:
                extra = rng.choice(atoms)
                if extra not in mixed and len(mixed) < 3:
                    mixed.append(extra)
            spec = {"asset": "stock", "symbol": None, "conditions": mixed[:3], "exit": right["exit"] if rng.random() < 0.5 else left["exit"], "capital": CAPITAL}
            digest = _hash(spec, str(prepared["start"]), str(prepared["end"]), str(prepared["data_version"]))
            if digest in existing:
                continue
            existing.add(digest)
            _write_record(STOCK_DIR, prepared, spec, f"evolve_g{generation + 1}")
            made += 1
            added += 1
        print(f"v14 evolve generation {generation + 1} added={made}", flush=True)
    summary = build_summary()
    summary["added"] = added
    return summary


def reverse_mine(thresholds: Sequence[float] = (0.05, 0.10, 0.20, 0.30), holds: Sequence[int] = (5, 10, 20, 40, 60, 120)) -> Dict[str, Any]:
    prepared = _stock_prepared()
    feature_names = [name for name, _text in ATOMS if name not in {"grade_A", "grade_aplus"}]
    high_hits = {name: 0 for name in feature_names}
    base_hits = {name: 0 for name in feature_names}
    high_count = 0
    base_count = 0
    examples = []
    for book in prepared["symbols"].values():
        dates = book["dates"]
        masks = {name: _mask(book, prepared, [name]) for name in feature_names}
        for hold in holds:
            for index in range(len(dates) - hold - 2):
                board = book.get("board") or _board(book["code"])
                buy_fill, _buy_reason = _buy_fill(dates[index + 1], book["prev_close"][index + 1], book["open"][index + 1], book["volume"][index + 1], board, book["days_listed"][index + 1])
                sell_index = index + 1 + hold
                if buy_fill is None:
                    continue
                sell_fill, _sell_reason = _sell_fill(dates[sell_index], book["prev_close"][sell_index], book["open"][sell_index], book["volume"][sell_index], buy_fill["quantity"], board, book["days_listed"][sell_index])
                if sell_fill is None:
                    continue
                net = ((CAPITAL - buy_fill["debit"]) + sell_fill["proceeds"]) - CAPITAL
                net_return = net / CAPITAL
                if dates[index] >= "2025-01-01":
                    continue
                active = [name for name in feature_names if masks[name][index]]
                base_count += 1
                for name in active:
                    base_hits[name] += 1
                if net_return < 0.10:
                    continue
                high_count += 1
                for name in active:
                    high_hits[name] += 1
                if len(examples) < 12 and net_return >= 0.20:
                    examples.append({"symbol": book["code"], "signal_date": dates[index], "hold": hold, "net_return": net_return, "features": active[:6]})
    lifts = []
    for name in feature_names:
        base_rate = base_hits[name] / base_count if base_count else 0
        high_rate = high_hits[name] / high_count if high_count else 0
        lift = high_rate / base_rate if base_rate else None
        if lift is not None and high_hits[name] >= 30:
            lifts.append({"condition": name, "text": ATOM_TEXT[name], "lift": lift, "high_count": high_hits[name], "high_rate": high_rate, "base_rate": base_rate})
    lifts.sort(key=lambda item: item["lift"], reverse=True)
    chosen = [item["condition"] for item in lifts[:6]]
    specs = []
    for name in chosen:
        for exit_name in ("hold_10", "hold_20", "hold_40", "hold_60", "ma20", "atr_2"):
            specs.append({"asset": "stock", "symbol": None, "conditions": [name], "exit": exit_name, "capital": CAPITAL})
    for left, right in itertools.combinations(chosen[:4], 2):
        for exit_name in ("hold_20", "hold_60", "ma20"):
            specs.append({"asset": "stock", "symbol": None, "conditions": [left, right], "exit": exit_name, "capital": CAPITAL})
    existing = _existing_hashes(REVERSE_DIR)
    added = 0
    for spec in specs:
        digest = _hash(spec, str(prepared["start"]), str(prepared["end"]), str(prepared["data_version"]))
        if digest in existing:
            continue
        _write_record(REVERSE_DIR, prepared, spec, "reverse")
        added += 1
    records = _load_dir(REVERSE_DIR)
    boards = _boards(records)
    usable = [item for item in records if not _hanging_winners(item)]
    oos = frozen_reference(usable, prepared["dates"]) if usable else {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略"}
    payload = {
        "present": True,
        "method": "特征只根据 2025-01-01 之前的信号日统计。标签是次日开盘买入、固定持有期卖出后的净收益达到 10%。2025 年以后的行情没有参与挑选条件。",
        "thresholds": list(thresholds),
        "holds": list(holds),
        "forward_samples": base_count,
        "high_samples": high_count,
        "features": lifts[:12],
        "examples": examples,
        "added": added,
        "champion": (boards["avg_net_return"]["rows"] or [None])[0],
        "boards": boards,
        "oos": {"status": oos.get("status"), "message": oos.get("message"), "pooled": oos.get("pooled"), "note": oos.get("note")},
        "labels": list(LABELS),
    }
    _write_json(V14_DIR / "reverse_summary.json", payload)
    build_summary()
    print(f"v14 reverse high={high_count} rules={added}", flush=True)
    return payload


def _read(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def build_summary() -> Dict[str, Any]:
    stock = _load_dir(STOCK_DIR)
    boards = _boards(stock)
    dates = []
    if stock:
        dates = [str(stock[0].get("start") or "2024-01-02"), str(stock[0].get("end") or "2026-11-03")]
    usable = [item for item in stock if not _hanging_winners(item)]
    oos = frozen_reference(usable, dates) if usable else {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "note": "股票大规模搜索还没有完成。"}
    fast_records = [item for item in stock if _is_fast(item)]
    fast_oos = frozen_reference(fast_records, dates) if fast_records else {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "note": "没有符合高频条件的策略。"}
    by_id = {item.get("strategy_id"): item for item in stock}
    for report in (oos, fast_oos):
        for quarter in report.get("quarters") or []:
            source = by_id.get(quarter.get("strategy_id")) or {}
            rules = source.get("rules") or {}
            if rules:
                quarter["entry_label"] = rules.get("buy")
                quarter["exit_label"] = rules.get("sell")
        source = by_id.get(report.get("strategy_id")) or {}
        if source.get("rules"):
            report["entry_rule"] = source["rules"].get("buy")
            report["exit_rule"] = source["rules"].get("sell")
    etf = _read(V14_DIR / "etf_summary.json")
    reverse = _read(V14_DIR / "reverse_summary.json")
    champions = [row.get("champion") for row in etf.get("rows") or [] if row.get("champion")]
    etf_best = None
    if champions:
        etf_best = sorted(champions, key=lambda item: float(item.get("avg_net_return") or -999), reverse=True)[0]
    summary = {
        "present": True,
        "labels": list(LABELS),
        "capital_per_trade": CAPITAL,
        "stock": {
            "stored": len(stock),
            "boards": boards,
            "champion": (boards["avg_net_return"]["rows"] or [None])[0],
            "fast_champion": (boards.get("fast") or {}).get("rows", [None])[0] if (boards.get("fast") or {}).get("rows") else None,
            "win_champion": (boards["win_rate"]["rows"] or [None])[0],
            "profit_champion": (boards["total_net_profit"]["rows"] or [None])[0],
            "oos": _compact_oos(oos),
            "fast_oos": _compact_oos(fast_oos),
        },
        "etf": {"champion": etf_best, "rows": etf.get("rows") or [], "universe_note": etf.get("universe_note"), "rule_note": etf.get("rule_note")},
        "reverse": {"champion": reverse.get("champion"), "features": reverse.get("features") or [], "oos": reverse.get("oos"), "method": reverse.get("method"), "high_samples": reverse.get("high_samples"), "forward_samples": reverse.get("forward_samples")},
        "progress": _read(PROGRESS_FILE),
        "searched_at": datetime.now().isoformat(timespec="seconds"),
    }
    _write_json(SUMMARY_FILE, summary)
    return summary


def _compact_oos(oos: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": oos.get("status"),
        "message": oos.get("message"),
        "pooled": oos.get("pooled"),
        "note": oos.get("note"),
        "quarters": [
            {
                "quarter": item.get("quarter"),
                "status": item.get("status"),
                "buy": item.get("entry_label"),
                "sell": item.get("exit_label"),
                "test_trade_count": item.get("test_trade_count"),
                "test_avg_net_return": item.get("test_avg_net_return"),
                "test_win_rate": item.get("test_win_rate"),
            }
            for item in oos.get("quarters") or []
        ],
    }


def _catalog_row(data: Dict[str, Any]) -> Dict[str, Any]:
    metrics = data.get("metrics") or {}
    spec = data.get("spec") or {}
    rules = data.get("rules") or {}
    holding = metrics.get("avg_holding_sessions")
    average = metrics.get("avg_net_return")
    annualized = None
    rounds = None
    if holding not in (None, "") and average is not None and float(holding) > 0:
        rounds = 252.0 / float(holding)
        annualized = (1.0 + float(average)) ** rounds - 1.0
    probe = {"metrics": metrics, "open_count": data.get("open_count"), "spec": spec}
    return {
        "strategy_id": data.get("strategy_id"),
        "conditions": list(spec.get("conditions") or []),
        "exit": spec.get("exit"),
        "buy": rules.get("buy"),
        "sell": rules.get("sell"),
        "trade_count": metrics.get("trade_count"),
        "win_rate": metrics.get("win_rate"),
        "avg_net_return": average,
        "avg_net_profit": metrics.get("avg_net_profit"),
        "profit_factor": metrics.get("profit_factor"),
        "payoff": metrics.get("payoff"),
        "worst_return": metrics.get("worst_return"),
        "max_single_loss": metrics.get("max_single_loss"),
        "avg_holding_sessions": holding,
        "annualized_reuse": annualized,
        "rounds_per_year": rounds,
        "open_count": data.get("open_count") or metrics.get("open_count") or 0,
        "loss_count": metrics.get("loss_count") or 0,
        "validation_status": metrics.get("validation_status"),
        "hanging": _hanging_winners(probe),
    }


def load_catalog() -> List[Dict[str, Any]]:
    files = list(STOCK_DIR.glob("V*.json")) if STOCK_DIR.is_dir() else []
    cached = _read(CATALOG_FILE)
    if cached.get("count") == len(files) and isinstance(cached.get("rows"), list):
        return cached["rows"]
    rows = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            rows.append(_catalog_row(data))
    _write_json(CATALOG_FILE, {"count": len(files), "rows": rows})
    return rows


def filter_catalog(rows: Sequence[Dict[str, Any]], sort: str = "annualized", hold_max: Optional[float] = None, min_win: float = 0, min_trades: int = 30, positive: bool = True, grade: str = "any", limit: int = 40) -> Dict[str, Any]:
    keys = {"annualized": "annualized_reuse", "avg_return": "avg_net_return", "win_rate": "win_rate", "payoff": "payoff", "drawdown": "worst_return"}
    key = keys.get(sort, "annualized_reuse")
    chosen = []
    for row in rows:
        if row.get("hanging"):
            continue
        if int(row.get("trade_count") or 0) < int(min_trades):
            continue
        if positive and (row.get("avg_net_return") is None or float(row["avg_net_return"]) <= 0):
            continue
        if min_win and (row.get("win_rate") is None or float(row["win_rate"]) < float(min_win)):
            continue
        if hold_max and (row.get("avg_holding_sessions") is None or float(row["avg_holding_sessions"]) > float(hold_max)):
            continue
        if row.get(key) is None:
            continue
        conditions = row.get("conditions") or []
        has_grade = "grade_A" in conditions or "grade_aplus" in conditions
        if grade == "A" and not has_grade:
            continue
        if grade == "none" and has_grade:
            continue
        chosen.append(row)
    chosen.sort(key=lambda item: item.get("strategy_id") or "")
    chosen.sort(key=lambda item: float(item.get(key) or 0), reverse=True)
    notes = {
        "annualized": "按卖出后立刻再用同一笔 10 万元折算的年化从高到低。下一笔信号没有马上出现时，实际账户做不到这个年化。",
        "avg_return": "按单笔平均净收益率从高到低。持有越久，同样的单笔收益折成年化越低。",
        "win_rate": "按胜率从高到低。胜率高不代表每笔赚得多。",
        "payoff": "按盈亏比从高到低。盈亏比是平均盈利除以平均亏损的绝对值。",
        "drawdown": "按单笔最差净收益率从轻到重。这是一笔交易里亏得最多的幅度，不是多只股票共用一个账户的净值回撤。",
    }
    return {"matched": len(chosen), "rows": chosen[: max(1, min(int(limit), 100))], "sort": sort if sort in keys else "annualized", "note": notes.get(sort, notes["annualized"])}


def _universe_brief() -> Dict[str, Any]:
    names = []
    if STORE_PATH.is_file():
        conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "symbol_meta" in tables:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(symbol_meta)")}
                industry = "industry_name" if "industry_name" in columns else "NULL"
                query = f"SELECT symbol, name, {industry} FROM symbol_meta WHERE security_type = 'STOCK' ORDER BY symbol"
                names = [{"symbol": str(symbol), "name": str(name or symbol), "industry": industry_name} for symbol, name, industry_name in conn.execute(query)]
        finally:
            conn.close()
    last_day = None
    eligible = None
    from .daily_universe import UNIVERSE_DB
    if UNIVERSE_DB.is_file():
        conn = sqlite3.connect(f"file:{UNIVERSE_DB}?mode=ro", uri=True)
        try:
            last_day = conn.execute("SELECT MAX(trade_date) FROM historical_daily_universe").fetchone()[0]
            if last_day:
                eligible = conn.execute("SELECT COUNT(*) FROM historical_daily_universe WHERE trade_date = ? AND is_eligible = 1", (last_day,)).fetchone()[0]
        finally:
            conn.close()
    count = len(names)
    note = (
        f"不是全市场 A 股，也不是每个交易日全部 A 评级股票。研究库只有 {count} 只核对过不复权日K的股票，"
        "名称集中在银行、煤炭、电力、高速和运营商。买入条件写了“趋势评级为A及以上”或“A+”时，才按当天评级过滤；没写的规则，这批股票里技术条件成立就会买。"
    )
    if last_day is not None and eligible is not None:
        note += f"{last_day} 当天这 {count} 只里达到 A 或 A+ 的是 {int(eligible)} 只。"
    return {"stock_count": count, "last_day": last_day, "eligible_last_day": eligible, "note": note, "names": names}


def library(sort: str = "annualized", hold_max: Optional[float] = None, min_win: float = 0, min_trades: int = 30, positive: bool = True, grade: str = "any", limit: int = 40) -> Dict[str, Any]:
    result = filter_catalog(load_catalog(), sort, hold_max, min_win, min_trades, positive, grade, limit)
    result["universe"] = _universe_brief()
    result["excluded"] = "固定止盈但还有未平仓亏损的策略不进入这个筛选。"
    return result


def summary_payload() -> Dict[str, Any]:
    data = _read(SUMMARY_FILE)
    if not data:
        data = {"present": False, "message": "还没有 V1.4 搜索结果。", "labels": list(LABELS)}
    data["progress"] = _read(PROGRESS_FILE)
    data["running"] = bool(data["progress"].get("running")) or _lock_alive()
    from .market_store import ETF_CACHE_FILE
    data["etf_cache"] = _read(ETF_CACHE_FILE)
    return data


def show(strategy_id: str) -> Dict[str, Any]:
    if not strategy_id.startswith("V") or len(strategy_id) != 17:
        return {"present": False, "reason": "不是 V1.4 策略编号"}
    for folder in [STOCK_DIR, REVERSE_DIR, *[ETF_DIR / symbol for symbol in KNOWN_ETF]]:
        path = folder / f"{strategy_id}.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            data["present"] = True
            data["recomputed"] = summarize(data.get("trades") or [])
            data["recomputed"]["total_net_profit"] = float(sum(item.get("net") or 0 for item in data.get("trades") or []))
            paced = {"metrics": data["recomputed"], "trades": data.get("trades") or []}
            _pace(paced)
            data["recomputed"]["validation_status"] = (data.get("metrics") or {}).get("validation_status")
            names = _names()
            data["names"] = {str(item.get("symbol")): names.get(str(item.get("symbol")), str(item.get("symbol"))) for item in data.get("trades") or []}
            return data
    return {"present": False, "reason": "没有这套策略"}


def chart(strategy_id: str, symbol: str, buy_date: str) -> Dict[str, Any]:
    data = show(strategy_id) if strategy_id.startswith("V") else _lite(strategy_id)
    if not data.get("present"):
        return data
    trade = next((item for item in data.get("trades") or [] if str(item.get("symbol")) == symbol and str(item.get("buy_date")) == buy_date), None)
    if trade is None:
        return {"present": False, "reason": "没有这笔交易"}
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT trade_date, open, high, low, close FROM daily_bars_raw WHERE symbol = ? ORDER BY trade_date",
            (symbol,),
        ).fetchall()
    finally:
        conn.close()
    dates = [str(row[0])[:10] for row in rows]
    if buy_date not in dates:
        return {"present": False, "reason": "行情里没有这个买入日", "trade": trade}
    buy_index = dates.index(buy_date)
    sell_date = str(trade.get("sell_date"))
    sell_index = dates.index(sell_date) if sell_date in dates else buy_index
    signal = str(trade.get("signal_date") or buy_date)
    signal_index = dates.index(signal) if signal in dates else buy_index
    start = max(0, signal_index - 20)
    end = min(len(rows), sell_index + 11)
    bars = [{"trade_date": dates[i], "open": rows[i][1], "high": rows[i][2], "low": rows[i][3], "close": rows[i][4]} for i in range(start, end)]
    return {"present": True, "trade": trade, "bars": bars, "price_basis": "RAW"}


def _lite(strategy_id: str) -> Dict[str, Any]:
    path = RESULTS_DIR / "v13_lite" / "strategies" / f"{strategy_id}.json"
    if not path.is_file():
        return {"present": False, "reason": "没有这套策略"}
    data = json.loads(path.read_text(encoding="utf-8"))
    data["present"] = True
    return data


def etf_show(symbol: str) -> Dict[str, Any]:
    payload = _read(V14_DIR / "etf_summary.json")
    row = next((item for item in payload.get("rows") or [] if item.get("symbol") == symbol), None)
    if row is None:
        return {"present": False, "reason": f"{symbol} 还没有独立策略结果"}
    row["present"] = True
    return row


def leaderboard(asset: str, metric: str) -> Dict[str, Any]:
    data = summary_payload()
    if asset == "etf":
        rows = []
        for item in (data.get("etf") or {}).get("rows") or []:
            champ = item.get("champion") or {}
            rows.append({"symbol": item.get("symbol"), "name": item.get("name"), "category": item.get("category"), "strategy_id": champ.get("strategy_id"), "entry_rule": champ.get("entry_rule"), "exit_rule": champ.get("exit_rule"), "avg_net_return": champ.get("avg_net_return"), "win_rate": champ.get("win_rate"), "completed_trades": champ.get("completed_trades")})
        return {"status": "OK" if rows else "NO_QUALIFIED_STRATEGY", "asset": "etf", "rows": rows, "message": (data.get("etf") or {}).get("universe_note")}
    key = {"avg_net_return": "avg_net_return", "win_rate": "win_rate", "total_net_profit": "total_net_profit", "annualized": "fast", "fast": "fast"}.get(metric)
    if key is None:
        return {"status": "blocked", "reason": "metric 只接受 avg_net_return、win_rate、total_net_profit、annualized"}
    board = ((data.get("stock") or {}).get("boards") or {}).get(key) or {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
    board["asset"] = "stock"
    return board


def walk_forward_report() -> Dict[str, Any]:
    data = summary_payload()
    stock = (data.get("stock") or {}).get("oos") or {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略"}
    reverse = (data.get("reverse") or {}).get("oos") or {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略"}
    return {"stock": stock, "reverse": reverse, "message": "历史寻优冠军和季度冻结验证分开。验证失败不会改叫已验证。"}
