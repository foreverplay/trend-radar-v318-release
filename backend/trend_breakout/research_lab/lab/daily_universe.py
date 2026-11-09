"""每个历史交易日单独生成趋势 A 级股票池，并据此连续回测。"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from ..execution_loop import run_execution
from .features import add_indicators, entry_state, mark_patterns
from .historical_trend import (
    TREND_V1,
    UniverseError,
    _score_v1,
    assign_grade,
    grade_at_least,
    require_historical_universe,
)
from .market_store import STORE_PATH
from .metrics import compute_metrics
from .paths import DATA_DIR, RESULTS_DIR

UNIVERSE_DB = DATA_DIR / "historical_daily_universe.sqlite"
SUMMARY_FILE = RESULTS_DIR / "universe_summary.json"
LABELS = ("LIMITED_UNIVERSE", "SURVIVORSHIP_BIASED")

ENTRIES = {
    "B01": "收盘价从 MA20 下方转到上方",
    "B05": "收盘价突破前20日最高价，且成交量不低于20日均量的1.3倍",
    "B06": "收盘价突破前40日最高价，且成交量不低于20日均量的1.3倍",
    "B08": "趋势中的 MA20 回踩后重新转强",
}
EXITS = {
    "grade": "趋势评级跌破 A 级后退出",
    "trend": "收盘跌破 MA60，或连续两日收盘低于 MA20 后退出",
    "atr": "初始止损为信号日收盘价减 2 倍 ATR，之后只上移，下一日最低价触发",
    "trend_atr": "趋势破坏或上移后的 ATR 止损任一成立后退出",
    "hold_5": "持有 5 个交易日后退出",
    "hold_10": "持有 10 个交易日后退出",
    "hold_20": "持有 20 个交易日后退出",
    "hold_40": "持有 40 个交易日后退出",
    "hold_60": "持有 60 个交易日后退出",
}
STRUCTURAL_REASONS = {"尚未上市", "已退市", "当日为风险警示", "截至当日的交易日不足", "指标不足", "当日没有行情"}


def build_universe_frame(
    bars: pd.DataFrame,
    benchmark: pd.DataFrame,
    *,
    start: str,
    end: str,
    min_grade: str = "A",
    names: Optional[pd.DataFrame] = None,
    list_dates: Optional[Dict[str, str]] = None,
    delist_dates: Optional[Dict[str, str]] = None,
    st_rows: Optional[pd.DataFrame] = None,
    industry_history: Optional[pd.DataFrame] = None,
    scoring_config: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    config = scoring_config or TREND_V1
    prices = _normalize_bars(bars)
    bench = _normalize_bars(benchmark) if benchmark is not None and not benchmark.empty else pd.DataFrame()
    bench = bench[bench["trade_date"] <= end] if not bench.empty else bench
    bench_close = None if bench.empty else bench.drop_duplicates("trade_date").set_index("trade_date")["close"]
    parts = []
    for symbol, part in prices.groupby("symbol", sort=False):
        featured = mark_patterns(add_indicators(part, bench_close)).reset_index(drop=True)
        featured["symbol"] = str(symbol)
        featured["listed_sessions"] = featured.index + 1
        parts.append(featured)
    if not parts:
        return pd.DataFrame()
    panel = pd.concat(parts, ignore_index=True)
    panel = panel[(panel["trade_date"] >= start) & (panel["trade_date"] <= end)].copy()
    panel["rs60_rank"] = panel.groupby("trade_date")["rs60"].rank(ascending=False, pct=True, method="average")
    name_map = {} if names is None or names.empty else dict(zip(names["symbol"].astype(str), names["name"]))
    rows = []
    for record in panel.to_dict("records"):
        symbol = str(record["symbol"])
        trade_date = str(record["trade_date"])
        rank = record.get("rs60_rank")
        score, _parts = _score_from_config(record, rank, config)
        grade = assign_grade(score, config)
        listed = None if list_dates is None else list_dates.get(symbol)
        delisted = None if delist_dates is None else delist_dates.get(symbol)
        status = _st_on(st_rows, symbol, trade_date)
        industry = None
        if industry_history is not None and "effective_date" in industry_history.columns:
            industry = _industry_on(industry_history, symbol, trade_date)
        reason = _exclude(record, grade, min_grade, listed, delisted, status, int(config["min_listed_sessions"]))
        raw_name = name_map.get(symbol)
        display_name = None if raw_name is None or pd.isna(raw_name) else str(raw_name)
        rows.append({
            "trade_date": trade_date,
            "symbol": symbol,
            "name": display_name,
            "name_basis": None if display_name is None else "current_snapshot_not_used_for_eligibility",
            "industry": industry,
            "trend_score": score,
            "trend_grade": grade,
            "rs20": _finite(record.get("rs20")),
            "rs60": _finite(record.get("rs60")),
            "rs60_rank": _finite(rank),
            "adx14": _finite(record.get("adx14")),
            "atr_percent": _finite(record.get("atr_percent")),
            "volume_ratio": _finite(record.get("vol_ratio_20")),
            "amount_ma20": _finite(record.get("amount_ma20")),
            "entry_state": entry_state(pd.Series(record)),
            "is_eligible": reason is None,
            "exclusion_reason": reason,
            "st_status": status,
            "config_version": config["config_version"],
        })
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    version = _data_version(frame, config)
    frame["data_version"] = version
    frame["pool_scope"] = "historical_daily"
    frame["min_grade"] = min_grade
    return frame.sort_values(["trade_date", "symbol"]).reset_index(drop=True)


def build_verified_sample(start: str, end: str, min_grade: str = "A") -> Dict[str, Any]:
    if not STORE_PATH.is_file():
        return {"present": False, "message": "还没有核对过的不复权行情。"}
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query(
            "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars_raw WHERE security_type = 'STOCK'",
            conn,
        )
        names = pd.read_sql_query("SELECT symbol, name FROM symbol_meta WHERE security_type = 'STOCK'", conn)
    finally:
        conn.close()
    benchmark, benchmark_name = _load_benchmark()
    frame = build_universe_frame(bars, benchmark, start=start, end=end, min_grade=min_grade, names=names)
    if frame.empty:
        return {"present": False, "message": "这个区间没有算出股票池。"}
    _write_db(frame, start, end, min_grade, benchmark_name)
    summary = _summarize(frame, start, end, min_grade, benchmark_name)
    SUMMARY_FILE.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY_FILE.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def show_universe(trade_date: str, min_grade: str = "A") -> Dict[str, Any]:
    frame = _read_db()
    if frame is None:
        return {"present": False, "message": "还没有历史每日股票池。先运行 universe build。"}
    day = frame[frame["trade_date"] == trade_date].copy()
    if day.empty:
        return {"present": False, "trade_date": trade_date, "message": "这一天没有股票池记录。"}
    chosen = day.loc[_eligible_mask(day, min_grade)].copy()
    rows = chosen.sort_values(["trend_score", "symbol"], ascending=[False, True])
    return {
        "present": True,
        "trade_date": trade_date,
        "min_grade": min_grade,
        "count": int(len(rows)),
        "labels": list(LABELS),
        "rows": json.loads(rows.to_json(orient="records")),
    }


def compare_universe(start: str, end: str, min_grade: str = "A") -> Dict[str, Any]:
    frame = _read_db()
    if frame is None:
        return {"present": False, "message": "还没有历史每日股票池。"}
    return compare_frame(frame, start, end, min_grade)


def compare_frame(frame: pd.DataFrame, start: str, end: str, min_grade: str = "A") -> Dict[str, Any]:
    part = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
    dates = [str(item) for item in sorted(part["trade_date"].unique())]
    earlier = frame[frame["trade_date"] < start]
    previous: set[str] = set()
    if not earlier.empty:
        prior = str(earlier["trade_date"].max())
        previous = _members(earlier[earlier["trade_date"] == prior], min_grade)
    days = []
    for trade_date in dates:
        current = _members(part[part["trade_date"] == trade_date], min_grade)
        days.append({
            "trade_date": trade_date,
            "count": len(current),
            "entered": sorted(current - previous),
            "exited": sorted(previous - current),
        })
        previous = current
    counts = [item["count"] for item in days]
    return {
        "present": True,
        "start": start,
        "end": end,
        "days": len(days),
        "min_count": None if not counts else min(counts),
        "max_count": None if not counts else max(counts),
        "labels": list(LABELS),
        "changes": days,
    }


def assert_same_day_eligibility(pool: pd.DataFrame) -> None:
    if "pool_scope" in pool.columns and (pool["pool_scope"].astype(str) == "latest_snapshot").any():
        raise UniverseError("禁止用最新交易日的 A 级名单作为全部历史交易日的股票池")
    minimum = "A"
    if "min_grade" in pool.columns and pool["min_grade"].nunique(dropna=True) == 1:
        minimum = str(pool["min_grade"].iloc[0])
    for record in pool.itertuples(index=False):
        grade = _text_or_none(getattr(record, "trend_grade", None))
        reason = _text_or_none(getattr(record, "exclusion_reason", None))
        eligible = bool(record.is_eligible)
        grade_ok = grade_at_least(grade, minimum)
        if eligible and not grade_ok:
            raise UniverseError(f"{record.symbol} {record.trade_date} 的合格标记与当天评级不一致")
        if eligible and reason:
            raise UniverseError(f"{record.symbol} {record.trade_date} 合格但仍有排除原因")
        if (not eligible) and grade_ok and reason not in STRUCTURAL_REASONS:
            raise UniverseError(f"{record.symbol} {record.trade_date} 当天评级已达标，合格名单却不是当天计算的")


def run_dynamic(
    entry: str,
    exit_mode: str,
    *,
    start: str,
    end: str,
    results_dir: Optional[Path] = None,
    universe: str = "historical_daily_A_plus",
    context: Optional[Dict[str, Any]] = None,
    publish: bool = True,
) -> Dict[str, Any]:
    require_historical_universe(universe)
    if universe != "historical_daily_A_plus":
        raise UniverseError("当前只接受 historical_daily_A_plus")
    if entry not in ENTRIES or exit_mode not in EXITS:
        raise UniverseError("买入或卖出规则不在已定义列表里")
    if context is None:
        context = _load_context(start, end)
    if context.get("run_status") == "blocked":
        return {"strategy_id": f"{entry}_{exit_mode}", "run_status": "blocked", "reason": context.get("reason")}
    signals = signals_from_panel(context["panel"], context["pool"], context["codes"], context["dates"], entry, exit_mode)
    run_id = _run_id(entry, exit_mode)
    out = (results_dir or RESULTS_DIR) / run_id
    out.mkdir(parents=True, exist_ok=True)
    db_path = out / "market.sqlite"
    _write_run_db(db_path, context["bars"], context["index"], context["codes"], context["dates"], signals)
    config = _run_config(entry, exit_mode, context["codes"], context["dates"][0], context["dates"][-1], context.get("dropped") or [])
    result = run_execution(config, db_path, out, run_id=run_id)
    metrics = None
    activity = None
    if result.status == "completed":
        metrics = compute_metrics(result.equity, result.trades)
        metrics["total_return"] = result.metrics.get("total_return")
        metrics["final_equity"] = result.metrics.get("final_equity")
        metrics["n_fills"] = result.metrics.get("n_fills")
        activity = _activity_view(result, signals, entry, exit_mode)
        _write_json(out / "activity.json", activity)
        if publish:
            _write_json(RESULTS_DIR / "dynamic_activity.json", activity)
    payload = {
        "strategy_id": f"{entry}_{exit_mode}",
        "run_id": run_id,
        "run_status": result.status,
        "entry": ENTRIES[entry],
        "exit": EXITS[exit_mode],
        "validity": "LIMITED_UNIVERSE_SURVIVORSHIP_BIASED",
        "reason": result.manifest.get("reason"),
        "metrics": metrics,
        "buy_count": int(signals["entry"].sum()),
        "activity": activity,
    }
    _write_json(out / "rule.json", {
        "entry_id": entry,
        "entry": ENTRIES[entry],
        "exit_id": exit_mode,
        "exit": EXITS[exit_mode],
        "universe": universe,
        "labels": list(LABELS),
    })
    return payload


def search_dynamic(start: str, end: str, universe: str = "historical_daily_A_plus", results_dir: Optional[Path] = None) -> Dict[str, Any]:
    require_historical_universe(universe)
    if universe != "historical_daily_A_plus":
        raise UniverseError("当前只接受 historical_daily_A_plus")
    context = _load_context(start, end)
    runs = []
    if context.get("run_status") == "blocked":
        runs.append({"strategy_id": None, "run_status": "blocked", "reason": context.get("reason")})
    else:
        for entry in ENTRIES:
            for exit_mode in EXITS:
                try:
                    runs.append(run_dynamic(
                        entry, exit_mode, start=start, end=end, results_dir=results_dir,
                        universe=universe, context=context, publish=False,
                    ))
                except Exception as exc:
                    runs.append({"strategy_id": f"{entry}_{exit_mode}", "run_status": "failed", "reason": f"{type(exc).__name__}: {exc}"})
    completed = [item for item in runs if item.get("run_status") == "completed" and item.get("metrics")]
    ranked = sorted(completed, key=lambda item: _sort_return(item), reverse=True)
    best = ranked[0] if ranked else None
    if best and best.get("activity"):
        _write_json(RESULTS_DIR / "dynamic_activity.json", best["activity"])
    positive = [item for item in ranked if _sort_return(item) > 0]
    summary = {
        "universe": universe,
        "labels": list(LABELS),
        "tested": len(ENTRIES) * len(EXITS),
        "completed": len(completed),
        "failed": sum(item.get("run_status") == "failed" for item in runs),
        "blocked": sum(item.get("run_status") == "blocked" for item in runs),
        "best": _public_run(best),
        "positive_count": len(positive),
        "message": _search_message(ranked),
        "runs": [_public_run(item) for item in ranked],
    }
    _write_json((results_dir or RESULTS_DIR) / "dynamic_leaderboard.json", summary)
    if results_dir and results_dir != RESULTS_DIR:
        _write_json(RESULTS_DIR / "dynamic_leaderboard.json", summary)
    return summary


def make_signals(bars: pd.DataFrame, pool: pd.DataFrame, codes: List[str], dates: List[str], entry: str, exit_mode: str) -> pd.DataFrame:
    return signals_from_panel(_feature_panel(bars, codes), pool, codes, dates, entry, exit_mode)


def signals_from_panel(panel: pd.DataFrame, pool: pd.DataFrame, codes: List[str], dates: List[str], entry: str, exit_mode: str) -> pd.DataFrame:
    """买入必须当天合格。跌出 A 级只在 grade 卖出规则下发 EXIT，持仓不会被直接删掉。"""
    calendar = pd.DataFrame([(code, day) for code in codes for day in dates], columns=["symbol", "trade_date"])
    use_panel = panel[panel["symbol"].isin(codes) & panel["trade_date"].isin(dates)].drop_duplicates(["symbol", "trade_date"])
    columns = [name for name in ("symbol", "trade_date", "is_eligible", "trend_grade", "trend_score") if name in pool.columns]
    use_pool = pool[columns].drop_duplicates(["symbol", "trade_date"])
    merged = calendar.merge(use_panel, on=["symbol", "trade_date"], how="left").merge(use_pool, on=["symbol", "trade_date"], how="left")
    merged["is_eligible"] = merged["is_eligible"].fillna(False).astype(bool)
    rows = []
    for record in merged.to_dict("records"):
        eligible = bool(record["is_eligible"])
        grade = _text_or_none(record.get("trend_grade"))
        fired = eligible and _entry_on(record, entry)
        exit_now = _exit_on(record, exit_mode, grade)
        stop = None
        if exit_mode in {"atr", "trend_atr"}:
            close = _finite(record.get("close"))
            atr_pct = _finite(record.get("atr_percent"))
            if close is not None and atr_pct is not None:
                stop = close - 2.0 * close * atr_pct
        score = _finite(record.get("trend_score"))
        rows.append({
            "symbol": record["symbol"],
            "trade_date": record["trade_date"],
            "entry": 1 if fired else 0,
            "exit_signal": "EXIT" if exit_now else "HOLD",
            "score": 0.0 if score is None else score,
            "stop_price": stop,
            "trend_grade": grade,
        })
    return pd.DataFrame(rows)


def summary_payload() -> Dict[str, Any]:
    if SUMMARY_FILE.is_file():
        try:
            data = json.loads(SUMMARY_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = {"present": False}
    else:
        data = {"present": False, "message": "还没有按历史交易日重算的股票池。"}
    board = RESULTS_DIR / "dynamic_leaderboard.json"
    activity = RESULTS_DIR / "dynamic_activity.json"
    if board.is_file():
        try:
            data["leaderboard"] = json.loads(board.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data["leaderboard"] = None
    if activity.is_file():
        try:
            data["activity"] = json.loads(activity.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data["activity"] = None
    return data


def _load_context(start: str, end: str) -> Dict[str, Any]:
    pool = _read_db()
    if pool is None:
        return {"run_status": "blocked", "reason": "还没有历史每日股票池"}
    assert_same_day_eligibility(pool)
    pool = pool[(pool["trade_date"] >= start) & (pool["trade_date"] <= end)].copy()
    if pool.empty:
        return {"run_status": "blocked", "reason": "股票池区间是空的"}
    bars, index = _load_run_bars()
    codes = sorted(set(pool["symbol"].astype(str)))
    dates, kept, dropped = _align_dates(bars, index, codes, start, end)
    if len(dates) < 60 or not kept:
        return {"run_status": "blocked", "reason": f"能连续成交的共同交易日只有 {len(dates)} 天"}
    return {
        "pool": pool,
        "bars": bars,
        "index": index,
        "codes": kept,
        "dates": dates,
        "dropped": dropped,
        "panel": _feature_panel(bars, kept),
    }


def _score_from_config(record: Dict[str, Any], rank: Any, config: Dict[str, Any]):
    return _score_v1(pd.Series(record), None if rank is None or pd.isna(rank) else float(rank), config)


def _exclude(record, grade, min_grade, listed, delisted, status, minimum) -> Optional[str]:
    trade_date = str(record["trade_date"])
    if listed and trade_date < listed:
        return "尚未上市"
    if delisted and trade_date > delisted:
        return "已退市"
    if status in {"ST", "*ST"}:
        return "当日为风险警示"
    if int(record.get("listed_sessions") or 0) < minimum:
        return "截至当日的交易日不足"
    if grade is None:
        return "指标不足"
    if not grade_at_least(grade, min_grade):
        return f"趋势评级{grade}低于{min_grade}"
    return None


def _summarize(frame: pd.DataFrame, start: str, end: str, min_grade: str, benchmark_name: str) -> Dict[str, Any]:
    dates = [str(item) for item in sorted(frame["trade_date"].unique())]
    members = {trade_date: set() for trade_date in dates}
    eligible = frame[frame["is_eligible"]]
    for trade_date, group in eligible.groupby("trade_date", sort=True):
        members[str(trade_date)] = set(group["symbol"].astype(str))
    sample = []
    previous: set[str] = set()
    tail = set(dates[-12:])
    for trade_date in dates:
        current = members[trade_date]
        if trade_date in tail:
            sample.append({
                "trade_date": trade_date,
                "count": len(current),
                "entered": sorted(current - previous)[:12],
                "exited": sorted(previous - current)[:12],
            })
        previous = current
    counts = [len(members[trade_date]) for trade_date in dates]
    stock_max = str(frame["trade_date"].max())
    note = None
    if stock_max < end:
        note = f"请求结束日是 {end}，个股不复权行情只到 {stock_max}。股票池停在行情最后一天。"
    message = (
        f"股票池按每个交易日单独计算，样本只有 {int(frame['symbol'].nunique())} 只当前仍能核对行情的股票。"
        "标记 LIMITED_UNIVERSE 和 SURVIVORSHIP_BIASED。个股行情若早于指数最新交易日，不能当成今天的操作信号。"
    )
    if note:
        message = f"{message}{note}"
    return {
        "present": True,
        "start": start,
        "end": end,
        "built_through": stock_max,
        "data_end_note": note,
        "benchmark": benchmark_name,
        "config_version": TREND_V1["config_version"],
        "data_version": str(frame["data_version"].iloc[0]),
        "labels": list(LABELS),
        "min_grade": min_grade,
        "symbols": int(frame["symbol"].nunique()),
        "days": len(dates),
        "min_count": min(counts) if counts else 0,
        "max_count": max(counts) if counts else 0,
        "eligible_rows": int(len(eligible)),
        "recent": sample,
        "industry_policy": TREND_V1["industry_policy"],
        "message": message,
    }


def _write_db(frame: pd.DataFrame, start: str, end: str, min_grade: str, benchmark_name: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if UNIVERSE_DB.exists():
        UNIVERSE_DB.unlink()
    conn = sqlite3.connect(UNIVERSE_DB)
    try:
        frame.to_sql("historical_daily_universe", conn, index=False)
        pd.DataFrame([{
            "start": start,
            "end": end,
            "min_grade": min_grade,
            "benchmark": benchmark_name,
            "labels": ",".join(LABELS),
            "config_version": TREND_V1["config_version"],
            "data_version": frame["data_version"].iloc[0],
        }]).to_sql("universe_meta", conn, index=False)
        conn.commit()
    finally:
        conn.close()


def _read_db() -> Optional[pd.DataFrame]:
    if not UNIVERSE_DB.is_file():
        return None
    conn = sqlite3.connect(f"file:{UNIVERSE_DB}?mode=ro", uri=True)
    try:
        frame = pd.read_sql_query("SELECT * FROM historical_daily_universe", conn)
    finally:
        conn.close()
    frame["trade_date"] = frame["trade_date"].astype(str)
    frame["is_eligible"] = frame["is_eligible"].astype(bool)
    return frame


def _load_benchmark():
    from ..data.providers.local_provider import longtou_db
    path = longtou_db()
    if path.is_file():
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "index_bars" in tables:
                frame = pd.read_sql_query(
                    "SELECT trade_date, open, high, low, close, volume, amount FROM index_bars WHERE symbol = 'sh000300'",
                    conn,
                )
                if not frame.empty:
                    return frame, "sh000300"
        finally:
            conn.close()
    if STORE_PATH.is_file():
        conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
        try:
            frame = pd.read_sql_query("SELECT trade_date, open, high, low, close, volume, amount FROM index_bars", conn)
        finally:
            conn.close()
        if not frame.empty:
            return frame, "sh000001_fallback"
    return pd.DataFrame(), "missing"


def _load_run_bars():
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query(
            "SELECT symbol, trade_date, open, high, low, close, volume, amount FROM daily_bars_raw WHERE security_type = 'STOCK'",
            conn,
        )
        index = pd.read_sql_query("SELECT * FROM index_bars", conn)
    finally:
        conn.close()
    return _normalize_bars(bars), _normalize_bars(index)


def _align_dates(bars, index, codes, start, end):
    dates = sorted({item for item in index["trade_date"].astype(str) if start <= item <= end})
    have = {
        code: set(bars.loc[bars["symbol"].astype(str) == code, "trade_date"].astype(str))
        for code in codes
    }
    dates = [item for item in dates if any(item in have[code] for code in codes)]
    kept = []
    dropped = []
    for code in codes:
        missing = [item for item in dates if item not in have[code]]
        if missing:
            dropped.append({"symbol": code, "missing_days": len(missing)})
        else:
            kept.append(code)
    if kept:
        dates = [item for item in dates if all(item in have[code] for code in kept)]
    return dates, kept, dropped


def _feature_panel(bars: pd.DataFrame, codes: List[str]) -> pd.DataFrame:
    history = _normalize_bars(bars)
    history = history[history["symbol"].isin(codes)].drop_duplicates(["symbol", "trade_date"])
    parts = []
    for symbol, part in history.groupby("symbol", sort=False):
        featured = mark_patterns(add_indicators(part, None)).reset_index(drop=True)
        featured["prior_high_40"] = featured["high"].shift(1).rolling(40, min_periods=40).max()
        featured["prev_close"] = featured["close"].shift(1)
        featured["prev_ma20"] = featured["ma20"].shift(1)
        prev_ma = featured["ma20"].shift(1)
        featured["exit_ma20"] = ((featured["close"] < featured["ma20"]) & (featured["prev_close"] < prev_ma)).fillna(False)
        featured["symbol"] = str(symbol)
        parts.append(featured)
    if not parts:
        return pd.DataFrame(columns=["symbol", "trade_date"])
    return pd.concat(parts, ignore_index=True)


def _entry_on(record: Dict[str, Any], entry: str) -> bool:
    close = _finite(record.get("close"))
    prev_close = _finite(record.get("prev_close"))
    ma20 = _finite(record.get("ma20"))
    prev_ma20 = _finite(record.get("prev_ma20"))
    ratio = _finite(record.get("vol_ratio_20"))
    if entry == "B01":
        return None not in (close, prev_close, ma20, prev_ma20) and prev_close <= prev_ma20 and close > ma20
    if entry == "B05":
        prior = _finite(record.get("prior_high_20"))
        return None not in (close, prior, ratio) and close > prior and ratio >= 1.3
    if entry == "B06":
        prior = _finite(record.get("prior_high_40"))
        return None not in (close, prior, ratio) and close > prior and ratio >= 1.3
    if entry == "B08":
        return _flag(record.get("pullback_confirmed"))
    return False


def _exit_on(record: Dict[str, Any], exit_mode: str, grade: Any) -> bool:
    grade_text = None if grade is None or pd.isna(grade) else str(grade)
    below_a = grade_text is not None and not grade_at_least(grade_text, "A")
    close = _finite(record.get("close"))
    ma60 = _finite(record.get("ma60"))
    trend_break = _flag(record.get("exit_ma20")) or (close is not None and ma60 is not None and close < ma60)
    if exit_mode == "grade":
        return below_a
    if exit_mode == "trend":
        return trend_break
    if exit_mode == "atr":
        return False
    if exit_mode == "trend_atr":
        return trend_break
    return False


def _run_config(entry: str, exit_mode: str, codes: List[str], start: str, end: str, dropped: List[Dict[str, Any]]) -> Dict[str, Any]:
    hold = {"hold_5": 5, "hold_10": 10, "hold_20": 20, "hold_40": 40, "hold_60": 60}.get(exit_mode)
    return {
        "mode": "diagnostic",
        "score_mode": "explicit_signal",
        "strategy_id": f"{entry}_{exit_mode}",
        "suite": "v1.2",
        "validity": "LIMITED_UNIVERSE_SURVIVORSHIP_BIASED",
        "start_date": start,
        "end_date": end,
        "volume_unit": "share",
        "codes": codes,
        "assumptions": {
            "commission_rate": 0.0003,
            "commission_min": 5.0,
            "slippage_bps": 1.0,
            "price_limit_pct_by_board": {"SH_MAIN": 10, "SZ_MAIN": 10, "SH_STAR": 20, "SZ_CHINEXT": 20},
            "min_buy_lot_by_board": {"SH_MAIN": 100, "SZ_MAIN": 100, "SH_STAR": 200, "SZ_CHINEXT": 100},
            "accept_no_corporate_action_table": True,
        },
        "entry": {"grades": ["A"], "entry_statuses": ["CONFIRMED"]},
        "exit": {
            "exit_signals": ["EXIT", "ATR_STOP"],
            "exit_on_filter": False,
            "max_holding_trading_days": hold,
        },
        "portfolio": {
            "initial_capital": 100000,
            "max_positions": 10,
            "single_position_limit": 0.10,
            "reserve_cash_rate": 0,
            "risk_per_trade": 0.005,
            "sizing": "equal_weight",
            "allow_short": False,
            "allow_leverage": False,
        },
        "limitations": [
            "每个交易日的买入候选只来自当天重算的趋势评级，不用最后一天的 A 级名单回填。",
            "股票池只有当前仍能核对不复权行情的样本，标记 LIMITED_UNIVERSE 和 SURVIVORSHIP_BIASED。",
            "没有历史行业和历史 ST。行业不参与评分。成交状态把 ST 按未核实处理，并写成 NORMAL 才能通过诊断成交，这不是历史 ST 已核实。",
            "跌出 A 级不会自动删除持仓，只有所选卖出规则成立才发卖出信号。",
            "各退出方式使用同一套等权仓位。ATR 止损在看到当日最低价时仍用前一日止损，收盘后才允许上移。",
            "涨跌幅、佣金和滑点是诊断假设。成交使用不复权价格。",
            *([f"有 {len(dropped)} 只股票在区间内缺行情，已从连续账户中去掉，没有补 K 线。"] if dropped else []),
        ],
    }


def _write_run_db(path: Path, bars, index, codes, dates, signals: pd.DataFrame, exposure: Optional[pd.DataFrame] = None) -> None:
    if path.exists():
        path.unlink()
    chosen = set(dates)
    use_bars = bars[bars["symbol"].isin(codes) & bars["trade_date"].isin(chosen)][
        ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
    ].drop_duplicates(["symbol", "trade_date"])
    use_index = index[index["trade_date"].isin(chosen)].drop_duplicates("trade_date")
    use_index = use_index[["trade_date", "open", "high", "low", "close", "volume", "amount"]].copy()
    use_index["symbol"] = "sh000001"
    history = bars[bars["symbol"].isin(codes)].drop_duplicates(["symbol", "trade_date"]).sort_values(["symbol", "trade_date"])
    listed = history[["symbol", "trade_date"]].copy()
    listed["listed_days"] = history.groupby("symbol").cumcount().to_numpy() + 1
    listed = listed[listed["trade_date"].isin(chosen)]
    status = []
    for _, row in listed.iterrows():
        status.append({
            "symbol": row["symbol"],
            "trade_date": row["trade_date"],
            "board": _board(str(row["symbol"])),
            "st_status": "NORMAL",
            "days_listed": int(row["listed_days"]),
        })
    signal_rows = signals[signals["trade_date"].isin(chosen)][
        ["symbol", "trade_date", "entry", "exit_signal", "score", "stop_price"]
    ].drop_duplicates(["symbol", "trade_date"])
    conn = sqlite3.connect(path)
    try:
        use_bars.to_sql("daily_bars_raw", conn, index=False)
        use_index.to_sql("index_bars", conn, index=False)
        pd.DataFrame(status).to_sql("security_status_asof", conn, index=False)
        signal_rows.to_sql("strategy_signals", conn, index=False)
        if exposure is not None and not exposure.empty:
            exposure.to_sql("exposure_schedule", conn, index=False)
        conn.commit()
    finally:
        conn.close()


def _public_run(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not item:
        return None
    metrics = item.get("metrics") or {}
    return {
        "strategy_id": item.get("strategy_id"),
        "run_id": item.get("run_id"),
        "run_status": item.get("run_status"),
        "entry": item.get("entry"),
        "exit": item.get("exit"),
        "validity": item.get("validity"),
        "reason": item.get("reason"),
        "total_return": metrics.get("total_return"),
        "cagr": metrics.get("cagr"),
        "max_drawdown": metrics.get("max_drawdown"),
        "win_rate": metrics.get("win_rate"),
        "profit_factor": metrics.get("profit_factor"),
        "trade_count": metrics.get("trade_count"),
        "final_equity": metrics.get("final_equity"),
    }


def _search_message(ranked: List[Dict[str, Any]]) -> str:
    if not ranked:
        return "没有完成的动态股票池回测。"
    best = _sort_return(ranked[0])
    if best <= 0:
        return "在目前这批标的和测试区间里，没有找到扣费后累计收益为正的规则。这不是全 A 股结论。"
    return "收益最高的规则只代表这批有限样本上的历史成交，标记 LIMITED_UNIVERSE 和 SURVIVORSHIP_BIASED。"


def _sort_return(item: Dict[str, Any]) -> float:
    value = (item.get("metrics") or {}).get("total_return")
    if value is None:
        return -10**9
    return float(value)


def _normalize_bars(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["trade_date"] = out["trade_date"].astype(str).str.slice(0, 10)
    if "symbol" in out.columns:
        out["symbol"] = out["symbol"].astype(str)
        return out.sort_values(["symbol", "trade_date"])
    return out.sort_values("trade_date")


def _data_version(frame: pd.DataFrame, config: Dict[str, Any]) -> str:
    eligible = frame[frame["is_eligible"]].groupby("trade_date")["symbol"].apply(lambda values: ",".join(sorted(values)))
    body = json.dumps({"config": config["config_version"], "days": eligible.to_dict()}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _st_on(frame: Optional[pd.DataFrame], symbol: str, trade_date: str) -> Optional[str]:
    if frame is None or frame.empty:
        return None
    part = frame[(frame["symbol"].astype(str) == symbol) & (frame["trade_date"].astype(str) == trade_date)]
    if part.empty:
        return None
    return str(part.iloc[-1]["st_status"])


def _industry_on(frame: pd.DataFrame, symbol: str, trade_date: str) -> Optional[str]:
    part = frame[(frame["symbol"].astype(str) == symbol) & (frame["effective_date"].astype(str) <= trade_date)]
    if part.empty:
        return None
    value = part.sort_values("effective_date").iloc[-1]["industry"]
    if pd.isna(value):
        return None
    return str(value)


def _finite(value: Any) -> Optional[float]:
    if value is None or pd.isna(value):
        return None
    return float(value)


def _run_id(entry: str, exit_mode: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"DYN_{entry}_{exit_mode}_{stamp}"


def _eligible_mask(day: pd.DataFrame, min_grade: str) -> pd.Series:
    grades = day["trend_grade"].map(lambda grade: grade_at_least(_text_or_none(grade), min_grade))
    structural = day["exclusion_reason"].map(lambda value: _text_or_none(value) in STRUCTURAL_REASONS)
    return grades & ~structural


def _members(day: pd.DataFrame, min_grade: str) -> set[str]:
    if day.empty:
        return set()
    return set(day.loc[_eligible_mask(day, min_grade), "symbol"].astype(str))


def _text_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    text = str(value).strip()
    return text or None


def _flag(value: Any) -> bool:
    if _finite(value) is None and not isinstance(value, (bool,)):
        checked = _text_or_none(value)
        if checked is None:
            return False
        return checked.lower() in {"1", "true"}
    if isinstance(value, (bool,)):
        return bool(value)
    return bool(value)


def _board(symbol: str) -> str:
    if symbol.startswith(("510", "511", "512", "513", "515", "516", "518", "159")):
        return "ETF"
    if symbol.startswith(("688", "689")):
        return "SH_STAR"
    if symbol.startswith(("300", "301")):
        return "SZ_CHINEXT"
    if symbol.startswith("6"):
        return "SH_MAIN"
    return "SZ_MAIN"


def _activity_view(result, signals: pd.DataFrame, entry: str, exit_mode: str) -> Dict[str, Any]:
    grades = {}
    for row in signals.itertuples(index=False):
        grades[(str(row.symbol), str(row.trade_date))] = _text_or_none(row.trend_grade)
    trips = _round_trips(result.trades, grades)
    held: Dict[str, List[str]] = {}
    for row in result.positions:
        held.setdefault(str(row["date"]), []).append(str(row["code"]))
    actions: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for order in result.orders:
        if order.get("status") != "FILLED":
            continue
        day = actions.setdefault(str(order["date"]), {"buys": [], "sells": []})
        bucket = day["buys"] if order.get("side") == "BUY" else day["sells"]
        bucket.append({
            "symbol": order.get("code"),
            "price": order.get("price"),
            "grade": grades.get((str(order.get("code")), str(order.get("signal_date")))),
        })
    recent = []
    for day in sorted(held)[-12:]:
        recent.append({
            "trade_date": day,
            "holdings": sorted(set(held.get(day, []))),
            "buys": actions.get(day, {}).get("buys", []),
            "sells": actions.get(day, {}).get("sells", []),
        })
    last = sorted(held)[-1] if held else None
    return {
        "strategy_id": f"{entry}_{exit_mode}",
        "run_id": result.run_id,
        "labels": list(LABELS),
        "universe": "historical_daily_A_plus",
        "entry": ENTRIES[entry],
        "exit": EXITS[exit_mode],
        "final_equity": result.metrics.get("final_equity"),
        "total_return": result.metrics.get("total_return"),
        "pairing": trips["pairing"],
        "closed_trades": trips["closed"],
        "recent_book": recent,
        "final_holdings": sorted(set(held.get(last, []))) if last else [],
        "message": "收益来自按每个交易日的 A 级候选连续买卖后的账户权益，不是单只股票涨幅相加。",
    }


def _round_trips(trades: List[Dict[str, Any]], grades: Dict[tuple, Optional[str]]) -> Dict[str, Any]:
    open_lots: Dict[str, List[Dict[str, Any]]] = {}
    closed = []
    unmatched = False
    ordered = sorted(trades, key=lambda item: (str(item.get("date")), 0 if item.get("side") == "BUY" else 1, str(item.get("code"))))
    for trade in ordered:
        code = str(trade.get("code"))
        if trade.get("side") == "BUY":
            open_lots.setdefault(code, []).append(trade)
            continue
        if trade.get("side") != "SELL":
            unmatched = True
            continue
        lots = open_lots.get(code) or []
        if not lots or lots[0].get("quantity") != trade.get("quantity"):
            unmatched = True
            continue
        buy = lots.pop(0)
        net = float(trade["amount"]) - float(buy["amount"]) - float(buy.get("commission") or 0) - float(trade.get("commission") or 0) - float(trade.get("stamp_tax") or 0)
        closed.append({
            "symbol": code,
            "buy_date": buy.get("date"),
            "sell_date": trade.get("date"),
            "quantity": trade.get("quantity"),
            "net": net,
            "buy_grade": grades.get((code, str(buy.get("signal_date")))),
            "sell_grade": grades.get((code, str(trade.get("signal_date")))),
        })
    if any(open_lots.values()):
        pass
    return {"pairing": "unmatched" if unmatched else "fifo_equal_quantity", "closed": [] if unmatched else closed}


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_ready(payload), ensure_ascii=False, indent=2), encoding="utf-8")


def _ready(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_ready(item) for item in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return _ready(value.item())
        except (AttributeError, ValueError):
            return value
    return value
