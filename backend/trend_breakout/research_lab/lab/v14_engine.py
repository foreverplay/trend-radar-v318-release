"""V1.4：独立 10 万元的大规模规则搜索、ETF 分标的研究和高收益交易反向挖掘。

不建立组合账户。没有行情的 ETF 不会被写成收益。
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import random
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from .daily_universe import RESULTS_DIR, _board, _feature_panel, _load_benchmark, build_universe_frame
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
    exit_text,
    _entry_columns,
    _num,
    _sell_fill,
    _write_json,
    blank_spec,
    frozen_reference,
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
ETF_RULE_NOTE = "全部按 T+1 处理：信号日收盘后，下一交易日开盘成交，卖出不收股票印花税，涨跌停使用诊断假设 10%。债券、黄金、跨境、货币 ETF 的当日回转还没有按品种和生效日期接入。"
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
FULL_HISTORY_MODE = "full_history_10y"
PRIOR_FULL_HISTORY_MODE = "full_history_5y"
HISTORY_YEARS = 10
LEGACY_TRAIN_VALIDATION = "legacy_train_validation"
RESEARCH_CONTRACT = (
    "最近十年完整历史行情；十年内全部符合条件的买入信号独立回测；"
    "每笔 100000 元；不做训练/验证/测试切分；不做季度冻结验证；"
    "股票排除 ST、北交所；不使用历史指数成分股筛选；停牌按 0% 涨跌幅简化；"
    "全部 ETF 按 T+1；不自动下单。"
)


def normalize_conditions(conditions: Sequence[str]) -> List[str]:
    items = sorted({str(name) for name in (conditions or []) if name})
    if "vol_1_5" in items and "vol_1_2" in items:
        items = [name for name in items if name != "vol_1_2"]
    return items


def _experiment_mode(record: Dict[str, Any]) -> str:
    mode = record.get("experiment_mode")
    if mode in {FULL_HISTORY_MODE, PRIOR_FULL_HISTORY_MODE, LEGACY_TRAIN_VALIDATION}:
        return str(mode)
    origin = str(record.get("origin") or "")
    if origin.startswith("v2") or origin.startswith("factory"):
        return LEGACY_TRAIN_VALIDATION
    return FULL_HISTORY_MODE


def _stock_records_full_history() -> List[Dict[str, Any]]:
    return [item for item in _load_dir(STOCK_DIR) if _experiment_mode(item) == FULL_HISTORY_MODE]


def yearly_breakdown(trades: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_year: Dict[str, List[Dict[str, Any]]] = {}
    for trade in trades:
        year = str(trade.get("buy_date") or "")[:4]
        if not year:
            continue
        by_year.setdefault(year, []).append(trade)
    rows = []
    for year in sorted(by_year):
        bucket = by_year[year]
        returns = [float(item.get("net_return") or 0) for item in bucket]
        nets = [float(item.get("net") or 0) for item in bucket]
        wins = sum(1 for value in returns if value > 0)
        rows.append(
            {
                "year": year,
                "trade_count": len(bucket),
                "win_rate": wins / len(bucket) if bucket else None,
                "avg_net_return": sum(returns) / len(returns) if returns else None,
                "total_net_profit": sum(nets),
            }
        )
    return rows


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
                specs.append({"asset": asset, "symbol": symbol, "conditions": normalize_conditions(combo), "exit": exit_name, "capital": CAPITAL})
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
                specs.append({"asset": asset, "symbol": symbol, "conditions": normalize_conditions(combo), "exit": exit_name, "capital": CAPITAL})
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
        spec = {"asset": asset, "symbol": symbol, "conditions": normalize_conditions(rng.sample(atoms, size)), "exit": rng.choice(exits), "capital": CAPITAL}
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
            flags = book.get("market_above_ma60")
            if not isinstance(flags, list):
                flags = prepared.get("market_above_ma60") or []
            mask = [left and i < len(flags) and bool(flags[i]) for i, left in enumerate(mask)]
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
            trade["sell_rule"] = exit_text(spec["exit"])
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

    def cycle_board(rows: List[Dict[str, Any]], short: bool) -> Dict[str, Any]:
        picked = []
        for item in rows:
            metrics = item.get("metrics") or {}
            holding = metrics.get("avg_holding_sessions")
            if holding is None:
                continue
            hf = float(holding)
            if short and hf > 20:
                continue
            if not short and hf <= 40:
                continue
            if rejection_reasons(metrics, "return"):
                continue
            picked.append(item)
        picked.sort(key=lambda item: item.get("strategy_id") or "")
        picked.sort(key=lambda item: float((item.get("metrics") or {}).get("avg_net_return") or -10**9), reverse=True)
        if not picked:
            return {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
        label = "平均持有不超过 20 个交易日" if short else "平均持有超过 40 个交易日"
        return {"status": "OK", "message": f"{label}。数字来自每笔独立 10 万元成交。", "rows": [_public(item, index + 1) for index, item in enumerate(picked[:30])]}

    return {
        "avg_net_return": pack(qualified, "avg_net_return", "return"),
        "total_net_profit": pack(qualified, "total_net_profit", "return"),
        "win_rate": pack(qualified, "win_rate", "win"),
        "payoff": pack(qualified, "payoff", "return"),
        "short_cycle": cycle_board(qualified, True),
        "long_cycle": cycle_board(qualified, False),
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


def _shift_years(day: str, years: int) -> str:
    year, month, day_n = (int(part) for part in str(day)[:10].split("-"))
    try:
        return date(year - years, month, day_n).isoformat()
    except ValueError:
        return date(year - years, month, 28).isoformat()


def _sample_symbols() -> List[str]:
    from .daily_universe import UNIVERSE_DB

    if not UNIVERSE_DB.is_file():
        return []
    conn = sqlite3.connect(f"file:{UNIVERSE_DB}?mode=ro", uri=True)
    try:
        return [str(row[0]) for row in conn.execute("SELECT DISTINCT symbol FROM historical_daily_universe ORDER BY symbol")]
    finally:
        conn.close()


def _window_bounds(symbols: Sequence[str]) -> Tuple[str, str]:
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(symbols))
        stock_end = conn.execute(
            f"SELECT MAX(trade_date) FROM daily_bars_raw WHERE security_type = 'STOCK' AND symbol IN ({marks})",
            tuple(symbols),
        ).fetchone()[0]
        index_end = conn.execute("SELECT MAX(trade_date) FROM index_bars").fetchone()[0]
    finally:
        conn.close()
    if not stock_end or not index_end:
        raise RuntimeError("行情库里没有足够的股票或指数日期")
    end = min(str(stock_end)[:10], str(index_end)[:10])
    return _shift_years(end, HISTORY_YEARS), end


def _stock_prepared() -> Dict[str, Any]:
    symbols = _sample_symbols()
    if not symbols:
        raise RuntimeError("还没有核对过的股票样本，不能把研究区间扩到十年")
    start, end = _window_bounds(symbols)
    warmup = _shift_years(start, 2)
    marks = ",".join("?" * len(symbols))
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query(
            f"""
            SELECT symbol, trade_date, open, high, low, close, volume, amount
            FROM daily_bars_raw
            WHERE security_type = 'STOCK' AND trade_date >= ? AND trade_date <= ? AND symbol IN ({marks})
            """,
            conn,
            params=(warmup, end, *symbols),
        )
        names = pd.read_sql_query(
            f"SELECT symbol, name FROM symbol_meta WHERE security_type = 'STOCK' AND symbol IN ({marks})",
            conn,
            params=tuple(symbols),
        )
    finally:
        conn.close()
    if bars.empty:
        raise RuntimeError("这批股票在十年区间里没有不复权日K")
    benchmark, benchmark_name = _load_benchmark()
    universe = build_universe_frame(bars, benchmark, start=start, end=end, names=names)
    if universe.empty:
        raise RuntimeError("十年区间没有算出股票池")
    universe["trade_date"] = universe["trade_date"].astype(str).str.slice(0, 10)
    universe["symbol"] = universe["symbol"].astype(str)
    pool = universe.drop_duplicates(["symbol", "trade_date"]).set_index(["symbol", "trade_date"])
    featured = _entry_columns(_feature_panel(bars, symbols))
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    market_lookup: Dict[str, bool] = {}
    if benchmark is not None and not getattr(benchmark, "empty", True):
        from .daily_universe import _normalize_bars
        from .features import add_indicators

        featured_index = add_indicators(_normalize_bars(benchmark), None)
        featured_index["trade_date"] = featured_index["trade_date"].astype(str).str.slice(0, 10)
        for _, row in featured_index.iterrows():
            close = _num(row.get("close"))
            ma60 = _num(row.get("ma60"))
            market_lookup[str(row["trade_date"])[:10]] = close is not None and ma60 is not None and close > ma60
    books: Dict[str, Dict[str, Any]] = {}
    for code, part in featured.groupby("symbol", sort=False):
        part = part.drop_duplicates("trade_date").set_index("trade_date")
        dates = [day for day in part.index if start <= str(day) <= end and _num(part.at[day, "close"]) is not None]
        if len(dates) < 40:
            continue
        grade, score, rs20, rs60, rank, eligible, aplus = [], [], [], [], [], [], []
        for day in dates:
            key = (str(code), day)
            if key not in pool.index:
                grade.append(None)
                score.append(None)
                rs20.append(None)
                rs60.append(None)
                rank.append(None)
                eligible.append(False)
                aplus.append(False)
                continue
            row = pool.loc[key]
            text = None if row.get("trend_grade") is None or pd.isna(row.get("trend_grade")) else str(row.get("trend_grade"))
            grade.append(text)
            score.append(_num(row.get("trend_score")))
            rs20.append(_num(row.get("rs20")))
            rs60.append(_num(row.get("rs60")))
            rank.append(_num(row.get("rs60_rank")))
            is_eligible = bool(row.get("is_eligible"))
            eligible.append(is_eligible)
            aplus.append(is_eligible and text == "A+")
        book = {
            "code": str(code),
            "dates": dates,
            "board": _board(str(code)),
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
            "days_listed": [int(part.at[day, "listed_days"]) if day in part.index else 0 for day in dates],
            "grade": grade,
            "score": score,
            "rs20": rs20,
            "rs60": rs60,
            "rs60_rank": rank,
            "eligible": eligible,
            "aplus": aplus,
            "market_above_ma60": [bool(market_lookup.get(day, False)) for day in dates],
            "entries": {name: _column(part, dates, name, "bool") for name in ENTRY_TEXT if name != "B12"},
        }
        book["entries"]["B12"] = [
            score[i] is not None and score[i] >= 80 and rs60[i] is not None and rs60[i] > 0 and rank[i] is not None and rank[i] <= 0.30
            for i in range(len(dates))
        ]
        books[str(code)] = book
    if not books:
        raise RuntimeError("十年区间里没有足够长的个股行情")
    return {
        "dates": [],
        "symbols": books,
        "market_above_ma60": [],
        "benchmark": benchmark_name,
        "data_version": "raw_store_stock_10y",
        "start": start,
        "end": end,
    }


def replay_stock_library(limit: Optional[int] = None) -> Dict[str, Any]:
    """用现有股票规则在十年区间重跑。同一规则只跑一次，已有结果则跳过。"""
    prepared = _stock_prepared()
    seen = set()
    specs: List[Dict[str, Any]] = []
    for path in sorted(STOCK_DIR.glob("V*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        spec = data.get("spec") or {}
        if spec.get("asset") not in (None, "stock"):
            continue
        conditions = normalize_conditions(spec.get("conditions") or [])
        exit_name = spec.get("exit")
        if not conditions or not exit_name:
            continue
        key = (tuple(conditions), str(exit_name))
        if key in seen:
            continue
        seen.add(key)
        specs.append({"asset": "stock", "conditions": conditions, "exit": str(exit_name), "capital": CAPITAL})
    if limit is not None:
        specs = specs[: max(0, int(limit))]
    print(
        f"v14 replay10 start {prepared.get('start')} {prepared.get('end')} specs={len(specs)} symbols={len(prepared.get('symbols') or {})}",
        flush=True,
    )
    added = 0
    skipped = 0
    for index, spec in enumerate(specs, start=1):
        digest = _hash(spec, str(prepared.get("start")), str(prepared.get("end")), str(prepared.get("data_version")))
        if (STOCK_DIR / f"{_sid(digest)}.json").is_file():
            skipped += 1
            continue
        _write_record(STOCK_DIR, prepared, spec, "replay_10y")
        added += 1
        if index % 50 == 0 or index == len(specs):
            print(f"v14 replay10 {index}/{len(specs)} added={added} skipped={skipped}", flush=True)
    if added:
        build_summary()
    return {
        "added": added,
        "skipped": skipped,
        "total": len(specs),
        "start": prepared.get("start"),
        "end": prepared.get("end"),
        "symbols": len(prepared.get("symbols") or {}),
    }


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
        "board": "ETF",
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
    spec = dict(spec)
    spec["conditions"] = normalize_conditions(spec.get("conditions") or [])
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
        "rules": {"name": f"{rule_text(spec['conditions'])} / {spec['exit']}", "buy": rule_text(spec["conditions"]), "sell": exit_text(spec["exit"]), "filter": "单标的独立10万元"},
        "metrics": result["metrics"],
        "trades": [_slim(item) for item in result["trades"]],
        "open_count": len(result["open_trades"]),
        "labels": list(LABELS) if spec.get("asset") == "stock" else ["ETF_RAW", "LISTED_SAMPLE_ONLY"],
        "start": prepared.get("start"),
        "end": prepared.get("end"),
        "benchmark": prepared.get("benchmark"),
        "experiment_mode": FULL_HISTORY_MODE if spec.get("asset") == "stock" else FULL_HISTORY_MODE,
        "research_contract": RESEARCH_CONTRACT,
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


_PAGE_SNAPSHOT_VERSION = 1
_PAGE_SNAPSHOT_FILE = V14_DIR / "page_snapshot.json"
_PAGE_SNAPSHOT_LOCK = threading.Lock()
_PAGE_SNAPSHOT_MEM: Dict[str, Any] = {"key": None, "payload": None}
_CATALOG_MEM: Dict[str, Any] = {"key": None, "rows": None}


def _stock_dir_signature() -> Tuple[int, int]:
    if not STOCK_DIR.is_dir():
        return (0, 0)
    count = 0
    latest = 0
    with os.scandir(STOCK_DIR) as entries:
        for entry in entries:
            name = entry.name
            if not name.startswith("V") or not name.endswith(".json"):
                continue
            count += 1
            stamp = entry.stat().st_mtime_ns
            if stamp > latest:
                latest = stamp
    return (count, latest)


def _read_strategy_meta(path: Path) -> Optional[Dict[str, Any]]:
    # 榜单只用指标、规则和样本区间。成交在文件后半段，整份解析会把首屏拖到几十秒。
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            head = handle.read(16384)
            marker = b'\n  "trades":'
            index = head.find(marker)
            if index < 0:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return None
                data.pop("trades", None)
                return data
            meta = json.loads(head[:index].rstrip().rstrip(b",") + b"\n}")
            handle.seek(max(0, size - 2048))
            tail = handle.read().decode("utf-8", "ignore")
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if not isinstance(meta, dict):
        return None
    footer_at = tail.rfind('"open_count"')
    footer = tail[footer_at:] if footer_at >= 0 else tail
    matched = re.search(r'"open_count":\s*(-?\d+)', footer)
    if matched and meta.get("open_count") is None:
        meta["open_count"] = int(matched.group(1))
    matched = re.search(r'"start":\s*"(\d{4}-\d{2}-\d{2})"', footer)
    if matched:
        meta["start"] = matched.group(1)
    matched = re.search(r'"end":\s*"(\d{4}-\d{2}-\d{2})"', footer)
    if matched:
        meta["end"] = matched.group(1)
    matched = re.search(r'"experiment_mode":\s*"([^"]*)"', footer)
    if matched:
        meta["experiment_mode"] = matched.group(1)
    metrics = meta.get("metrics") if isinstance(meta.get("metrics"), dict) else {}
    if meta.get("open_count") is None and metrics.get("open_count") is not None:
        meta["open_count"] = metrics.get("open_count")
    return meta


def _symbol_coverage(strategy_id: str) -> Optional[int]:
    path = STOCK_DIR / f"{strategy_id}.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    trades = raw.get("trades") or []
    return len({str(item.get("symbol")) for item in trades if isinstance(item, dict) and item.get("symbol")})


def _build_page_snapshot() -> Dict[str, Any]:
    paths: List[Path] = []
    if STOCK_DIR.is_dir():
        with os.scandir(STOCK_DIR) as entries:
            paths = [Path(entry.path) for entry in entries if entry.name.startswith("V") and entry.name.endswith(".json")]
    records: List[Dict[str, Any]] = []
    if paths:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for meta in pool.map(_read_strategy_meta, paths, chunksize=64):
                if isinstance(meta, dict) and _experiment_mode(meta) == FULL_HISTORY_MODE:
                    records.append(meta)
    boards = _boards(records)
    covered: Dict[str, Optional[int]] = {}
    for panel in boards.values():
        if not isinstance(panel, dict):
            continue
        for row in panel.get("rows") or []:
            sid = str(row.get("strategy_id") or "")
            if not sid:
                continue
            if sid not in covered:
                covered[sid] = _symbol_coverage(sid)
            if covered[sid] is not None:
                row["symbol_coverage"] = covered[sid]
    starts = [str(item.get("start") or "") for item in records if item.get("start")]
    ends = [str(item.get("end") or "") for item in records if item.get("end")]
    return {
        "version": _PAGE_SNAPSHOT_VERSION,
        "stock_strategy_count": len(records),
        "sample_start": min(starts) if starts else None,
        "sample_end": max(ends) if ends else None,
        "boards": boards,
    }


def _page_snapshot() -> Dict[str, Any]:
    signature = _stock_dir_signature()
    key = (_PAGE_SNAPSHOT_VERSION, signature)
    with _PAGE_SNAPSHOT_LOCK:
        if _PAGE_SNAPSHOT_MEM.get("key") == key and isinstance(_PAGE_SNAPSHOT_MEM.get("payload"), dict):
            return _PAGE_SNAPSHOT_MEM["payload"]
        cached = _read(_PAGE_SNAPSHOT_FILE)
        if cached.get("version") == _PAGE_SNAPSHOT_VERSION and cached.get("signature") == [signature[0], signature[1]] and isinstance(cached.get("boards"), dict):
            _PAGE_SNAPSHOT_MEM["key"] = key
            _PAGE_SNAPSHOT_MEM["payload"] = cached
            return cached
        payload = _build_page_snapshot()
        payload["signature"] = [signature[0], signature[1]]
        _write_json(_PAGE_SNAPSHOT_FILE, payload)
        _PAGE_SNAPSHOT_MEM["key"] = key
        _PAGE_SNAPSHOT_MEM["payload"] = payload
        return payload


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


def _local_etf_symbols() -> List[Tuple[str, str]]:
    if not STORE_PATH.is_file():
        return []
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT symbol, COALESCE(name, '') FROM symbol_meta WHERE security_type = 'ETF' ORDER BY symbol"
        ).fetchall()
    finally:
        conn.close()
    return [(str(symbol), str(name or symbol)) for symbol, name in rows]


def _etf_universe_note(count: int) -> str:
    return (
        f"本地研究库有 {count} 只现货 ETF 的不复权日K。"
        "退市 ETF 不在现货清单里，没有下载。"
        "没有用今天的成交额决定它们过去能不能参与。"
    )


def _etf_rule_note() -> str:
    return ETF_RULE_NOTE


def _remember_etf_strategies(symbol: str, strategy_ids: Sequence[str]) -> None:
    path = V14_DIR / "etf_strategy_index.json"
    index = _read(path)
    changed = False
    for strategy_id in strategy_ids:
        if index.get(strategy_id) != symbol:
            index[strategy_id] = symbol
            changed = True
    if changed:
        _write_json(path, index)


def _etf_strategy_file(strategy_id: str) -> Optional[Path]:
    symbol = _read(V14_DIR / "etf_strategy_index.json").get(strategy_id)
    if symbol:
        path = ETF_DIR / str(symbol) / f"{strategy_id}.json"
        if path.is_file():
            return path
    for known in KNOWN_ETF:
        path = ETF_DIR / known / f"{strategy_id}.json"
        if path.is_file():
            return path
    return None


def search_etf(baseline: int = 120, adaptive: int = 0) -> Dict[str, Any]:
    symbols = _local_etf_symbols()
    names = {symbol: name for symbol, name in symbols}
    names.update(_names())
    known_category = {"510300": "宽基ETF", "510880": "红利ETF", "515180": "红利ETF"}
    previous = {str(row.get("symbol")): row for row in (_read(V14_DIR / "etf_summary.json").get("rows") or []) if row.get("symbol")}
    rows: List[Dict[str, Any]] = []
    total = len(symbols)
    for index, (symbol, stored_name) in enumerate(symbols, start=1):
        name = names.get(symbol) or stored_name or symbol
        progress = {"running": True, "done": index - 1, "total": total, "current": symbol}
        if (ETF_DIR / symbol).is_dir() and any((ETF_DIR / symbol).glob("V*.json")) and previous.get(symbol, {}).get("present"):
            row = dict(previous[symbol])
            row["name"] = name
            rows.append(row)
            _write_etf_summary(rows, total, progress)
            continue
        try:
            prepared = _etf_prepared(symbol)
        except RuntimeError as exc:
            rows.append({"symbol": symbol, "name": name, "present": False, "reason": str(exc), "category": known_category.get(symbol, "ETF")})
            _write_etf_summary(rows, total, progress)
            continue
        folder = ETF_DIR / symbol
        specs = []
        entries = [entry for entry in ENTRY_TEXT if entry != "B12"][:10]
        for entry in entries:
            for exit_name in BASE_EXITS:
                specs.append({"asset": "etf", "symbol": symbol, "conditions": [entry], "exit": exit_name, "capital": CAPITAL})
        specs = specs[:baseline]
        if adaptive:
            etf_atoms = [atom for atom, _text in ATOMS if atom not in {"grade_A", "grade_aplus", "rs60_positive", "rs20_positive", "rs60_top30", "B12"}]
            specs.extend(random_specs(adaptive, SEED + int(symbol[-3:]), (), "etf", symbol, etf_atoms))
        existing = _existing_hashes(folder)
        added = 0
        for spec in specs:
            if _hash(spec, str(prepared["start"]), str(prepared["end"]), str(prepared["data_version"])) in existing:
                continue
            record = _write_record(folder, prepared, spec, "etf_baseline" if len(spec["conditions"]) == 1 else "etf_adaptive")
            added += 1
        _remember_etf_strategies(symbol, [path.stem for path in folder.glob("V*.json")])
        records = _load_dir(folder)
        boards = _boards(records)
        champion = (boards["avg_net_return"]["rows"] or [None])[0]
        amounts = [value for value in prepared.get("amounts") or [] if value]
        rows.append({
            "symbol": symbol,
            "name": name,
            "present": True,
            "category": known_category.get(symbol, "ETF"),
            "start": prepared["start"],
            "end": prepared["end"],
            "stored": len(records),
            "added": added,
            "amount_median": None if not amounts else float(pd.Series(amounts).median()),
            "champion": champion,
            "boards": {key: {"status": value["status"], "message": value["message"], "rows": value["rows"][:8]} for key, value in boards.items()},
            "rule_note": _etf_rule_note(),
        })
        progress["done"] = index
        _write_etf_summary(rows, total, progress)
        print(f"v14 etf {index}/{total} {symbol} stored={len(records)} added={added}", flush=True)
    progress = {"running": False, "done": total, "total": total, "current": None}
    payload = _write_etf_summary(rows, total, progress)
    build_summary()
    return payload


def _write_etf_summary(rows: List[Dict[str, Any]], total: int, progress: Dict[str, Any]) -> Dict[str, Any]:
    ordered = sorted(rows, key=lambda item: (item.get("champion") is None, -float(((item.get("champion") or {}).get("avg_net_return") or -999))))
    payload = {
        "present": True,
        "covered_symbols": [str(item.get("symbol")) for item in ordered if item.get("present")],
        "listed_local": total,
        "universe_note": _etf_universe_note(total),
        "rule_note": _etf_rule_note(),
        "search": progress,
        "rows": ordered,
    }
    _write_json(V14_DIR / "etf_summary.json", payload)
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
    stock = _stock_records_full_history()
    boards = _boards(stock)
    dates = []
    if stock:
        dates = [str(stock[0].get("start") or ""), str(stock[0].get("end") or "")]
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
        "research_mode": FULL_HISTORY_MODE,
        "research_contract": RESEARCH_CONTRACT,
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
        "total_net_profit": metrics.get("total_net_profit"),
        "median_net_return": metrics.get("median_return"),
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
    stamp = CATALOG_FILE.stat().st_mtime_ns if CATALOG_FILE.is_file() else 0
    key = (len(files), stamp)
    if _CATALOG_MEM.get("key") == key and isinstance(_CATALOG_MEM.get("rows"), list):
        return _CATALOG_MEM["rows"]
    cached = _read(CATALOG_FILE)
    if cached.get("count") == len(files) and isinstance(cached.get("rows"), list):
        _CATALOG_MEM["key"] = key
        _CATALOG_MEM["rows"] = cached["rows"]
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
    _CATALOG_MEM["key"] = (len(files), CATALOG_FILE.stat().st_mtime_ns if CATALOG_FILE.is_file() else 0)
    _CATALOG_MEM["rows"] = rows
    return rows


def filter_catalog(rows: Sequence[Dict[str, Any]], sort: str = "avg_return", hold_max: Optional[float] = None, min_win: float = 0, min_trades: int = 30, positive: bool = True, grade: str = "any", limit: int = 40) -> Dict[str, Any]:
    keys = {"annualized": "annualized_reuse", "avg_return": "avg_net_return", "win_rate": "win_rate", "payoff": "payoff", "drawdown": "worst_return", "total_profit": "total_net_profit"}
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


def library(sort: str = "avg_return", hold_max: Optional[float] = None, min_win: float = 0, min_trades: int = 30, positive: bool = True, grade: str = "any", limit: int = 40) -> Dict[str, Any]:
    rows = [row for row in load_catalog() if (row.get("strategy_id") or "").startswith("V")]
    result = filter_catalog(rows, sort, hold_max, min_win, min_trades, positive, grade, limit)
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
    fresh_etf = _read(V14_DIR / "etf_summary.json")
    if fresh_etf.get("rows"):
        data["etf"] = {
            "champion": data.get("etf", {}).get("champion") if isinstance(data.get("etf"), dict) else None,
            "rows": [
                {
                    "symbol": row.get("symbol"),
                    "name": row.get("name"),
                    "present": row.get("present"),
                    "category": row.get("category"),
                    "reason": row.get("reason"),
                    "stored": row.get("stored"),
                    "added": row.get("added"),
                    "champion": row.get("champion"),
                }
                for row in fresh_etf.get("rows") or []
            ],
            "universe_note": fresh_etf.get("universe_note"),
            "rule_note": fresh_etf.get("rule_note"),
            "search": fresh_etf.get("search"),
        }
        champions = [row.get("champion") for row in fresh_etf.get("rows") or [] if row.get("champion")]
        if champions:
            data["etf"]["champion"] = sorted(champions, key=lambda item: float(item.get("avg_net_return") or -999), reverse=True)[0]
    return data


def show(strategy_id: str) -> Dict[str, Any]:
    if not strategy_id.startswith("V") or len(strategy_id) != 17:
        return {"present": False, "reason": "不是 V1.4 策略编号"}
    data = None
    for folder in [STOCK_DIR, REVERSE_DIR]:
        path = folder / f"{strategy_id}.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            break
    if data is None:
        found = _etf_strategy_file(strategy_id)
        if found is None:
            return {"present": False, "reason": "没有这套策略"}
        data = json.loads(found.read_text(encoding="utf-8"))
    data["present"] = True
    data["recomputed"] = summarize(data.get("trades") or [])
    data["recomputed"]["total_net_profit"] = float(sum(item.get("net") or 0 for item in data.get("trades") or []))
    paced = {"metrics": data["recomputed"], "trades": data.get("trades") or []}
    _pace(paced)
    data["recomputed"]["validation_status"] = (data.get("metrics") or {}).get("validation_status")
    names = _names()
    data["names"] = {str(item.get("symbol")): names.get(str(item.get("symbol")), str(item.get("symbol"))) for item in data.get("trades") or []}
    trades = data.get("trades") or []
    data["yearly"] = yearly_breakdown(trades)
    data["experiment_mode"] = _experiment_mode(data)
    data["symbol_coverage"] = len({str(item.get("symbol")) for item in trades if item.get("symbol")})
    return data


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
            "SELECT trade_date, open, high, low, close, volume FROM daily_bars_raw WHERE symbol = ? ORDER BY trade_date",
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
    start = max(0, signal_index - 80)
    end = min(len(rows), sell_index + 21)
    bars = [
        {"trade_date": dates[i], "open": rows[i][1], "high": rows[i][2], "low": rows[i][3], "close": rows[i][4], "volume": rows[i][5]}
        for i in range(start, end)
    ]
    return {"present": True, "trade": trade, "bars": bars, "price_basis": "RAW"}


def _lite(strategy_id: str) -> Dict[str, Any]:
    path = RESULTS_DIR / "v13_lite" / "strategies" / f"{strategy_id}.json"
    if not path.is_file():
        return {"present": False, "reason": "没有这套策略"}
    data = json.loads(path.read_text(encoding="utf-8"))
    data["present"] = True
    return data


def _bar_on(value: Any) -> bool:
    if value is None:
        return False
    try:
        if pd.isna(value):
            return False
    except TypeError:
        return bool(value)
    return bool(value)


def _etf_conditions_met(bar: Dict[str, Any], conditions: Sequence[str], index_on: bool) -> bool:
    """与 ETF 回测同一套条件：最新一根 K 线是否全部满足买入条件。"""
    for name in conditions:
        if name in ENTRY_TEXT:
            if not _bar_on(bar.get(name)):
                return False
        elif name == "vol_1_2":
            value = _num(bar.get("vol_ratio_20"))
            if value is None or value < 1.2:
                return False
        elif name == "vol_1_5":
            value = _num(bar.get("vol_ratio_20"))
            if value is None or value < 1.5:
                return False
        elif name in {"rs60_positive", "rs20_positive", "rs60_top30", "grade_aplus"}:
            return False
        elif name == "grade_A":
            continue
        elif name == "index_ma60":
            if not index_on:
                return False
    return True


def _index_above_ma60() -> Dict[str, bool]:
    benchmark, _name = _load_benchmark()
    lookup: Dict[str, bool] = {}
    if benchmark is None or getattr(benchmark, "empty", True):
        return lookup
    from .features import add_indicators
    from .daily_universe import _normalize_bars

    featured = add_indicators(_normalize_bars(benchmark), None)
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    for _, row in featured.iterrows():
        close = _num(row.get("close"))
        ma60 = _num(row.get("ma60"))
        lookup[str(row["trade_date"])] = close is not None and ma60 is not None and close > ma60
    return lookup


def _etf_champion_conditions(symbol: str, strategy_id: str) -> List[str]:
    path = ETF_DIR / str(symbol) / f"{strategy_id}.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return [str(name) for name in ((data.get("spec") or {}).get("conditions") or [])]


_ETF_BUY_CACHE: Dict[str, Any] = {"key": None, "payload": None}
_ETF_BUY_LOCK = threading.Lock()


def _etf_annualized_missing(rows: List[Dict[str, Any]]) -> bool:
    return any("annualized_reuse" not in row for row in rows)


def _fill_etf_annualized(rows: List[Dict[str, Any]]) -> None:
    summary = _read(V14_DIR / "etf_summary.json")
    lookup: Dict[Tuple[str, str], Any] = {}
    for item in summary.get("rows") or []:
        champ = item.get("champion") or {}
        strategy_id = str(champ.get("strategy_id") or "")
        symbol = str(item.get("symbol") or "")
        if strategy_id:
            lookup[(strategy_id, symbol)] = champ.get("annualized_reuse")
    for row in rows:
        row["annualized_reuse"] = lookup.get((str(row.get("strategy_id") or ""), str(row.get("symbol") or "")))


def etf_champion_buy_state() -> Dict[str, Any]:
    summary_path = V14_DIR / "etf_summary.json"
    store_mtime = STORE_PATH.stat().st_mtime_ns if STORE_PATH.is_file() else 0
    summary_mtime = summary_path.stat().st_mtime_ns if summary_path.is_file() else 0
    key = (store_mtime, summary_mtime)
    with _ETF_BUY_LOCK:
        if _ETF_BUY_CACHE.get("key") == key and isinstance(_ETF_BUY_CACHE.get("payload"), dict):
            return _ETF_BUY_CACHE["payload"]
        disk = V14_DIR / "etf_buy_flags.json"
        cached = _read(disk)
        if cached.get("store_mtime") == store_mtime and cached.get("summary_mtime") == summary_mtime and isinstance(cached.get("rows"), list):
            payload = {"as_of": cached.get("as_of"), "rows": cached["rows"]}
            if _etf_annualized_missing(payload["rows"]):
                _fill_etf_annualized(payload["rows"])
                _write_json(disk, {"store_mtime": store_mtime, "summary_mtime": summary_mtime, **payload})
            _ETF_BUY_CACHE["key"] = key
            _ETF_BUY_CACHE["payload"] = payload
            return payload
        payload = _compute_etf_champion_buys()
        _write_json(disk, {"store_mtime": store_mtime, "summary_mtime": summary_mtime, **payload})
        _ETF_BUY_CACHE["key"] = key
        _ETF_BUY_CACHE["payload"] = payload
        return payload


def _compute_etf_champion_buys() -> Dict[str, Any]:
    summary = _read(V14_DIR / "etf_summary.json")
    champions = []
    for row in summary.get("rows") or []:
        champ = row.get("champion") or {}
        strategy_id = str(champ.get("strategy_id") or "")
        symbol = str(row.get("symbol") or "")
        if not row.get("present") or not strategy_id or not symbol:
            continue
        champions.append((row, champ, symbol, strategy_id))
    if not champions or not STORE_PATH.is_file():
        return {"as_of": None, "rows": []}
    symbols = sorted({symbol for _row, _champ, symbol, _strategy_id in champions})
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        frame = pd.read_sql_query(
            """
            SELECT symbol, trade_date, open, high, low, close, volume, amount FROM (
                SELECT symbol, trade_date, open, high, low, close, volume, amount,
                       ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
                FROM daily_bars_raw
                WHERE security_type = 'ETF' AND symbol IN ({})
            ) WHERE rn <= 280
            """.format(",".join("?" * len(symbols))),
            conn,
            params=symbols,
        )
    finally:
        conn.close()
    if frame.empty:
        return {"as_of": None, "rows": []}
    featured = _entry_columns(_feature_panel(frame, symbols))
    if featured.empty:
        return {"as_of": None, "rows": []}
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    featured["symbol"] = featured["symbol"].astype(str)
    last = featured.sort_values("trade_date").groupby("symbol", sort=False).tail(1)
    bars = {str(row["symbol"]): row.to_dict() for _, row in last.iterrows()}
    index_on = _index_above_ma60()
    triggered = []
    as_of = None
    for row, champ, symbol, strategy_id in champions:
        bar = bars.get(symbol)
        if not bar:
            continue
        trade_date = str(bar.get("trade_date") or "")
        if trade_date and (as_of is None or trade_date > as_of):
            as_of = trade_date
        conditions = _etf_champion_conditions(symbol, strategy_id)
        if not conditions or not _etf_conditions_met(bar, conditions, bool(index_on.get(trade_date))):
            continue
        triggered.append(
            {
                "strategy_id": strategy_id,
                "symbol": symbol,
                "name": row.get("name") or symbol,
                "entry_rule": champ.get("entry_rule"),
                "exit_rule": champ.get("exit_rule"),
                "avg_net_return": champ.get("avg_net_return"),
                "win_rate": champ.get("win_rate"),
                "annualized_reuse": champ.get("annualized_reuse"),
                "triggered": 1,
                "trade_date": trade_date,
            }
        )
    return {"as_of": as_of, "rows": triggered}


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
    return {"stock": stock, "reverse": reverse, "message": "历史寻优冠军和季度冻结验证分开。验证失败不会改叫已验证。", "experiment_mode": LEGACY_TRAIN_VALIDATION}


def overview_payload() -> Dict[str, Any]:
    snap = _page_snapshot()
    progress = _read(PROGRESS_FILE)
    etf = _read(V14_DIR / "etf_summary.json")
    universe = _universe_brief()
    catalog = load_catalog()
    return {
        "present": True,
        "research_mode": FULL_HISTORY_MODE,
        "research_contract": RESEARCH_CONTRACT,
        "sample_start": snap.get("sample_start"),
        "sample_end": snap.get("sample_end"),
        "capital_per_trade": CAPITAL,
        "stock_strategy_count": snap.get("stock_strategy_count"),
        "etf_research_count": len(etf.get("rows") or []),
        "completed_experiments": snap.get("stock_strategy_count"),
        "search_running": bool(progress.get("running")) or _lock_alive(),
        "search_progress": progress,
        "catalog_strategies": len(catalog),
        "catalog_unique_conditions": len({tuple(row.get("conditions") or []) for row in catalog}),
        "stock_universe_count": universe.get("stock_count"),
        "legacy_modes_note": "legacy_train_validation 数据仍保留，可通过 /api/research/archive/legacy 查阅，不进入主榜。",
    }


def knowledge_payload() -> Dict[str, Any]:
    reverse = _read(V14_DIR / "reverse_summary.json")
    catalog = load_catalog()
    failures = sorted(
        [row for row in catalog if row.get("avg_net_return") is not None and float(row["avg_net_return"]) <= 0],
        key=lambda item: float(item.get("avg_net_return") or 0),
    )[:25]
    hypotheses = (reverse.get("features") or [])[:12]
    return {
        "present": True,
        "research_mode": FULL_HISTORY_MODE,
        "effective_patterns": hypotheses,
        "failed_strategies": [
            {
                "strategy_id": row.get("strategy_id"),
                "buy": row.get("buy"),
                "sell": row.get("sell"),
                "trade_count": row.get("trade_count"),
                "avg_net_return": row.get("avg_net_return"),
                "reason": "平均单笔净收益不为正",
            }
            for row in failures
        ],
        "hypotheses": [item.get("text") for item in hypotheses if item.get("text")],
        "dedup": {
            "catalog_rows": len(catalog),
            "unique_condition_sets": len({tuple(row.get("conditions") or []) for row in catalog}),
            "note": "相同买入条件在生成时会去掉冗余成交量阈值（例如同时有 1.2 倍和 1.5 倍时只保留 1.5 倍）。",
        },
        "lineage": "V 编号为 full_history_10y 独立交易；更早的 full_history_5y 与 L 编号不参与主榜。",
        "reverse_method": reverse.get("method"),
    }


def unified_leaderboards(board: str = "avg_return", asset: str = "stock", limit: int = 30) -> Dict[str, Any]:
    if asset == "etf":
        data = summary_payload()
        rows = []
        for item in (data.get("etf") or {}).get("rows") or []:
            champ = item.get("champion") or {}
            if not champ.get("strategy_id"):
                continue
            rows.append(
                {
                    "rank": len(rows) + 1,
                    "strategy_id": champ.get("strategy_id"),
                    "entry_rule": champ.get("entry_rule"),
                    "exit_rule": champ.get("exit_rule"),
                    "avg_net_return": champ.get("avg_net_return"),
                    "win_rate": champ.get("win_rate"),
                    "completed_trades": champ.get("completed_trades"),
                    "symbol": item.get("symbol"),
                    "name": item.get("name"),
                    "sample_start": champ.get("sample_start"),
                    "sample_end": champ.get("sample_end"),
                }
            )
        return {"present": True, "asset": "etf", "board": board, "status": "OK" if rows else "NO_QUALIFIED_STRATEGY", "rows": rows[:limit], "message": "ETF 与个股分开排名。"}
    key_map = {
        "avg_return": "avg_net_return",
        "total_profit": "total_net_profit",
        "win_rate": "win_rate",
        "payoff": "payoff",
        "short_cycle": "short_cycle",
        "long_cycle": "long_cycle",
        "worst_loss": "avg_net_return",
    }
    mapped = key_map.get(board, "avg_net_return")
    if board == "worst_loss":
        filtered = filter_catalog(load_catalog(), "drawdown", None, 0, MIN_TRADES, True, "any", limit)
        rows = []
        for index, row in enumerate(filtered.get("rows") or []):
            rows.append(
                {
                    "rank": index + 1,
                    "strategy_id": row.get("strategy_id"),
                    "entry_rule": row.get("buy"),
                    "exit_rule": row.get("sell"),
                    "avg_net_return": row.get("avg_net_return"),
                    "median_net_return": row.get("median_net_return"),
                    "total_net_profit": row.get("avg_net_profit") and row.get("trade_count") and float(row["avg_net_profit"]) * int(row["trade_count"]),
                    "win_rate": row.get("win_rate"),
                    "payoff": row.get("payoff"),
                    "profit_factor": row.get("profit_factor"),
                    "completed_trades": row.get("trade_count"),
                    "worst_return": row.get("worst_return"),
                    "avg_holding_sessions": row.get("avg_holding_sessions"),
                }
            )
        return {"present": True, "asset": "stock", "board": board, **filtered, "rows": rows}
    boards = _page_snapshot().get("boards") or {}
    panel = boards.get(mapped) or {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
    rows = []
    for row in (panel.get("rows") or [])[:limit]:
        item = dict(row)
        if "symbol_coverage" not in item and item.get("strategy_id"):
            path = STOCK_DIR / f"{item['strategy_id']}.json"
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    raw = None
                if isinstance(raw, dict):
                    trades = raw.get("trades") or []
                    item["symbol_coverage"] = len({str(trade.get("symbol")) for trade in trades if isinstance(trade, dict) and trade.get("symbol")})
                    item["profit_factor"] = (raw.get("metrics") or {}).get("profit_factor")
                    item["median_net_return"] = (raw.get("metrics") or {}).get("median_return")
        rows.append(item)
    return {"present": True, "asset": "stock", "board": board, "research_mode": FULL_HISTORY_MODE, **panel, "rows": rows}


def archive_legacy_payload() -> Dict[str, Any]:
    from .factory_run import report_payload as factory_report
    from .optimizer_lite import summary_payload as lite_summary

    return {
        "present": True,
        "experiment_mode": LEGACY_TRAIN_VALIDATION,
        "message": "以下为历史研究模式归档，不参与 full_history_10y 主榜。",
        "v2_factory": factory_report(),
        "optimizer_lite": lite_summary(),
        "walk_forward": walk_forward_report(),
    }
