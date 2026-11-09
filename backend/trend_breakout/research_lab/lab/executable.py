"""V1.1 可执行策略。信号只进入现有成交循环，不另算一套收益。"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from ..execution_loop import run_execution
from .features import add_indicators, entry_state, mark_patterns, market_regime, relative_strength, score_row
from .market_store import (
    AMOUNT_MIN,
    BACKTEST_END,
    BACKTEST_START,
    DIVIDEND_ETFS,
    PROVIDER_FILE,
    SCREEN_FILE,
    STORE_PATH,
)
from .paths import RESULTS_DIR

STRATEGIES = {
    "E01": {
        "name": "基础趋势对照",
        "needs": "不复权行情、指数",
        "hypothesis": "收盘站上 MA60、MA20 高于 MA60、MA60 斜率为正且 RS60 大于 0",
    },
    "E13": {
        "name": "强势行业回踩",
        "needs": "不复权行情、历史行业分类",
        "hypothesis": "强行业里的趋势股缩量回踩后再转强",
    },
    "E14": {
        "name": "强趋势平台突破",
        "needs": "不复权行情、指数",
        "hypothesis": "均线多头下，收盘突破前 20 日高点且放量，偏离不超过 2 倍 ATR",
    },
    "E15": {
        "name": "红利质量趋势",
        "needs": "不复权行情、历史分红、PIT 财务",
        "hypothesis": "分红质量和中期趋势同时成立",
    },
    "E16": {
        "name": "ETF 趋势回踩",
        "needs": "不复权 ETF 行情、指数",
        "hypothesis": "ETF 在趋势中的回踩确认",
    },
}

E15_MISSING = (
    "分红公告日",
    "现金分红金额",
    "近三年分红连续性",
    "经营现金流",
    "净利润",
    "分红支付率",
    "资产负债率",
)


def screen_run() -> Dict[str, Any]:
    if not STORE_PATH.is_file():
        payload = {"present": False, "rows": [], "message": "还没有核对过的不复权行情。先运行 strategy-lab data sync。"}
        _write_json(SCREEN_FILE, payload)
        return payload
    bars, index, meta = _read_store()
    if bars.empty or index.empty:
        payload = {"present": False, "rows": [], "message": "研究库里没有可计算的行情或指数。"}
        _write_json(SCREEN_FILE, payload)
        return payload
    listed = bars.sort_values(["symbol", "trade_date"]).copy()
    listed["listed_days"] = listed.groupby("symbol").cumcount() + 1
    panel = _panel(bars, index).merge(listed[["symbol", "trade_date", "listed_days"]], on=["symbol", "trade_date"], how="left")
    stock_symbols = set(meta.loc[meta["security_type"] == "STOCK", "symbol"].astype(str))
    stock_days = panel[panel["symbol"].isin(stock_symbols)]
    as_of = str(stock_days["trade_date"].max() if not stock_days.empty else panel["trade_date"].max())
    etf_symbols = set(meta.loc[meta["security_type"] == "ETF", "symbol"].astype(str))
    day = panel[(panel["trade_date"] == as_of) & (~panel["symbol"].isin(etf_symbols))].copy()
    extras = []
    for _, part in panel[panel["symbol"].isin(etf_symbols)].groupby("symbol"):
        extras.append(part.sort_values("trade_date").iloc[-1])
    if extras:
        day = pd.concat([day, pd.DataFrame(extras)], ignore_index=True)
    day = _attach_industry(day, panel, index, meta)
    day["entry_state"] = [entry_state(row) for _, row in day.iterrows()]
    scored = [score_row(row) for _, row in day.iterrows()]
    regime = market_regime(add_indicators(index))
    rows = []
    for (_, row), score in zip(day.iterrows(), scored):
        rows.append(_screen_row(row, score, meta, as_of))
    rows.sort(key=lambda item: (-(item["score"] if item["score"] is not None else -1), item["symbol"]))
    for rank, item in enumerate(rows, start=1):
        item["rank"] = rank
    etf_rows = [item for item in rows if item["security_type"] == "ETF" and item["symbol"] in DIVIDEND_ETFS]
    for item in etf_rows:
        item["label"] = "DIVIDEND_ETF_TECHNICAL"
    payload = {
        "present": True,
        "as_of": as_of,
        "price_basis": "RAW",
        "universe": "verified_bfq_sample_not_full_market",
        "survivorship": "SURVIVORSHIP_BIASED",
        "formal_tradable": False,
        "market_regime": regime,
        "amount_min": AMOUNT_MIN,
        "candidate_count": sum(1 for item in rows if item["screening_candidate"]),
        "rows": rows,
        "dividend_etf": etf_rows,
        "message": "榜单只用成交额对得上的不复权价格。历史 ST 未核验，所以没有正式可交易信号。样本不是全市场。",
    }
    _write_json(SCREEN_FILE, payload)
    return payload


def run_strategy(strategy_id: str, mode: str = "auto", results_dir: Optional[Path] = None) -> Dict[str, Any]:
    if strategy_id not in STRATEGIES:
        return {"strategy_id": strategy_id, "run_status": "failed", "reason": "没有这个策略"}
    if mode not in {"auto", "exploratory", "screening"}:
        return {"strategy_id": strategy_id, "run_status": "failed", "reason": "模式只接受 auto、exploratory、screening"}
    if strategy_id == "E15":
        return _blocked(strategy_id, _e15_reason(), results_dir)
    if strategy_id == "E13":
        return _blocked(
            strategy_id,
            "缺少历史行业分类。当前行业名称不能回填到过去的信号，E13 不做历史成交。选股榜里的行业强度只来自当前快照。",
            results_dir,
        )
    if not STORE_PATH.is_file():
        return _blocked(strategy_id, "没有核对过的不复权行情，不能回测。", results_dir)
    bars, index, meta = _read_store()
    if strategy_id == "E16":
        requested = [symbol for symbol in ("510300",) + DIVIDEND_ETFS if symbol in set(bars["symbol"])]
        if not requested:
            return _blocked(strategy_id, "没有核对通过的 ETF 不复权行情。", results_dir)
    else:
        requested = meta.loc[meta["security_type"] == "STOCK", "symbol"].astype(str).tolist()
        if not requested:
            return _blocked(strategy_id, "没有可交易的股票样本。", results_dir)
    codes, dates, skipped = _listed_every_day(bars, index, requested, BACKTEST_START, BACKTEST_END)
    if len(dates) < 60 or not codes:
        return _blocked(strategy_id, f"连续有行情的标的不足，或共同交易日只有 {len(dates)} 天。缺行情的日期不补。", results_dir)
    run_id = _run_id(strategy_id)
    root = results_dir or RESULTS_DIR
    out = root / run_id
    out.mkdir(parents=True, exist_ok=True)
    db_path = out / "market.sqlite"
    _write_run_db(db_path, bars, index, meta, codes, dates, strategy_id)
    config = _config(strategy_id, codes, dates[0], dates[-1])
    if skipped:
        config["limitations"] = list(config["limitations"]) + [
            f"有 {len(skipped)} 只标的在回测区间缺过交易日，已从这次成交里去掉，避免把停牌日从日历中删掉或补出行情。"
        ]
    result = run_execution(config, db_path, out, run_id=run_id)
    metrics = None
    if result.status == "completed":
        metrics = {
            "final_equity": result.metrics.get("final_equity"),
            "total_return": result.metrics.get("total_return"),
            "max_drawdown": result.metrics.get("max_drawdown"),
            "n_fills": result.metrics.get("n_fills"),
            "n_orders": result.metrics.get("n_orders"),
        }
    return {
        "strategy_id": strategy_id,
        "run_id": run_id,
        "run_status": result.status,
        "validity": config.get("validity"),
        "reason": result.manifest.get("reason"),
        "metrics": metrics,
    }


def run_suite(mode: str = "auto", results_dir: Optional[Path] = None) -> Dict[str, Any]:
    runs = []
    for strategy_id in ("E01", "E13", "E14", "E15", "E16"):
        try:
            runs.append(run_strategy(strategy_id, mode, results_dir))
        except Exception as exc:
            runs.append({"strategy_id": strategy_id, "run_status": "failed", "reason": f"{type(exc).__name__}: {exc}"})
    summary = {
        "completed": sum(item["run_status"] == "completed" for item in runs),
        "blocked": sum(item["run_status"] == "blocked" for item in runs),
        "failed": sum(item["run_status"] == "failed" for item in runs),
        "runs": runs,
        "note": "一个策略缺数据不会让其他策略的成交记录消失。",
    }
    _write_json((results_dir or RESULTS_DIR) / "v11_batch_latest.json", summary)
    return summary


def experiment_board(results_dir: Optional[Path] = None) -> Dict[str, Any]:
    latest = _latest_runs(results_dir or RESULTS_DIR)
    rows = []
    for strategy_id, spec in STRATEGIES.items():
        run = latest.get(strategy_id)
        rows.append({
            "strategy_id": strategy_id,
            "name": spec["name"],
            "hypothesis": spec["hypothesis"],
            "needs": spec["needs"],
            "runnable": strategy_id in {"E01", "E14", "E16"} and STORE_PATH.is_file(),
            "status": _status_label(strategy_id, run),
            "run_id": None if run is None else run.get("run_id"),
            "validity": None if run is None else run.get("validity"),
            "reason": None if run is None else run.get("reason"),
        })
    return {"strategies": rows, "formal_allowed": False}


def overview(results_dir: Optional[Path] = None) -> Dict[str, Any]:
    root = results_dir or RESULTS_DIR
    screen = _read_json(root / "screen_latest.json") if results_dir else _read_json(SCREEN_FILE)
    providers = _read_json(PROVIDER_FILE)
    board = experiment_board(root)
    completed = [
        item for item in _latest_runs(root).values()
        if item.get("status") == "completed" and item.get("metrics")
    ]
    last = completed[-1] if completed else None
    rows = (screen or {}).get("rows") or []
    return {
        "as_of": None if not screen else screen.get("as_of"),
        "price_basis": None if not screen else screen.get("price_basis"),
        "universe": None if not screen else screen.get("universe"),
        "survivorship": None if not screen else screen.get("survivorship"),
        "symbol_count": len(rows),
        "candidate_count": 0 if not screen else screen.get("candidate_count"),
        "market_regime": None if not screen else screen.get("market_regime"),
        "modes": {
            "SCREENING": bool(screen and screen.get("present")),
            "EXPLORATORY": last is not None,
            "FORMAL": False,
        },
        "providers": [] if not providers else providers.get("providers", []),
        "strategies": board["strategies"],
        "last_backtest": None if last is None else {
            "run_id": last.get("run_id"),
            "strategy_id": last.get("strategy_id"),
            "validity": last.get("validity"),
            "total_return": (last.get("metrics") or {}).get("total_return"),
            "max_drawdown": (last.get("metrics") or {}).get("max_drawdown"),
            "n_fills": (last.get("metrics") or {}).get("n_fills"),
        },
        "formal_backtest_allowed": False,
        "message": "探索回测来自成交记录。没有完成的运行不显示收益。正式验收仍然关闭。",
    }


def _panel(bars: pd.DataFrame, index: pd.DataFrame) -> pd.DataFrame:
    bench = index.set_index("trade_date")["close"]
    parts = []
    for _, part in bars.groupby("symbol", sort=False):
        parts.append(mark_patterns(add_indicators(part, bench)))
    panel = pd.concat(parts, ignore_index=True)
    panel["rs60_rank"] = panel.groupby("trade_date")["rs60"].rank(ascending=False, pct=True, method="average")
    return panel


def _attach_industry(day: pd.DataFrame, panel: pd.DataFrame, index: pd.DataFrame, meta: pd.DataFrame) -> pd.DataFrame:
    out = day.merge(meta[["symbol", "industry_name"]], on="symbol", how="left")
    as_of = str(out["trade_date"].iloc[0]) if len(out) else None
    if as_of is None:
        return out
    history = panel[panel["trade_date"] == as_of][["symbol", "return_20", "return_60"]].merge(
        meta[["symbol", "industry_name"]], on="symbol", how="left"
    )
    grouped = history.dropna(subset=["industry_name"]).groupby("industry_name")[["return_20", "return_60"]].mean()
    index_row = add_indicators(index)
    index_row = index_row[index_row["trade_date"] == as_of]
    if grouped.empty or index_row.empty:
        out["industry_rs20"] = pd.NA
        out["industry_rs60"] = pd.NA
        out["industry_rank20"] = pd.NA
        return out
    bench20 = float(index_row["return_20"].iloc[0]) if pd.notna(index_row["return_20"].iloc[0]) else None
    bench60 = float(index_row["return_60"].iloc[0]) if pd.notna(index_row["return_60"].iloc[0]) else None
    grouped = grouped.copy()
    grouped["industry_rs20"] = [relative_strength(value, bench20) for value in grouped["return_20"]]
    grouped["industry_rs60"] = [relative_strength(value, bench60) for value in grouped["return_60"]]
    grouped["industry_rank20"] = grouped["industry_rs20"].rank(ascending=False, pct=True, method="average")
    return out.merge(grouped[["industry_rs20", "industry_rs60", "industry_rank20"]], left_on="industry_name", right_index=True, how="left")


def _screen_row(row: pd.Series, score: dict, meta: pd.DataFrame, as_of: str) -> Dict[str, Any]:
    symbol = str(row["symbol"])
    info = meta[meta["symbol"] == symbol]
    name = None if info.empty else _text(info["name"].iloc[0] if "name" in info.columns else None)
    industry = None if info.empty else _text(info["industry_name"].iloc[0] if "industry_name" in info.columns else None)
    quote_date = None if info.empty or "quote_date" not in info.columns else _text(info["quote_date"].iloc[0])
    security_type = "ETF" if symbol in {"510300", "510880", "515180"} else "STOCK"
    listed = int(row.get("listed_days") or 0)
    amount = _float(row.get("amount_ma20"))
    risky_name = bool(name) and ("ST" in name.upper() or "退" in name)
    fresh = _fresh(quote_date, as_of)
    passed = (
        security_type == "STOCK"
        and not risky_name
        and fresh
        and listed >= 250
        and amount is not None
        and amount >= AMOUNT_MIN
    )
    state = str(row["entry_state"])
    strategies = []
    if passed and _trend_signal(row):
        strategies.append("E01")
    if passed and bool(row.get("pullback_confirmed")) and _float(row.get("industry_rs20")) is not None and _float(row.get("industry_rs20")) > 0 and (_float(row.get("industry_rank20")) or 1) <= 0.30:
        strategies.append("E13")
    if passed and bool(row.get("breakout_confirmed")) and (_float(row.get("rs60_rank")) or 1) <= 0.30:
        strategies.append("E14")
    if security_type == "ETF" and bool(row.get("pullback_confirmed")):
        strategies.append("E16")
    return {
        "symbol": symbol,
        "trade_date": str(row["trade_date"]),
        "name": name,
        "industry": industry,
        "security_type": security_type,
        "close": _float(row.get("close")),
        "return_20": _float(row.get("return_20")),
        "return_60": _float(row.get("return_60")),
        "ma20": _float(row.get("ma20")),
        "ma60": _float(row.get("ma60")),
        "ma120": _float(row.get("ma120")),
        "rs20": _float(row.get("rs20")),
        "rs60": _float(row.get("rs60")),
        "industry_rs20": _float(row.get("industry_rs20")),
        "adx14": _float(row.get("adx14")),
        "atr_percent": _float(row.get("atr_percent")),
        "vol_ratio_20": _float(row.get("vol_ratio_20")),
        "amount_ma20": amount,
        "score": score["total"],
        "technical_score": _technical_score(score["components"]),
        "score_components": score["components"],
        "entry_state": state,
        "stop_reference": _stop(row),
        "strategies": strategies,
        "listed_days": listed,
        "screening_candidate": passed and score["total"] is not None,
        "tradable": False,
        "status_note": _status_note(name, fresh, risky_name),
        "industry_basis": "current_snapshot",
    }


def _technical_score(components: Dict[str, Any]) -> Optional[float]:
    values = [components.get(name) for name in ("trend", "relative_strength", "volume", "volatility", "entry")]
    if any(value is None for value in values):
        return None
    return round(sum(float(value) for value in values), 2)


def _trend_signal(row: pd.Series) -> bool:
    close, ma20, ma60, prev, rs60 = (_float(row.get(name)) for name in ("close", "ma20", "ma60", "ma60_prev10", "rs60"))
    if None in (close, ma20, ma60, prev, rs60):
        return False
    return close > ma60 and ma20 > ma60 and ma60 > prev and rs60 > 0


def _stop(row: pd.Series) -> Optional[float]:
    close, atr = _float(row.get("close")), _float(row.get("atr14"))
    if close is None or atr is None:
        return None
    return round(close - 2.0 * atr, 4)


def _status_note(name: Optional[str], fresh: bool, risky_name: bool) -> str:
    if not name or not fresh:
        return "当前名称或行情日期对不上，不能核实股票状态"
    if risky_name:
        return "当前名称显示风险警示或退市整理，只按当前名称过滤，不回写历史"
    return "当前状态来自行情快照，不是历史 ST 表"


def _fresh(quote_date: Optional[str], as_of: str) -> bool:
    if not quote_date:
        return False
    try:
        left = datetime.strptime(quote_date[:10], "%Y-%m-%d")
        right = datetime.strptime(as_of, "%Y-%m-%d")
    except ValueError:
        return False
    return abs((left - right).days) <= 10


def _config(strategy_id: str, codes: List[str], start: str, end: str) -> Dict[str, Any]:
    return {
        "mode": "diagnostic",
        "score_mode": "explicit_signal",
        "strategy_id": strategy_id,
        "suite": "v1.1",
        "validity": "SURVIVORSHIP_BIASED",
        "start_date": start,
        "end_date": end,
        "volume_unit": "share",
        "codes": codes,
        "assumptions": {
            "commission_rate": 0.0003,
            "commission_min": 5.0,
            "slippage_bps": 1.0,
            "price_limit_pct_by_board": {"SH_MAIN": 10, "SZ_MAIN": 10, "SH_STAR": 20, "SZ_CHINEXT": 20, "ETF": 10},
            "min_buy_lot_by_board": {"SH_MAIN": 100, "SZ_MAIN": 100, "SH_STAR": 200, "SZ_CHINEXT": 100, "ETF": 100},
            "accept_no_corporate_action_table": True,
        },
        "entry": {"grades": ["A"], "entry_statuses": ["CONFIRMED"]},
        "exit": {"exit_signals": ["EXIT", "ATR_STOP"], "exit_on_filter": False, "max_holding_trading_days": 40},
        "portfolio": {
            "initial_capital": 1_000_000,
            "max_positions": 10,
            "single_position_limit": 0.10,
            "reserve_cash_rate": 0,
            "risk_per_trade": 0.005,
            "sizing": "fixed_risk",
            "allow_short": False,
            "allow_leverage": False,
        },
        "limitations": [
            "股票池是当前仍能取到不复权行情的样本，标记 SURVIVORSHIP_BIASED，不能当作全市场无偏收益。",
            "历史 ST、退市和停牌时间表没有核验。引擎只接受明确状态，这次把样本标成 NORMAL 才能走出诊断成交，所以不是正式交易。",
            "涨跌幅、申报单位、佣金和 1 个基点滑点是诊断假设。",
            "止损用最低价触发，成交放在下一交易日开盘，不按止损价成交。",
            "指标直接使用不复权价格，除权日会跳空，不是点时复权。",
            "相对强度排名只在本次样本内部。",
        ],
    }


def _write_run_db(path: Path, bars: pd.DataFrame, index: pd.DataFrame, meta: pd.DataFrame, codes: List[str], dates: List[str], strategy_id: str) -> None:
    if path.exists():
        path.unlink()
    chosen = set(dates)
    use_bars = bars[bars["symbol"].isin(codes) & bars["trade_date"].isin(chosen)][
        ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
    ]
    use_index = index[index["trade_date"].isin(chosen)][["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]]
    history = bars[bars["symbol"].isin(codes)].sort_values(["symbol", "trade_date"]).copy()
    listed = history[["symbol", "trade_date"]].copy()
    listed["listed_days"] = history.groupby("symbol").cumcount().to_numpy() + 1
    panel = _prepare_exit_flags(_panel(history, index))
    panel = panel.merge(listed, on=["symbol", "trade_date"], how="left")
    panel = panel[panel["trade_date"].isin(chosen)].copy()
    signals = [_signal_row(row, strategy_id) for _, row in panel.iterrows()]
    status_rows = []
    meta_index = meta.set_index("symbol")
    for _, row in panel.iterrows():
        industry = None
        if "industry_name" in meta_index.columns and row["symbol"] in meta_index.index:
            industry = _text(meta_index.at[row["symbol"], "industry_name"])
        status_rows.append({
            "symbol": row["symbol"],
            "trade_date": row["trade_date"],
            "board": _board(str(row["symbol"])),
            "st_status": "NORMAL",
            "days_listed": int(row["listed_days"]),
            "industry": industry,
        })
    conn = sqlite3.connect(path)
    try:
        use_bars.to_sql("daily_bars_raw", conn, index=False)
        use_index.to_sql("index_bars", conn, index=False)
        pd.DataFrame(status_rows).to_sql("security_status_asof", conn, index=False)
        pd.DataFrame(signals).to_sql("strategy_signals", conn, index=False)
        conn.commit()
    finally:
        conn.close()


def _signal_row(row: pd.Series, strategy_id: str) -> Dict[str, Any]:
    close = _float(row.get("close"))
    ma20 = _float(row.get("ma20"))
    ma60 = _float(row.get("ma60"))
    ma120 = _float(row.get("ma120"))
    prev = _float(row.get("ma60_prev10"))
    rs20 = _float(row.get("rs20"))
    rs60 = _float(row.get("rs60"))
    rank = _float(row.get("rs60_rank"))
    atr = _float(row.get("atr14"))
    listed = int(row["listed_days"]) if pd.notna(row.get("listed_days")) else 0
    exit_flag = row.get("exit_ma20")
    exit_now = bool(exit_flag) if pd.notna(exit_flag) else False
    entry = False
    if listed >= 250 and None not in (close, ma20, ma60, prev, rs60):
        trend = close > ma60 and ma20 > ma60 and ma60 > prev and rs60 > 0
        if strategy_id == "E01":
            entry = trend
        elif strategy_id == "E14":
            entry = bool(row.get("breakout_confirmed")) and None not in (ma120, rs20, rank) and ma60 > ma120 and rs20 > 0 and rank <= 0.30
        elif strategy_id == "E16":
            entry = bool(row.get("pullback_confirmed")) and trend
    stop = None
    if entry and close is not None and atr is not None:
        stop = close - 2.0 * atr
    return {
        "symbol": row["symbol"],
        "trade_date": row["trade_date"],
        "entry": 1 if entry else 0,
        "exit_signal": "EXIT" if exit_now else "HOLD",
        "score": 0.0 if not entry else float(rs60 or 0),
        "stop_price": stop,
    }


def _listed_every_day(bars: pd.DataFrame, index: pd.DataFrame, codes: List[str], start: str, end: str):
    dates = sorted({item for item in index["trade_date"].astype(str).tolist() if start <= item <= end})
    kept = []
    skipped = []
    date_set = set(dates)
    for code in codes:
        have = set(bars.loc[bars["symbol"].astype(str) == code, "trade_date"].astype(str))
        missing = date_set - have
        if missing:
            skipped.append(code)
        else:
            kept.append(code)
    return kept, dates, skipped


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


def _blocked(strategy_id: str, reason: str, results_dir: Optional[Path]) -> Dict[str, Any]:
    run_id = _run_id(strategy_id)
    out = (results_dir or RESULTS_DIR) / run_id
    out.mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": run_id,
        "status": "blocked",
        "reason": reason,
        "mode": "exploratory",
        "result_class": "BLOCKED_DATA",
        "evidence_class": "not_strategy_evidence",
        "strategy_id": strategy_id,
        "suite": "v1.1",
        "validity": "BLOCKED_DATA",
        "metrics": None,
        "limitations": [reason],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"strategy_id": strategy_id, "run_id": run_id, "run_status": "blocked", "validity": "BLOCKED_DATA", "reason": reason, "metrics": None}


def _e15_reason() -> str:
    fields = "、".join(E15_MISSING)
    return f"缺少 PIT 财务和历史分红，不能生成红利质量回测。缺这些字段：{fields}。红利 ETF 技术榜可以单独看，不能把它说成个股分红质量。"


def _latest_runs(root: Path) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    if not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        manifest_path = child / "manifest.json"
        if not child.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if manifest.get("suite") != "v1.1":
            continue
        strategy_id = manifest.get("strategy_id")
        if strategy_id not in STRATEGIES:
            continue
        found[strategy_id] = manifest
    return found


def _status_label(strategy_id: str, run: Optional[Dict[str, Any]]) -> str:
    if run is None:
        if strategy_id == "E15":
            return "缺少 PIT 财务"
        if strategy_id == "E13":
            return "缺少历史行业"
        if STORE_PATH.is_file():
            return "可运行"
        return "等待不复权行情"
    if run.get("status") == "completed":
        return "回测完成"
    if run.get("status") == "blocked":
        return "数据不足"
    return str(run.get("status") or "未知")


def _read_store():
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        bars = pd.read_sql_query("SELECT * FROM daily_bars_raw", conn)
        index = pd.read_sql_query("SELECT * FROM index_bars", conn)
        meta = pd.read_sql_query("SELECT * FROM symbol_meta", conn)
    finally:
        conn.close()
    bars["trade_date"] = bars["trade_date"].astype(str)
    index["trade_date"] = index["trade_date"].astype(str)
    meta["symbol"] = meta["symbol"].astype(str)
    bars = bars.drop_duplicates(["symbol", "trade_date"])
    index = index.drop_duplicates(["symbol", "trade_date"])
    meta = meta.drop_duplicates("symbol")
    if "industry_name" not in meta.columns:
        meta["industry_name"] = pd.NA
    return bars, index, meta


def _prepare_exit_flags(panel: pd.DataFrame) -> pd.DataFrame:
    out = panel.sort_values(["symbol", "trade_date"]).copy()
    prev_close = out.groupby("symbol")["close"].shift(1)
    prev_ma = out.groupby("symbol")["ma20"].shift(1)
    out["exit_ma20"] = (out["close"] < out["ma20"]) & (prev_close < prev_ma)
    return out


def _run_id(strategy_id: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"{strategy_id}_v11_{stamp}"


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_json_ready(payload), ensure_ascii=False, indent=2), encoding="utf-8")


def _json_ready(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if value is pd.NA:
        return None
    return value


def _float(value: Any) -> Optional[float]:
    if value is None or value is pd.NA or pd.isna(value):
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _text(value: Any) -> Optional[str]:
    if value is None or value is pd.NA or pd.isna(value):
        return None
    text = str(value).strip()
    return text or None


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None
