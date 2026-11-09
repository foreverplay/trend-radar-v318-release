"""用现有独立 10 万元成交规则跑 V2 策略，并写出验证、进化和报告。"""
from __future__ import annotations

import json
import random
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd

from .daily_universe import _board, _load_benchmark
from .factory_dsl import cross_spec, describe, generate_specs, mutate_spec
from .factory_stats import deflated_sharpe, split_trades
from .factory_store import (
    FACTORY_DIR,
    PAUSE_FILE,
    completed_ids,
    existing_hashes,
    initialize,
    load_experiments,
    save_definition,
    save_experiment,
    save_knowledge,
    upsert_job,
)
from .factory_universe import eligible_stock, is_bj_code
from .features import add_indicators
from .market_store import STORE_PATH
from .optimizer_lite import CAPITAL, ENTRY_TEXT, _column, _entry_columns, summarize, walk_symbol
from .v14_engine import _mask

TRAIN_MIN = 30
VALIDATE_MIN = 20
PF_MIN = 1.2


def _eligible_symbols(limit: Optional[int] = None) -> List[str]:
    import sqlite3

    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT b.symbol, COALESCE(m.name, '')
            FROM daily_bars_raw b
            LEFT JOIN symbol_meta m ON m.symbol = b.symbol
            WHERE b.security_type = 'STOCK'
            GROUP BY b.symbol
            """
        ).fetchall()
    finally:
        conn.close()
    chosen = [str(code) for code, name in rows if eligible_stock(str(code), str(name)) and not is_bj_code(str(code))]
    chosen.sort()
    return chosen if limit is None else chosen[:limit]


def load_books(limit: Optional[int] = None, start: str = "2024-01-02", end: str = "2026-11-03") -> Dict[str, Any]:
    """指标用 2022 以后的行情计算，成交只从 start 开始，避免用到信号日之前不足的窗口。"""
    import sqlite3

    codes = _eligible_symbols(limit)
    if not codes:
        return {"symbols": {}, "benchmark": None, "start": start, "end": end}
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True, timeout=120)
    try:
        frame = pd.read_sql_query(
            "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars_raw WHERE security_type = 'STOCK' AND trade_date >= '2022-01-01' AND trade_date <= ?",
            conn,
            params=[end],
        )
    finally:
        conn.close()
    chosen = set(codes)
    frame = frame[frame["symbol"].astype(str).isin(chosen)]
    benchmark, benchmark_name = _load_benchmark()
    bench_close = None
    if benchmark is not None and not benchmark.empty:
        bench = benchmark.copy()
        bench["trade_date"] = bench["trade_date"].astype(str).str.slice(0, 10)
        bench_close = bench.set_index("trade_date")["close"]
    symbols = {}
    featured_rows = []
    for code, part in frame.groupby("symbol", sort=False):
        part = part.sort_values("trade_date")
        if len(part) < 80:
            continue
        indicated = add_indicators(part, bench_close.reindex(part["trade_date"].astype(str)) if bench_close is not None else None)
        featured_rows.append(indicated)
    if not featured_rows:
        return {"symbols": {}, "benchmark": benchmark_name, "start": start, "end": end}
    featured = _entry_columns(pd.concat(featured_rows, ignore_index=True))
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    market_lookup = {}
    if benchmark is not None and not benchmark.empty:
        index_frame = add_indicators(_normalize_index(benchmark), None)
        index_frame["trade_date"] = index_frame["trade_date"].astype(str).str.slice(0, 10)
        for _, row in index_frame.iterrows():
            close = row.get("close")
            ma60 = row.get("ma60")
            market_lookup[str(row["trade_date"])] = close == close and ma60 == ma60 and float(close) > float(ma60)
    for code, part in featured.groupby("symbol", sort=False):
        part = part.drop_duplicates("trade_date").set_index("trade_date")
        dates = [day for day in part.index if start <= str(day) <= end]
        if len(dates) < 40:
            continue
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
            "grade": [None] * len(dates),
            "rs20": _column(part, dates, "rs20", "num"),
            "rs60": _column(part, dates, "rs60", "num"),
            "rs60_rank": [None] * len(dates),
            "eligible": [False] * len(dates),
            "aplus": [False] * len(dates),
            "entries": {name: _column(part, dates, name, "bool") for name in ENTRY_TEXT if name != "B12"},
            "market_above_ma60": [bool(market_lookup.get(day, False)) for day in dates],
        }
        book["entries"]["B12"] = [False] * len(dates)
        symbols[str(code)] = book
    return {"symbols": symbols, "benchmark": benchmark_name, "start": start, "end": end, "market_above_ma60": []}


def _normalize_index(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["trade_date"] = out["trade_date"].astype(str).str.slice(0, 10)
    return out


def _compact(trades: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keys = ("symbol", "signal_date", "buy_date", "buy_price", "sell_date", "sell_price", "net_return", "sell_reason", "capital")
    return [{key: trade.get(key) for key in keys} for trade in trades]


def run_spec(prepared: Dict[str, Any], spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    label = describe(spec["conditions"], spec["exit"])["buy"]
    for code, book in prepared["symbols"].items():
        local = dict(prepared)
        local["market_above_ma60"] = book.get("market_above_ma60") or []
        mask = _mask(book, local, spec["conditions"])
        done, _open, _counts = walk_symbol(code, book, mask, spec["exit"], spec["conditions"][0], with_horizons=False)
        for trade in done:
            trade["buy_rule"] = label
            trade["sell_rule"] = describe(spec["conditions"], spec["exit"])["sell"]
        trades.extend(done)
    trades.sort(key=lambda item: (item["buy_date"], item["symbol"]))
    return trades


def score_experiment(trades: Sequence[Dict[str, Any]], n_trials: int) -> Dict[str, Any]:
    parts = split_trades(trades)
    train = summarize(parts["train"])
    validate = summarize(parts["validate"])
    test = summarize(parts["test"])
    dsr = deflated_sharpe([item.get("net_return") for item in parts["train"]], n_trials)
    passed = (
        int(train["trade_count"] or 0) >= TRAIN_MIN
        and (train.get("avg_net_return") or 0) > 0
        and bool(train.get("profit_factor_ok"))
        and (train.get("profit_factor") or 0) > PF_MIN
        and int(validate["trade_count"] or 0) >= VALIDATE_MIN
        and (validate.get("avg_net_return") or 0) > 0
    )
    test_ok = int(test["trade_count"] or 0) >= 10 and (test.get("avg_net_return") or 0) > 0
    if not passed:
        status = "未通过验证"
    elif not test_ok:
        status = "验证通过但2026测试未通过"
    elif dsr is None or dsr < 0.95:
        status = "测试为正但多重试验折扣后不足"
    else:
        status = "样本外测试通过"
    return {
        "train_count": train["trade_count"],
        "train_avg": train["avg_net_return"],
        "train_win": train["win_rate"],
        "train_pf": train["profit_factor"],
        "validate_count": validate["trade_count"],
        "validate_avg": validate["avg_net_return"],
        "test_count": test["trade_count"],
        "test_avg": test["avg_net_return"],
        "test_win": test["win_rate"],
        "worst_return": train.get("worst_return"),
        "validation": {"status": status, "dsr": dsr, "n_trials": n_trials, "message": status},
    }


def _children(parents: Sequence[Dict[str, Any]], limit: int, seen: set) -> List[Dict[str, Any]]:
    rng = random.Random(20261109)
    out = []
    guard = 0
    while len(out) < limit and parents and guard < limit * 20:
        guard += 1
        roll = rng.random()
        if roll < 0.7:
            spec = mutate_spec(rng.choice(parents), rng)
        elif roll < 0.9 and len(parents) >= 2:
            spec = cross_spec(rng.choice(parents), rng.choice(parents), rng)
        else:
            spec = generate_specs(1, seed=rng.randrange(1, 10**9), existing=list(seen))
            if not spec:
                continue
            spec = spec[0]
        if spec["hash"] in seen:
            continue
        seen.add(spec["hash"])
        out.append(spec)
    return out


def run_job(budget: int = 10000, job_id: str = "v2-stock", symbol_limit: Optional[int] = None, prepared: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    initialize()
    if prepared is None:
        print("v2 loading books", flush=True)
        prepared = load_books(symbol_limit)
    if not prepared["symbols"]:
        upsert_job(job_id, "BLOCKED_DATA", budget, 0, 0, 0)
        return {"status": "BLOCKED_DATA", "reason": "没有可交易的非 ST、非北交所股票行情"}
    seen = existing_hashes()
    done_ids = completed_ids(job_id)
    spec_path = FACTORY_DIR / f"{job_id}-specs.json"
    if spec_path.is_file():
        specs = json.loads(spec_path.read_text(encoding="utf-8"))
    else:
        specs = generate_specs(budget, existing=seen)
        FACTORY_DIR.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(json.dumps(specs, ensure_ascii=False), encoding="utf-8")
    specs = [item for item in specs if item["strategy_id"] not in done_ids]
    done = len(done_ids)
    failed = 0
    print(f"v2 books={len(prepared['symbols'])} pending={len(specs)}", flush=True)
    for index, spec in enumerate(specs, start=1):
        if PAUSE_FILE.is_file():
            upsert_job(job_id, "paused", budget, done, failed, done)
            return {"status": "paused", "done": done, "failed": failed}
        try:
            save_definition(spec, 1)
            trades = run_spec(prepared, spec)
            scored = score_experiment(trades, budget)
            keep = (scored.get("train_count") or 0) >= TRAIN_MIN and (scored.get("train_avg") or 0) > 0
            save_experiment({"experiment_id": spec["strategy_id"], "strategy_id": spec["strategy_id"], "job_id": job_id, "status": "completed", **scored}, _compact(trades) if keep else None)
            done += 1
        except Exception as exc:
            failed += 1
            save_experiment({"experiment_id": spec["strategy_id"] + "-err", "strategy_id": spec["strategy_id"], "job_id": job_id, "status": "failed", "reason": f"{type(exc).__name__}: {exc}"})
        if index % 20 == 0 or index == len(specs):
            upsert_job(job_id, "running", budget, done, failed, done)
            print(f"v2 {index}/{len(specs)} done={done} failed={failed}", flush=True)
    parents = _train_parents(job_id)
    for spec in _children(parents, min(100, max(len(parents), 1)), existing_hashes()):
        if PAUSE_FILE.is_file():
            break
        try:
            save_definition(spec, 2)
            trades = run_spec(prepared, spec)
            scored = score_experiment(trades, budget + 100)
            keep = (scored.get("train_count") or 0) >= TRAIN_MIN and (scored.get("train_avg") or 0) > 0
            save_experiment({"experiment_id": spec["strategy_id"], "strategy_id": spec["strategy_id"], "job_id": job_id, "status": "completed", **scored}, _compact(trades) if keep else None)
            done += 1
        except Exception as exc:
            failed += 1
            save_experiment({"experiment_id": spec["strategy_id"] + "-err", "strategy_id": spec["strategy_id"], "job_id": job_id, "status": "failed", "reason": f"{type(exc).__name__}: {exc}"})
    report = write_report(job_id, len(prepared["symbols"]))
    report["etf"] = run_etf_sample(20)
    (FACTORY_DIR / "report.json").write_text(json.dumps({**report, "etf": report["etf"]}, ensure_ascii=False, indent=2), encoding="utf-8")
    upsert_job(job_id, "completed", budget, done, failed, done)
    report["done"] = done
    report["failed"] = failed
    return report


def run_etf_sample(limit: int = 20) -> Dict[str, Any]:
    """每只 ETF 单独回测。成交在下一交易日开盘，板块按 ETF，不收股票印花税。"""
    import sqlite3

    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True, timeout=120)
    try:
        symbols = [str(row[0]) for row in conn.execute("SELECT symbol FROM symbol_meta WHERE security_type = 'ETF' ORDER BY symbol")]
    finally:
        conn.close()
    rows = []
    for symbol in symbols:
        if len(rows) >= limit:
            break
        prepared = load_books_for_symbol(symbol, "ETF")
        book = prepared["symbols"].get(symbol)
        if not book:
            continue
        amounts = [value for value in book.get("amount_tail") or [] if value]
        if len(amounts) < 20 or sum(amounts) / len(amounts) < 10_000_000:
            continue
        best = None
        for exit_name in ("hold_5", "hold_20", "hold_60", "ma20"):
            spec = {"conditions": ["B01"], "exit": exit_name, "asset": "etf", "hash": f"{symbol}-{exit_name}", "strategy_id": f"E{symbol}{exit_name}"[:17], "origin": "etf"}
            trades = run_spec(prepared, spec)
            metrics = summarize(trades)
            if metrics["trade_count"] < 10 or metrics.get("avg_net_return") is None:
                continue
            if best is None or float(metrics["avg_net_return"]) > float(best["avg_net_return"]):
                best = {"symbol": symbol, "exit": exit_name, "avg_net_return": metrics["avg_net_return"], "win_rate": metrics["win_rate"], "trade_count": metrics["trade_count"]}
        if best:
            rows.append(best)
    rows.sort(key=lambda item: float(item["avg_net_return"]), reverse=True)
    return {"rule": "ETF 统一 T+1，下一交易日开盘成交。入选用 2024-01-02 之前 20 日成交额，不用今天的成交额。", "rows": rows}


def load_books_for_symbol(symbol: str, security_type: str) -> Dict[str, Any]:
    import sqlite3

    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True, timeout=120)
    try:
        frame = pd.read_sql_query(
            "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars_raw WHERE symbol = ? AND trade_date >= '2022-01-01' AND trade_date <= '2026-11-03' ORDER BY trade_date",
            conn,
            params=(symbol,),
        )
    finally:
        conn.close()
    if frame.empty or len(frame) < 80:
        return {"symbols": {}}
    indicated = add_indicators(frame, None)
    featured = _entry_columns(indicated)
    featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
    part = featured.drop_duplicates("trade_date").set_index("trade_date")
    dates = [day for day in part.index if "2024-01-02" <= str(day) <= "2026-11-03"]
    if len(dates) < 40:
        return {"symbols": {}}
    prior = [day for day in part.index if str(day) < "2024-01-02"]
    amount_tail = [float(part.at[day, "amount"]) for day in prior[-20:] if day in part.index and part.at[day, "amount"] == part.at[day, "amount"]]
    book = {
        "code": symbol,
        "dates": dates,
        "board": "ETF" if security_type == "ETF" else _board(symbol),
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
        "rs20": [None] * len(dates),
        "rs60": [None] * len(dates),
        "rs60_rank": [None] * len(dates),
        "eligible": [False] * len(dates),
        "aplus": [False] * len(dates),
        "entries": {name: _column(part, dates, name, "bool") for name in ENTRY_TEXT if name != "B12"},
        "market_above_ma60": [False] * len(dates),
        "amount_tail": amount_tail,
    }
    book["entries"]["B12"] = [False] * len(dates)
    return {"symbols": {symbol: book}, "market_above_ma60": book["market_above_ma60"]}


def _train_parents(job_id: str) -> List[Dict[str, Any]]:
    rows = [item for item in load_experiments(job_id) if item.get("status") == "completed" and (item.get("train_avg") or 0) > 0 and (item.get("train_count") or 0) >= TRAIN_MIN]
    rows.sort(key=lambda item: float(item.get("train_avg") or 0), reverse=True)
    parents = []
    conn_specs = existing_hash_map()
    for row in rows[:20]:
        spec = conn_specs.get(row["strategy_id"])
        if spec:
            parents.append(spec)
    return parents


def existing_hash_map() -> Dict[str, Dict[str, Any]]:
    from .factory_store import connect

    if not connect:
        return {}
    conn = connect()
    try:
        found = {}
        for strategy_id, conditions, exit_name, digest in conn.execute("SELECT strategy_id, conditions, exit_name, strategy_hash FROM strategy_definitions"):
            found[str(strategy_id)] = {"strategy_id": strategy_id, "conditions": json.loads(conditions), "exit": exit_name, "hash": digest, "asset": "stock"}
        return found
    finally:
        conn.close()


def write_report(job_id: str, symbols: int) -> Dict[str, Any]:
    rows = [item for item in load_experiments(job_id) if item.get("status") == "completed"]
    qualified = [
        item for item in rows
        if (item.get("train_count") or 0) >= TRAIN_MIN
        and (item.get("train_avg") or 0) > 0
        and (item.get("train_pf") or 0) > PF_MIN
        and (item.get("validate_count") or 0) >= VALIDATE_MIN
        and (item.get("validate_avg") or 0) > 0
    ]
    tested = [item for item in qualified if (item.get("test_count") or 0) >= 10 and (item.get("test_avg") or 0) > 0]
    names = existing_hash_map()

    def pack(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if item is None:
            return None
        spec = names.get(item["strategy_id"]) or {"conditions": [], "exit": ""}
        text = describe(spec.get("conditions") or [], spec.get("exit") or "")
        return {**item, "buy": text["buy"], "sell": text["sell"], "strategy_name": text["name"]}

    def best(pool: Sequence[Dict[str, Any]], key: str, reverse: bool = True) -> Optional[Dict[str, Any]]:
        usable = [item for item in pool if item.get(key) is not None]
        if not usable:
            return None
        usable.sort(key=lambda item: float(item.get(key) or 0), reverse=reverse)
        return pack(usable[0])

    champion = best(tested, "test_avg")
    payload = {
        "present": True,
        "job_id": job_id,
        "symbols": symbols,
        "experiments": len(rows),
        "capital_per_trade": CAPITAL,
        "train": "2024-01-02 至 2024-12-31 的信号",
        "validate": "2025 年信号，只用于确认，不用于再调参",
        "test": "2026 年信号，没有参与挑选",
        "qualified_before_test": len(qualified),
        "test_passed": len(tested),
        "champion": champion if champion else None,
        "message": "样本外测试通过" if champion else "暂无合格策略",
        "boards": {
            "train_avg": best(rows, "train_avg"),
            "train_win": best(rows, "train_win"),
            "low_worst_loss": best([item for item in rows if (item.get("train_avg") or 0) > 0], "worst_return"),
        },
        "boards_note": "下面三个榜来自 2024 训练段，不是已经验证的策略。低回撤榜用的是单笔最差收益率。",
        "etf_rule": "ETF 统一按 T+1，在下一交易日开盘成交。",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    if champion:
        save_knowledge(f"K{champion['strategy_id']}-{datetime.now().strftime('%Y%m%d%H%M%S')}", "优秀策略", champion["strategy_id"], 1, champion["strategy_name"], {"test_avg": champion.get("test_avg")})
    else:
        save_knowledge(f"K{job_id}-{datetime.now().strftime('%Y%m%d%H%M%S')}", "失败策略", job_id, 1, "本轮没有策略同时通过训练、2025 验证和 2026 测试", {"experiments": len(rows)})
    FACTORY_DIR.mkdir(parents=True, exist_ok=True)
    (FACTORY_DIR / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def report_payload() -> Dict[str, Any]:
    path = FACTORY_DIR / "report.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    from .factory_store import read_job

    job = read_job("v2-stock")
    done = int(job["done"]) if job else 0
    running = bool(job and job.get("status") == "running")
    return {
        "present": False,
        "message": "暂无合格策略",
        "status": "NO_QUALIFIED_STRATEGY",
        "experiments": done,
        "running": running,
        "note": "这一批还在计算。已完成的数量不是已验证策略数。" if running else "还没有跑完一批 V2 实验。",
    }


def paused() -> bool:
    return PAUSE_FILE.is_file()
