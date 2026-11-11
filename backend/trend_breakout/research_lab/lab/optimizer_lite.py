"""单票满仓买卖规则搜索。每笔交易独立使用 10 万元，不是组合账户。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from .daily_universe import (
    LABELS,
    RESULTS_DIR,
    STRUCTURAL_REASONS,
    _board,
    _feature_panel,
    _load_benchmark,
    _load_context,
    _normalize_bars,
    _text_or_none,
)
from .features import add_indicators
from .historical_trend import GRADE_RANK, grade_at_least
from ..trading_rules_provider import RuleError, commission, limit_pct, min_buy_lot, stamp_tax

CAPITAL = 100_000.0
SEED = 20261108
MIN_TRADES = 30
LITE_DIR = RESULTS_DIR / "v13_lite"
LOCK_FILE = LITE_DIR / "search.lock"
SUMMARY_FILE = LITE_DIR / "summary.json"
BASELINE_RUN = "DYN_B01_hold_60_20261108_215232_319744"
ASSUMPTIONS = {
    "commission_rate": 0.0003,
    "commission_min": 5.0,
    "slippage_bps": 1.0,
    "price_limit_pct_by_board": {"SH_MAIN": 10, "SZ_MAIN": 10, "SH_STAR": 20, "SZ_CHINEXT": 20, "ETF": 10},
    "min_buy_lot_by_board": {"SH_MAIN": 100, "SZ_MAIN": 100, "SH_STAR": 200, "SZ_CHINEXT": 100, "ETF": 100},
}
HORIZONS = (5, 10, 20, 40, 60)
GRADE_ALIASES = {"A_PLUS": "A+", "A_AND_ABOVE": "A", "A+": "A+", "A": "A"}

ENTRY_TEXT = {
    "B01": "收盘价从 MA20 下方转到上方",
    "B02": "MA20 上穿 MA60",
    "B03": "收盘价突破前 10 日最高价（不含当日）",
    "B04": "收盘价突破前 20 日最高价（不含当日）",
    "B05": "收盘价突破前 40 日最高价（不含当日）",
    "B06": "收盘价突破前 60 日最高价（不含当日）",
    "B07": "MA20 回踩后重新转强：前一日处于回踩等待，当日收盘高于前一日最高价和 MA20，且成交量不低于 5 日均量",
    "B08": "MA60 回踩后重新转强：前一日收盘高于 MA120、MA60 高于 10 日前、近 8 日低点距离 MA60 不超过 1 倍 ATR、近 5 日缩量且收盘低于近 8 日高点；当日收盘高于前一日最高价和 MA60，成交量不低于 5 日均量",
    "B09": "缩量回踩后放量：前一日成交量低于 20 日均量，且前一日最低价距离 MA20 不超过 1 倍 ATR；当日成交量至少为 20 日均量的 1.2 倍，收盘高于前一日和 MA20",
    "B10": "RSI 低位转强：前一日 RSI14 低于 40，当日 RSI14 高于前一日，且收盘高于 MA60",
    "B11": "波动率收缩后突破：20 日波动率低于其前 20 日均值，且收盘突破前 20 日最高价（不含当日）",
    "B12": "趋势评分不低于 80，RS60 为正，且 RS60 在当日样本内排名前 30%",
}
EXIT_TEXT = {
    "hold_5": "买入当日计为第 1 个交易日，满 5 个交易日后于下一交易日开盘卖出",
    "hold_10": "买入当日计为第 1 个交易日，满 10 个交易日后于下一交易日开盘卖出",
    "hold_20": "买入当日计为第 1 个交易日，满 20 个交易日后于下一交易日开盘卖出",
    "hold_40": "买入当日计为第 1 个交易日，满 40 个交易日后于下一交易日开盘卖出",
    "hold_60": "买入当日计为第 1 个交易日，满 60 个交易日后于下一交易日开盘卖出",
    "hold_80": "买入当日计为第 1 个交易日，满 80 个交易日后于下一交易日开盘卖出",
    "ma20": "收盘价低于 MA20 后，下一交易日开盘卖出",
    "ma60": "收盘价低于 MA60 后，下一交易日开盘卖出",
    "atr_1.5": "止损价为信号日收盘价减 1.5 倍 ATR，不移动；最低价触及后下一交易日开盘卖出",
    "atr_2": "止损价为信号日收盘价减 2 倍 ATR，不移动；最低价触及后下一交易日开盘卖出",
    "atr_2.5": "止损价为信号日收盘价减 2.5 倍 ATR，不移动；最低价触及后下一交易日开盘卖出",
    "trail_high_2": "止损价为持仓以来最高价减 2 倍 ATR，只上移；最低价触及后下一交易日开盘卖出",
    "trail_high_3": "止损价为持仓以来最高价减 3 倍 ATR，只上移；最低价触及后下一交易日开盘卖出",
    "profit_5": "收盘价不低于含费成本的 5% 后，下一交易日开盘卖出，不按止盈价模拟盘中成交",
    "profit_8": "收盘价不低于含费成本的 8% 后，下一交易日开盘卖出，不按止盈价模拟盘中成交",
    "profit_10": "收盘价不低于含费成本的 10% 后，下一交易日开盘卖出，不按止盈价模拟盘中成交",
    "profit_15": "收盘价不低于含费成本的 15% 后，下一交易日开盘卖出，不按止盈价模拟盘中成交",
    "profit_20": "收盘价不低于含费成本的 20% 后，下一交易日开盘卖出，不按止盈价模拟盘中成交",
    "grade_drop": "趋势评级跌破 A 后，下一交易日开盘卖出。没有评级的日子不据此卖出",
    "trend_atr": "连续两日收盘低于 MA20，或收盘低于 MA60，或最低价触及只上移的 2 倍 ATR 止损后，下一交易日开盘卖出",
    "hold_60_trail2": "满 60 个交易日，或最低价触及只上移的 2 倍 ATR 止损，任一成立后下一交易日开盘卖出",
}
HOLD_DAYS = {
    "hold_5": 5, "hold_10": 10, "hold_20": 20, "hold_40": 40, "hold_60": 60, "hold_80": 80, "hold_60_trail2": 60,
}
PROFIT_PCT = {"profit_5": 0.05, "profit_8": 0.08, "profit_10": 0.10, "profit_15": 0.15, "profit_20": 0.20}
# 不放进 EXIT_TEXT，避免网格搜索把每种买入都再乘一遍。只给指定策略使用。
COMBO_EXIT = {
    "hold_80_profit_5": (80, 0.05),
    "hold_80_profit_8": (80, 0.08),
    "hold_80_profit_10": (80, 0.10),
    "hold_80_profit_15": (80, 0.15),
    "hold_80_profit_20": (80, 0.20),
}
for _combo_name, (_combo_hold, _combo_pct) in COMBO_EXIT.items():
    HOLD_DAYS[_combo_name] = _combo_hold
    PROFIT_PCT[_combo_name] = _combo_pct


def exit_text(name: str) -> str:
    if name in EXIT_TEXT:
        return EXIT_TEXT[name]
    pair = COMBO_EXIT.get(name)
    if not pair:
        return str(name)
    hold, pct = pair
    level = int(pct * 100)
    return (
        f"买入当日计为第 1 个交易日。收盘价不低于含费成本的 {level}% 后，下一交易日开盘卖出；"
        f"否则满 {hold} 个交易日后于下一交易日开盘卖出。不按止盈价模拟盘中成交"
    )
INITIAL_ATR = {"atr_1.5": 1.5, "atr_2": 2.0, "atr_2.5": 2.5}
HIGH_TRAIL = {"trail_high_2": 2.0, "trail_high_3": 3.0}
CLOSE_TRAIL = {"trend_atr": 2.0, "hold_60_trail2": 2.0}
PRIMARY_EXITS = ["hold_20", "hold_60", "ma20", "ma60", "atr_2", "trail_high_2", "profit_10", "grade_drop"]
FILTERS = [
    ("rs60_positive", {"rs60_positive": True}),
    ("rs60_top30", {"rs60_top": 0.30}),
    ("rs20_positive", {"rs20_positive": True}),
    ("vol_1_2", {"vol_min": 1.2}),
    ("vol_1_5", {"vol_min": 1.5}),
    ("index_ma60", {"market": "above_ma60"}),
    ("grade_aplus", {"min_grade": "A+"}),
    ("score_top5", {"score_top": 5}),
    ("score_top10", {"score_top": 10}),
]
BASELINE = {
    "strategy_id": "baseline_ma20_hold60",
    "run_id": BASELINE_RUN,
    "note": "这是 V1.2 连续组合账户的固定对照，不是本次单票满仓统计，也不会被本搜索覆盖。",
    "total_return": 0.12384172703650043,
    "max_drawdown": -0.16177007467323368,
    "closed_trades": 94,
    "win_rate": 0.5425531914893617,
    "final_equity": 112384.17270365004,
    "entry": "收盘价从 MA20 下方转到上方",
    "exit": "持有 60 个交易日",
    "account": "10 万元组合账户，最多 10 只，等权",
    "labels": list(LABELS),
}


def _num(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _flag(series: pd.Series) -> pd.Series:
    return series.where(series.notna(), False).astype(bool)


def blank_spec(entry: str = "B01", exit_name: str = "hold_60", grade: str = "A") -> Dict[str, Any]:
    return {
        "entry": entry,
        "exit": exit_name,
        "min_grade": grade,
        "score_top": None,
        "rs60_positive": False,
        "rs60_top": None,
        "rs20_positive": False,
        "vol_min": None,
        "market": "none",
        "capital": CAPITAL,
    }


def _apply_grade(spec: Dict[str, Any], grade: str) -> Dict[str, Any]:
    out = dict(spec)
    if grade == "A+":
        out["min_grade"] = "A+"
    return out


def catalog(grade: str = "A") -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    head = ["hold_20", "hold_60", "ma20", "atr_2"]
    for exit_name in head:
        for entry in ENTRY_TEXT:
            specs.append(_apply_grade(blank_spec(entry, exit_name, "A"), grade))
    for exit_name in ("hold_60", "ma20", "atr_2"):
        for _name, delta in FILTERS:
            spec = blank_spec("B01", exit_name, "A")
            spec.update(delta)
            specs.append(_apply_grade(spec, grade))
    rest = [name for name in EXIT_TEXT if name not in head]
    for exit_name in rest:
        for entry in ENTRY_TEXT:
            specs.append(_apply_grade(blank_spec(entry, exit_name, "A"), grade))
    unique = []
    seen = set()
    for spec in specs:
        key = json.dumps(spec, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        unique.append(spec)
    return unique


def _extra_filter(spec: Dict[str, Any], grade: str) -> bool:
    if spec.get("rs60_positive") or spec.get("rs20_positive") or spec.get("rs60_top") or spec.get("vol_min") or spec.get("score_top"):
        return True
    if spec.get("market") not in (None, "none"):
        return True
    if grade != "A+" and spec.get("min_grade") == "A+":
        return True
    return False


def neighbor_specs(parent: Dict[str, Any], grade: str) -> List[Dict[str, Any]]:
    out = []
    for exit_name in EXIT_TEXT:
        if exit_name == parent["exit"]:
            continue
        nxt = dict(parent)
        nxt["exit"] = exit_name
        out.append(_apply_grade(nxt, grade))
    if not _extra_filter(parent, grade):
        for _name, delta in FILTERS:
            nxt = dict(parent)
            nxt.update(delta)
            out.append(_apply_grade(nxt, grade))
    return out


def random_spec(rng: random.Random, grade: str) -> Dict[str, Any]:
    spec = blank_spec(rng.choice(list(ENTRY_TEXT)), rng.choice(list(EXIT_TEXT)), "A")
    if rng.random() < 0.45:
        _name, delta = rng.choice(FILTERS)
        spec.update(delta)
    return _apply_grade(spec, grade)


def iter_candidates(grade: str, parent: Optional[Dict[str, Any]] = None, seed: int = SEED):
    for spec in catalog(grade):
        yield spec
    if parent is not None:
        for spec in neighbor_specs(parent, grade):
            yield spec
    rng = random.Random(seed)
    for _ in range(8000):
        yield random_spec(rng, grade)


def config_hash(spec: Dict[str, Any], start: str, end: str, data_version: str) -> str:
    body = {
        "spec": spec,
        "start": start,
        "end": end,
        "data_version": data_version,
        "costs": {key: ASSUMPTIONS[key] for key in ("commission_rate", "commission_min", "slippage_bps")},
        "capital": CAPITAL,
        "method": "independent_full_capital_v13_lite",
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def strategy_id(digest: str) -> str:
    return f"L{digest}"


def filter_label(spec: Dict[str, Any]) -> str:
    parts = ["A+及以上" if spec.get("min_grade") == "A+" else "A及以上"]
    if spec.get("score_top"):
        parts.append(f"当日评分前{int(spec['score_top'])}名")
    if spec.get("rs60_positive"):
        parts.append("RS60大于0")
    if spec.get("rs60_top"):
        parts.append(f"RS60前{int(float(spec['rs60_top']) * 100)}%")
    if spec.get("rs20_positive"):
        parts.append("RS20大于0")
    if spec.get("vol_min"):
        parts.append(f"成交量不低于20日均量的{spec['vol_min']}倍")
    if spec.get("market") == "above_ma60":
        parts.append("沪深300收盘高于MA60")
    return "，".join(parts)


def rules_of(spec: Dict[str, Any]) -> Dict[str, str]:
    return {
        "buy": ENTRY_TEXT[spec["entry"]] + "。信号只用当日收盘及以前的数据，下一交易日开盘买入。",
        "sell": EXIT_TEXT[spec["exit"]] + "。",
        "filter": filter_label(spec),
        "sizing": "每笔独立使用 100000 元满仓，不与其他股票共享资金。同一股票有未完成交易时不再开新仓。",
    }


def _buy_fill(trade_date: str, prev_close: Optional[float], raw_open: Optional[float], volume: Optional[float], board: str, days_listed: Optional[int]):
    if raw_open is None or volume is None or volume <= 0:
        return None, "no_liquidity"
    if prev_close is None:
        return None, "no_prev_close"
    try:
        pct = limit_pct(board, "NORMAL", days_listed, "diagnostic", ASSUMPTIONS)
        lot = min_buy_lot(board, "diagnostic", ASSUMPTIONS)
    except RuleError as exc:
        return None, f"rule:{exc}"
    if raw_open >= round(prev_close * (1 + pct / 100.0), 2):
        return None, "limit_up"
    fill = raw_open * (1 + ASSUMPTIONS["slippage_bps"] / 10000.0)
    quantity = int(CAPITAL / fill / lot) * lot
    while quantity >= lot:
        amount = quantity * fill
        fee = commission(amount, "diagnostic", ASSUMPTIONS)["commission"]
        if amount + fee <= CAPITAL + 1e-8:
            return {"quantity": quantity, "fill": fill, "amount": amount, "commission": fee, "debit": amount + fee}, None
        quantity -= lot
    return None, "below_min_lot_or_cash"


def _sell_fill(trade_date: str, prev_close: Optional[float], raw_open: Optional[float], volume: Optional[float], quantity: int, board: str, days_listed: Optional[int]):
    if raw_open is None or volume is None or volume <= 0:
        return None, "no_liquidity"
    if prev_close is None:
        return None, "no_prev_close"
    try:
        pct = limit_pct(board, "NORMAL", days_listed, "diagnostic", ASSUMPTIONS)
    except RuleError as exc:
        return None, f"rule:{exc}"
    if raw_open <= round(prev_close * (1 - pct / 100.0), 2):
        return None, "limit_down"
    fill = raw_open * (1 - ASSUMPTIONS["slippage_bps"] / 10000.0)
    amount = quantity * fill
    fee = commission(amount, "diagnostic", ASSUMPTIONS)["commission"]
    # ETF 二级市场不收股票印花税。股票卖出仍走原来的印花税规则。
    tax = 0.0 if board == "ETF" else stamp_tax(trade_date, amount, True, "diagnostic", ASSUMPTIONS)["stamp_tax"]
    return {"fill": fill, "amount": amount, "commission": fee, "stamp_tax": tax, "proceeds": amount - fee - tax}, None


def _trend_break(i: int, close, ma20, ma60) -> bool:
    if close[i] is None:
        return False
    below_ma20 = i > 0 and None not in (close[i], ma20[i], close[i - 1], ma20[i - 1]) and close[i] < ma20[i] and close[i - 1] < ma20[i - 1]
    below_ma60 = ma60[i] is not None and close[i] < ma60[i]
    return below_ma20 or below_ma60


def _exit_reason(exit_name: str, i: int, buy_i: int, stop: Optional[float], avg_cost: float, close, high, low, ma20, ma60, grade) -> Optional[str]:
    if stop is not None and low[i] is not None and low[i] <= stop:
        return "最高价移动止盈" if exit_name in HIGH_TRAIL else "ATR止损"
    pct = PROFIT_PCT.get(exit_name)
    if pct is not None and close[i] is not None and avg_cost > 0 and close[i] >= avg_cost * (1 + pct):
        return f"固定止盈{int(pct * 100)}%"
    if exit_name == "ma20" and None not in (close[i], ma20[i]) and close[i] < ma20[i]:
        return "收盘跌破MA20"
    if exit_name == "ma60" and None not in (close[i], ma60[i]) and close[i] < ma60[i]:
        return "收盘跌破MA60"
    if exit_name == "grade_drop" and grade[i] is not None and not grade_at_least(grade[i], "A"):
        return "评级跌破A"
    if exit_name == "trend_atr" and _trend_break(i, close, ma20, ma60):
        return "趋势破坏"
    hold = HOLD_DAYS.get(exit_name)
    if hold is not None and i - buy_i + 1 >= hold:
        return f"持有{hold}个交易日"
    return None


def _needs_stop(exit_name: str) -> bool:
    return exit_name in INITIAL_ATR or exit_name in HIGH_TRAIL or exit_name in CLOSE_TRAIL


def _signal_stop(exit_name: str, i: int, high, close, atr) -> Optional[float]:
    if atr[i] is None:
        return None
    if exit_name in HIGH_TRAIL:
        if high[i] is None:
            return None
        return high[i] - HIGH_TRAIL[exit_name] * atr[i]
    if exit_name in INITIAL_ATR:
        if close[i] is None:
            return None
        return close[i] - INITIAL_ATR[exit_name] * atr[i]
    if exit_name in CLOSE_TRAIL:
        if close[i] is None:
            return None
        return close[i] - CLOSE_TRAIL[exit_name] * atr[i]
    return None


def _ratchet(exit_name: str, trade: Dict[str, Any], i: int, high, close, atr) -> None:
    if exit_name in HIGH_TRAIL and high[i] is not None and atr[i] is not None:
        trade["run_high"] = max(float(trade["run_high"]), high[i])
        candidate = trade["run_high"] - HIGH_TRAIL[exit_name] * atr[i]
        if trade["stop"] is None or candidate > trade["stop"]:
            trade["stop"] = candidate
    elif exit_name in CLOSE_TRAIL and close[i] is not None and atr[i] is not None:
        candidate = close[i] - CLOSE_TRAIL[exit_name] * atr[i]
        if trade["stop"] is None or candidate > trade["stop"]:
            trade["stop"] = candidate


def _horizon_returns(buy_i: int, debit: float, quantity: int, dates, opens, prev, volume, board, listed) -> Dict[str, Optional[float]]:
    out = {}
    for horizon in HORIZONS:
        target = buy_i + horizon
        if target >= len(dates):
            out[str(horizon)] = None
            continue
        sold, _reason = _sell_fill(dates[target], prev[target], opens[target], volume[target], quantity, board, listed[target])
        if sold is None:
            out[str(horizon)] = None
            continue
        out[str(horizon)] = ((CAPITAL - debit) + sold["proceeds"] - CAPITAL) / CAPITAL
    return out


def walk_symbol(code: str, book: Dict[str, Any], entry: Sequence[bool], exit_name: str, entry_name: str, with_horizons: bool = True) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, int]]:
    dates = book["dates"]
    opens, high, low, close = book["open"], book["high"], book["low"], book["close"]
    volume, prev, ma20, ma60 = book["volume"], book["prev_close"], book["ma20"], book["ma60"]
    atr, grade, listed = book["atr"], book["grade"], book["days_listed"]
    board = book["board"]
    trades: List[Dict[str, Any]] = []
    counts = {"limit_up": 0, "limit_down": 0, "buy_rejected": 0}
    pending = None
    held = None
    for i, trade_date in enumerate(dates):
        if pending and pending["exec"] == i:
            if pending["side"] == "BUY" and held is None:
                fill, reason = _buy_fill(trade_date, prev[i], opens[i], volume[i], board, listed[i])
                if fill is None:
                    counts["buy_rejected"] += 1
                    if reason == "limit_up":
                        counts["limit_up"] += 1
                else:
                    held = {
                        "symbol": code,
                        "signal_date": dates[pending["signal"]],
                        "buy_date": trade_date,
                        "buy_index": i,
                        "buy_price": fill["fill"],
                        "quantity": fill["quantity"],
                        "buy_amount": fill["amount"],
                        "buy_commission": fill["commission"],
                        "debit": fill["debit"],
                        "avg_cost": fill["debit"] / fill["quantity"],
                        "stop": pending["stop"],
                        "run_high": high[pending["signal"]] if high[pending["signal"]] is not None else opens[i],
                        "buy_grade": grade[pending["signal"]],
                        "buy_reason": ENTRY_TEXT.get(entry_name, entry_name),
                        "entry": entry_name,
                        "exit": exit_name,
                    }
                pending = None
            elif pending["side"] == "SELL" and held is not None:
                fill, reason = _sell_fill(trade_date, prev[i], opens[i], volume[i], held["quantity"], board, listed[i])
                if fill is None:
                    if reason == "limit_down":
                        counts["limit_down"] += 1
                    pending = None
                else:
                    end_cash = (CAPITAL - held["debit"]) + fill["proceeds"]
                    net = end_cash - CAPITAL
                    trades.append({
                        "symbol": code,
                        "signal_date": held["signal_date"],
                        "buy_date": held["buy_date"],
                        "buy_price": held["buy_price"],
                        "quantity": held["quantity"],
                        "buy_amount": held["buy_amount"],
                        "buy_commission": held["buy_commission"],
                        "sell_signal_date": dates[pending["signal"]],
                        "sell_date": trade_date,
                        "sell_price": fill["fill"],
                        "sell_amount": fill["amount"],
                        "sell_commission": fill["commission"],
                        "stamp_tax": fill["stamp_tax"],
                        "net": net,
                        "net_return": net / CAPITAL,
                        "capital": CAPITAL,
                        "buy_reason": held["buy_reason"],
                        "sell_reason": pending["reason"],
                        "buy_grade": held["buy_grade"],
                        "holding_sessions": i - held["buy_index"],
                        "entry": entry_name,
                        "exit": exit_name,
                        "horizons": _horizon_returns(held["buy_index"], held["debit"], held["quantity"], dates, opens, prev, volume, board, listed) if with_horizons else {},
                    })
                    held = None
                    pending = None
        if held is not None and pending is None:
            reason = _exit_reason(exit_name, i, held["buy_index"], held["stop"], held["avg_cost"], close, high, low, ma20, ma60, grade)
            if reason and i + 1 < len(dates):
                pending = {"side": "SELL", "exec": i + 1, "signal": i, "reason": reason}
            _ratchet(exit_name, held, i, high, close, atr)
        elif held is None and pending is None and entry[i] and i + 1 < len(dates):
            stop = _signal_stop(exit_name, i, high, close, atr)
            if _needs_stop(exit_name) and stop is None:
                continue
            pending = {"side": "BUY", "exec": i + 1, "signal": i, "stop": stop}
    open_trade = None
    if held is not None:
        open_trade = {
            "symbol": code,
            "signal_date": held["signal_date"],
            "buy_date": held["buy_date"],
            "buy_price": held["buy_price"],
            "quantity": held["quantity"],
            "buy_grade": held["buy_grade"],
            "status": "open",
            "note": "尚未卖出，不计入胜率",
        }
    return trades, open_trade, counts


def entry_mask(book: Dict[str, Any], spec: Dict[str, Any], prepared: Dict[str, Any]) -> List[bool]:
    dates = prepared["dates"]
    entry = book["entries"][spec["entry"]]
    mask = []
    top_key = (spec.get("min_grade") or "A", spec.get("score_top"))
    tops = prepared["tops"].get(top_key, {})
    for i, day in enumerate(dates):
        ok = bool(entry[i])
        ok = ok and (book["aplus"][i] if spec.get("min_grade") == "A+" else book["eligible"][i])
        if spec.get("score_top"):
            ok = ok and book["code"] in tops.get(day, ())
        rs60 = book["rs60"][i]
        if spec.get("rs60_positive"):
            ok = ok and rs60 is not None and rs60 > 0
        if spec.get("rs60_top") is not None:
            rank = book["rs60_rank"][i]
            ok = ok and rank is not None and rank <= float(spec["rs60_top"])
        if spec.get("rs20_positive"):
            rs20 = book["rs20"][i]
            ok = ok and rs20 is not None and rs20 > 0
        if spec.get("vol_min") is not None:
            ratio = book["vol_ratio"][i]
            ok = ok and ratio is not None and ratio >= float(spec["vol_min"])
        if spec.get("market") == "above_ma60":
            ok = ok and prepared["market_above_ma60"][i]
        mask.append(ok)
    return mask


def run_spec(prepared: Dict[str, Any], spec: Dict[str, Any]) -> Dict[str, Any]:
    trades: List[Dict[str, Any]] = []
    opens = []
    counts = {"limit_up": 0, "limit_down": 0, "buy_rejected": 0}
    for code, book in prepared["symbols"].items():
        done, still, part = walk_symbol(code, book, entry_mask(book, spec, prepared), spec["exit"], spec["entry"])
        trades.extend(done)
        if still:
            opens.append(still)
        for key in counts:
            counts[key] += part[key]
    trades.sort(key=lambda item: (item["buy_date"], item["symbol"]))
    metrics = summarize(trades)
    metrics["open_count"] = len(opens)
    metrics["limit_up_rejects"] = counts["limit_up"]
    metrics["limit_down_rejects"] = counts["limit_down"]
    metrics["buy_rejects"] = counts["buy_rejected"]
    metrics["conclusion"] = conclusion(metrics)
    return {"trades": trades, "open_trades": opens, "metrics": metrics, "rejects": counts}


def summarize(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    completed = [item for item in trades if item.get("sell_date")]
    returns = [float(item["net_return"]) for item in completed]
    nets = [float(item["net"]) for item in completed]
    wins = [value for value in returns if value > 0]
    losses = [value for value in returns if value < 0]
    win_nets = [value for value in nets if value > 0]
    loss_nets = [value for value in nets if value < 0]
    count = len(completed)
    win_rate = None if count == 0 else len(wins) / count
    avg_return = None if count == 0 else sum(returns) / count
    avg_win = None if not wins else sum(wins) / len(wins)
    avg_loss_abs = None if not losses else abs(sum(losses) / len(losses))
    if win_rate is None:
        expectancy = None
    else:
        expectancy = win_rate * (avg_win or 0.0) - (1 - win_rate) * (avg_loss_abs or 0.0)
    gross_profit = sum(win_nets)
    gross_loss = abs(sum(loss_nets))
    if gross_loss == 0:
        profit_factor = None
        profit_factor_ok = gross_profit > 0
    else:
        profit_factor = gross_profit / gross_loss
        profit_factor_ok = profit_factor > 1
    concentrated = bool(win_nets) and max(win_nets) / sum(win_nets) > 0.5
    holdings = [int(item["holding_sessions"]) for item in completed if item.get("holding_sessions") is not None]
    years: Dict[str, List[float]] = {}
    for item in completed:
        years.setdefault(str(item["sell_date"])[:4], []).append(float(item["net_return"]))
    horizons = {}
    for horizon in HORIZONS:
        values = []
        for item in completed:
            value = (item.get("horizons") or {}).get(str(horizon))
            if value is not None:
                values.append(float(value))
        horizons[str(horizon)] = None if not values else sum(values) / len(values)
    ordered = sorted(returns)
    median = None if not ordered else ordered[len(ordered) // 2] if len(ordered) % 2 else (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]) / 2
    low, high = _wilson(len(wins), count)
    return {
        "trade_count": count,
        "win_count": len(wins),
        "loss_count": len(losses),
        "flat_count": count - len(wins) - len(losses),
        "win_rate": win_rate,
        "win_rate_low": low,
        "win_rate_high": high,
        "avg_net_return": avg_return,
        "avg_net_profit": None if count == 0 else sum(nets) / count,
        "max_single_loss": None if not nets else min(nets),
        "avg_win": avg_win,
        "avg_loss": None if not losses else sum(losses) / len(losses),
        "avg_loss_abs": avg_loss_abs,
        "payoff": None if not avg_win or not avg_loss_abs else avg_win / avg_loss_abs,
        "profit_factor": profit_factor,
        "profit_factor_ok": profit_factor_ok,
        "expectancy": expectancy,
        "median_return": median,
        "worst_return": None if not returns else min(returns),
        "best_return": None if not returns else max(returns),
        "profit_concentrated": concentrated,
        "avg_holding_sessions": None if not holdings else sum(holdings) / len(holdings),
        "full_capital": bool(completed) and all(float(item.get("capital") or 0) == CAPITAL for item in completed),
        "horizon_avg_return": horizons,
        "by_year": {year: {"count": len(values), "avg_net_return": sum(values) / len(values)} for year, values in sorted(years.items())},
    }


def _wilson(wins: int, count: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if count <= 0:
        return None, None
    p = wins / count
    z2 = z * z
    center = p + z2 / (2 * count)
    margin = z * math.sqrt(p * (1 - p) / count + z2 / (4 * count * count))
    denom = 1 + z2 / count
    return (center - margin) / denom, (center + margin) / denom


def validation_status(metrics: Dict[str, Any]) -> str:
    if int(metrics.get("trade_count") or 0) < MIN_TRADES:
        return "样本不足"
    oos_count = int(metrics.get("oos_trade_count") or 0)
    oos_avg = metrics.get("oos_avg_net_return")
    if oos_count < 10:
        return "样本外交易不足"
    if oos_avg is not None and float(oos_avg) > 0:
        return "样本外收益为正"
    return "样本外收益不为正"


def conclusion(metrics: Dict[str, Any]) -> str:
    if int(metrics.get("trade_count") or 0) < MIN_TRADES:
        return "样本不足"
    if metrics.get("avg_net_return") is None or float(metrics["avg_net_return"]) <= 0 or not metrics.get("profit_factor_ok"):
        return "没有赚钱优势"
    return "平均收益为正"


def rejection_reasons(metrics: Dict[str, Any], kind: str) -> List[str]:
    reasons = []
    if int(metrics.get("trade_count") or 0) and metrics.get("full_capital") is False:
        reasons.append("不是每笔10万元独立交易")
    if int(metrics.get("trade_count") or 0) < MIN_TRADES:
        reasons.append("样本不足")
    if kind == "return":
        if metrics.get("avg_net_return") is None:
            reasons.append("没有单笔净收益率")
        return reasons
    if metrics.get("avg_net_return") is None or float(metrics["avg_net_return"]) <= 0:
        reasons.append("平均单笔净收益不大于0")
    if not metrics.get("profit_factor_ok"):
        reasons.append("Profit Factor 不大于1")
    if kind == "avg" and metrics.get("profit_concentrated"):
        reasons.append("盈利集中在单笔交易")
    if kind == "composite":
        if int(metrics.get("oos_trade_count") or 0) < 10:
            reasons.append("样本外交易不足")
        elif metrics.get("oos_avg_net_return") is None or float(metrics["oos_avg_net_return"]) <= 0:
            reasons.append("样本外平均收益不为正")
    return reasons


def _better(left: Dict[str, Any], right: Dict[str, Any], key: str) -> bool:
    a = left["metrics"].get(key)
    b = right["metrics"].get(key)
    if a is None:
        return False
    if b is None:
        return True
    if float(a) != float(b):
        return float(a) > float(b)
    return int(left["metrics"]["trade_count"]) > int(right["metrics"]["trade_count"])


def build_boards(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    messages = {
        "return": "按每笔独立交易的平均净收益率排序，至少 30 笔完整交易。不是组合账户收益。",
        "win": "至少 30 笔、平均净收益为正、Profit Factor 大于 1。胜率旁边是 95% 置信区间。",
        "composite": "暂无合格策略",
    }

    def pack(kind: str, key: str) -> Dict[str, Any]:
        accepted = [item for item in rows if item.get("status") == "completed" and not rejection_reasons(item.get("metrics") or {}, kind)]
        def sort_key(item: Dict[str, Any]):
            metrics = item.get("metrics") or {}
            primary = metrics.get(key)
            if kind == "composite":
                secondary = metrics.get("oos_win_rate")
            elif kind == "win":
                secondary = metrics.get("trade_count")
            else:
                secondary = metrics.get("win_rate")
            return (primary is not None, float(primary or -999), float(secondary or -999))
        accepted.sort(key=lambda item: item.get("strategy_id") or "")
        accepted.sort(key=sort_key, reverse=True)
        if not accepted:
            return {"status": "NO_QUALIFIED_STRATEGY", "message": "暂无合格策略", "rows": []}
        note = messages[kind]
        if kind == "composite":
            note = "这些规则在 2025 年以后的已平仓交易里平均收益为正。排序只用样本外平均净收益和胜率，没有综合打分。这不是季度开始前冻结的选择。"
        return {"status": "OK", "message": note, "rows": [_public_row(item, index + 1) for index, item in enumerate(accepted)]}

    return {
        "avg_net_return": pack("return", "avg_net_return"),
        "win_rate": pack("win", "win_rate"),
        "composite": pack("composite", "oos_avg_net_return"),
    }


def _strategy_name(spec: Dict[str, Any]) -> Optional[str]:
    if not spec:
        return None
    return f"{spec.get('entry')} / {spec.get('exit')}"


def _public_row(item: Dict[str, Any], rank: Optional[int] = None) -> Dict[str, Any]:
    metrics = item.get("metrics") or {}
    spec = item.get("spec") or {}
    return {
        "rank": rank,
        "strategy_id": item.get("strategy_id"),
        "strategy_name": _strategy_name(spec),
        "entry": spec.get("entry"),
        "entry_rule": ENTRY_TEXT.get(spec.get("entry"), spec.get("entry")),
        "entry_label": ENTRY_TEXT.get(spec.get("entry"), spec.get("entry")),
        "exit": spec.get("exit"),
        "exit_rule": EXIT_TEXT.get(spec.get("exit"), spec.get("exit")),
        "exit_label": EXIT_TEXT.get(spec.get("exit"), spec.get("exit")),
        "filter": filter_label(spec) if spec else None,
        "initial_capital_per_trade": CAPITAL,
        "completed_trades": metrics.get("trade_count"),
        "winning_trades": metrics.get("win_count"),
        "losing_trades": metrics.get("loss_count"),
        "win_rate": metrics.get("win_rate"),
        "win_rate_low": metrics.get("win_rate_low"),
        "win_rate_high": metrics.get("win_rate_high"),
        "avg_net_return": metrics.get("avg_net_return"),
        "median_net_return": metrics.get("median_return"),
        "avg_net_profit": metrics.get("avg_net_profit"),
        "max_single_loss": metrics.get("max_single_loss"),
        "sample_start": item.get("start"),
        "sample_end": item.get("end"),
        "validation_status": metrics.get("validation_status"),
        "oos_avg_net_return": metrics.get("oos_avg_net_return"),
        "oos_win_rate": metrics.get("oos_win_rate"),
        "oos_trade_count": metrics.get("oos_trade_count"),
        "payoff": metrics.get("payoff"),
        "profit_factor": metrics.get("profit_factor"),
        "expectancy": metrics.get("expectancy"),
        "median_return": metrics.get("median_return"),
        "worst_return": metrics.get("worst_return"),
        "trade_count": metrics.get("trade_count"),
        "open_count": metrics.get("open_count"),
        "conclusion": metrics.get("conclusion"),
        "status": item.get("status"),
        "reason": item.get("reason"),
    }


def quarter_slices(dates: Sequence[str]) -> List[Dict[str, str]]:
    if not dates:
        return []
    last = dates[-1]
    found = []
    year = 2025
    while f"{year}-01-01" <= last:
        for quarter, start_month, end_month, end_day in ((1, 1, 3, 31), (2, 4, 6, 30), (3, 7, 9, 30), (4, 10, 12, 31)):
            start = f"{year}-{start_month:02d}-01"
            end = f"{year}-{end_month:02d}-{end_day:02d}"
            if start > last:
                return found
            found.append({"quarter": f"{year}Q{quarter}", "start": start, "end": min(end, last)})
        year += 1
    return found


def trades_known_before(trades: Sequence[Dict[str, Any]], day: str) -> List[Dict[str, Any]]:
    return [item for item in trades if item.get("sell_date") and str(item["sell_date"]) < day]


def trades_signaled_between(trades: Sequence[Dict[str, Any]], start: str, end: str) -> List[Dict[str, Any]]:
    return [item for item in trades if item.get("sell_date") and start <= str(item.get("signal_date")) <= end]


def walk_forward(records: Sequence[Dict[str, Any]], dates: Sequence[str]) -> Dict[str, Any]:
    quarters = []
    for window in quarter_slices(dates):
        best = None
        best_train = None
        for record in records:
            if record.get("status") != "completed":
                continue
            train = summarize(trades_known_before(record["trades"], window["start"]))
            if rejection_reasons(train, "win"):
                continue
            candidate = {"strategy_id": record["strategy_id"], "metrics": train, "spec": record["spec"]}
            if best is None or _better(candidate, {"strategy_id": best["strategy_id"], "metrics": best_train, "spec": best["spec"]}, "win_rate"):
                best = record
                best_train = train
        if best is None:
            quarters.append({
                "quarter": window["quarter"],
                "train_end": window["start"],
                "test_start": window["start"],
                "test_end": window["end"],
                "status": "NO_QUALIFIED_STRATEGY",
                "message": "训练区间没有合格策略，该季度不交易。",
                "strategy_id": None,
                "test": None,
            })
            continue
        test = summarize(trades_signaled_between(best["trades"], window["start"], window["end"]))
        quarters.append({
            "quarter": window["quarter"],
            "train_end": window["start"],
            "test_start": window["start"],
            "test_end": window["end"],
            "status": "FROZEN",
            "strategy_id": best["strategy_id"],
            "entry_label": ENTRY_TEXT.get(best["spec"]["entry"]),
            "exit_label": EXIT_TEXT.get(best["spec"]["exit"]),
            "filter": filter_label(best["spec"]),
            "train_trade_count": best_train["trade_count"],
            "train_win_rate": best_train["win_rate"],
            "train_avg_net_return": best_train["avg_net_return"],
            "test_trade_count": test["trade_count"],
            "test_win_rate": test["win_rate"],
            "test_avg_net_return": test["avg_net_return"],
            "test_conclusion": conclusion(test) if test["trade_count"] else "样本不足",
            "frozen": True,
        })
    return {
        "method": "每季度开始前，只用已经卖出的交易选择规则。测试只统计信号日落在该季度、并且已经卖出的交易。未卖出的不计入胜率。2024 年只作训练。",
        "quarters": quarters,
    }


def frozen_reference(records: Sequence[Dict[str, Any]], dates: Sequence[str]) -> Dict[str, Any]:
    report = walk_forward(records, dates)
    by_id = {item.get("strategy_id"): item for item in records}
    pooled: List[Dict[str, Any]] = []
    for quarter in report["quarters"]:
        if quarter.get("status") != "FROZEN":
            continue
        record = by_id.get(quarter.get("strategy_id"))
        if not record:
            continue
        pooled.extend(trades_signaled_between(record.get("trades") or [], quarter["test_start"], quarter["test_end"]))
    metrics = summarize(pooled)
    latest = next((item for item in reversed(report["quarters"]) if item.get("status") == "FROZEN"), None)
    qualified = bool(
        metrics["trade_count"] >= 10
        and metrics.get("avg_net_return") is not None
        and float(metrics["avg_net_return"]) > 0
        and metrics.get("profit_factor_ok")
    )
    payload = {
        "status": "OK" if qualified else "NO_QUALIFIED_STRATEGY",
        "message": "这是季度开始前冻结的规则，在后来日期里走出的独立交易。" if qualified else "暂无合格策略",
        "note": "没有用验证季度的结果回头改规则。历史寻优冠军不会自动变成已验证策略。",
        "pooled": {
            "completed_trades": metrics["trade_count"],
            "win_rate": metrics["win_rate"],
            "win_rate_low": metrics["win_rate_low"],
            "win_rate_high": metrics["win_rate_high"],
            "avg_net_return": metrics["avg_net_return"],
            "avg_net_profit": metrics["avg_net_profit"],
            "profit_factor": metrics["profit_factor"],
        },
        "latest": latest,
        "quarters": report["quarters"],
        "method": report["method"],
    }
    if latest:
        payload["strategy_id"] = latest.get("strategy_id")
        payload["entry_rule"] = latest.get("entry_label")
        payload["exit_rule"] = latest.get("exit_label")
        payload["filter"] = latest.get("filter")
    return payload


def hindsight_oos(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    rows = []
    for record in records:
        if record.get("status") != "completed":
            continue
        metrics = summarize(trades_signaled_between(record["trades"], "2025-01-01", "2099-12-31"))
        rows.append({"strategy_id": record["strategy_id"], "spec": record["spec"], "metrics": metrics, "status": "completed"})
    board = build_boards(rows)["win_rate"]
    board["message"] = "这是按 2025 年以后的结果排序，不是季度开始前冻结的选择。历史最优不等于未来最优。"
    return board


def stable_oos(records: Sequence[Dict[str, Any]], dates: Sequence[str]) -> List[Dict[str, Any]]:
    found = []
    windows = quarter_slices(dates)
    for record in records:
        if record.get("status") != "completed":
            continue
        positive = 0
        checked = 0
        for window in windows:
            test = summarize(trades_signaled_between(record["trades"], window["start"], window["end"]))
            if test["trade_count"] < 5:
                continue
            checked += 1
            if test["avg_net_return"] is not None and test["avg_net_return"] > 0:
                positive += 1
        if positive >= 3:
            found.append({
                "strategy_id": record["strategy_id"],
                "entry_label": ENTRY_TEXT.get(record["spec"]["entry"]),
                "exit_label": EXIT_TEXT.get(record["spec"]["exit"]),
                "filter": filter_label(record["spec"]),
                "positive_quarters": positive,
                "checked_quarters": checked,
                "note": "事后观察，不是事先冻结的冠军。",
            })
    found.sort(key=lambda item: (-item["positive_quarters"], item["strategy_id"]))
    return found


def _column(frame: pd.DataFrame, dates: Sequence[str], name: str, kind: str) -> List[Any]:
    if name not in frame.columns:
        return [None if kind == "num" else False for _ in dates]
    out = []
    for day in dates:
        if day not in frame.index:
            out.append(None if kind == "num" else False)
            continue
        value = frame.at[day, name]
        if kind == "num":
            out.append(_num(value))
        elif kind == "text":
            out.append(_text_or_none(value))
        else:
            out.append(bool(value) if value is True or value is False else str(value).lower() in {"1", "true"})
    return out


def _entry_columns(frame: pd.DataFrame) -> pd.DataFrame:
    parts = [_entry_one(part) for _symbol, part in frame.groupby("symbol", sort=False)]
    if not parts:
        return frame.iloc[0:0].copy()
    return pd.concat(parts, ignore_index=True)


def _entry_one(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.sort_values("trade_date").copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    prev_close = close.shift(1)
    ma20 = out["ma20"]
    prev_ma20 = ma20.shift(1)
    ma60 = out["ma60"]
    prev_ma60 = ma60.shift(1)
    out["prev_close"] = prev_close
    out["B01"] = _flag((prev_close <= prev_ma20) & (close > ma20))
    out["B02"] = _flag((prev_ma20 <= prev_ma60) & (ma20 > ma60))
    out["B03"] = _flag(close > high.shift(1).rolling(10, min_periods=10).max())
    out["B04"] = _flag(close > out["prior_high_20"])
    out["B05"] = _flag(close > high.shift(1).rolling(40, min_periods=40).max())
    out["B06"] = _flag(close > high.shift(1).rolling(60, min_periods=60).max())
    out["B07"] = _flag(out["pullback_confirmed"]) if "pullback_confirmed" in out.columns else False
    recent_low = low.rolling(8, min_periods=8).min()
    waiting = (
        (close > out["ma120"])
        & (out["ma60"] > out["ma60_prev10"])
        & ((recent_low - out["ma60"]).abs() <= out["atr14"])
        & (out["volume"].rolling(5, min_periods=5).mean() < out["vol_ma20"])
        & (close < close.shift(1).rolling(8, min_periods=8).max())
    )
    out["B08"] = _flag(waiting.shift(1) & (close > high.shift(1)) & (close > ma60) & (out["volume"] >= out["vol_ma5"]))
    out["B09"] = _flag(
        (out["vol_ratio_20"].shift(1) < 1)
        & ((low.shift(1) - prev_ma20).abs() <= out["atr14"].shift(1))
        & (out["vol_ratio_20"] >= 1.2)
        & (close > prev_close)
        & (close > ma20)
    )
    prev_rsi = out["rsi14"].shift(1)
    out["B10"] = _flag((prev_rsi < 40) & (out["rsi14"] > prev_rsi) & (close > ma60))
    vol_base = out["volatility_20"].shift(1).rolling(20, min_periods=20).mean()
    out["B11"] = _flag((out["volatility_20"] < vol_base) & (close > out["prior_high_20"]))
    out["listed_days"] = pd.Series(range(1, len(out) + 1), index=out.index)
    return out


def _rank_maps(symbols: Dict[str, Dict[str, Any]], dates: Sequence[str]) -> Dict[Tuple[str, Optional[int]], Dict[str, set]]:
    tops: Dict[Tuple[str, Optional[int]], Dict[str, set]] = {}
    for grade, field, limit in (("A", "eligible", 5), ("A", "eligible", 10), ("A+", "aplus", 5), ("A+", "aplus", 10)):
        bucket: Dict[str, set] = {}
        for day_index, day in enumerate(dates):
            rows = []
            for code, book in symbols.items():
                if not book[field][day_index] or book["score"][day_index] is None:
                    continue
                rows.append((book["score"][day_index], code))
            rows.sort(key=lambda item: (-item[0], item[1]))
            chosen = set()
            last = None
            rank = 0
            for index, (score, code) in enumerate(rows):
                if score != last:
                    rank = index + 1
                    last = score
                if rank <= limit:
                    chosen.add(code)
            bucket[day] = chosen
        tops[(grade, limit)] = bucket
    return tops


def prepare(context: Dict[str, Any]) -> Dict[str, Any]:
    dates = [str(item) for item in context["dates"]]
    panel = _entry_columns(context["panel"])
    panel["trade_date"] = panel["trade_date"].astype(str).str.slice(0, 10)
    pool = context["pool"].copy()
    pool["trade_date"] = pool["trade_date"].astype(str).str.slice(0, 10)
    pool["symbol"] = pool["symbol"].astype(str)
    pool = pool.drop_duplicates(["symbol", "trade_date"]).set_index(["symbol", "trade_date"])
    symbols = {}
    dropped = list(context.get("dropped") or [])
    for code in context["codes"]:
        part = panel[panel["symbol"].astype(str) == code].drop_duplicates("trade_date").set_index("trade_date")
        if any(day not in part.index or _num(part.at[day, "close"]) is None for day in dates):
            dropped.append({"symbol": code, "reason": "区间内缺行情，没有补K线"})
            continue
        grade, score, rs20, rs60, rank, eligible, aplus = [], [], [], [], [], [], []
        for day in dates:
            key = (code, day)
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
            text = _text_or_none(row.get("trend_grade"))
            reason = _text_or_none(row.get("exclusion_reason"))
            structural = reason in STRUCTURAL_REASONS
            grade.append(text)
            score.append(_num(row.get("trend_score")))
            rs20.append(_num(row.get("rs20")))
            rs60.append(_num(row.get("rs60")))
            rank.append(_num(row.get("rs60_rank")))
            eligible.append((not structural) and grade_at_least(text, "A"))
            aplus.append((not structural) and grade_at_least(text, "A+"))
        book = {
            "code": code,
            "dates": dates,
            "board": _board(code),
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
            "grade": grade,
            "score": score,
            "rs20": rs20,
            "rs60": rs60,
            "rs60_rank": rank,
            "eligible": eligible,
            "aplus": aplus,
        }
        entries = {name: _column(part, dates, name, "bool") for name in ENTRY_TEXT if name != "B12"}
        entries["B12"] = [
            score[i] is not None and score[i] >= 80 and rs60[i] is not None and rs60[i] > 0 and rank[i] is not None and rank[i] <= 0.30
            for i in range(len(dates))
        ]
        book["entries"] = entries
        symbols[code] = book
    benchmark, benchmark_name = _load_benchmark()
    flags = [False for _ in dates]
    if benchmark is not None and not benchmark.empty:
        featured = add_indicators(_normalize_bars(benchmark), None)
        featured["trade_date"] = featured["trade_date"].astype(str).str.slice(0, 10)
        lookup = {}
        for _, row in featured.iterrows():
            close = _num(row.get("close"))
            ma60 = _num(row.get("ma60"))
            lookup[str(row["trade_date"])] = close is not None and ma60 is not None and close > ma60
        flags = [bool(lookup.get(day, False)) for day in dates]
    version = "unknown"
    if "data_version" in context["pool"].columns and not context["pool"].empty:
        version = str(context["pool"]["data_version"].iloc[0])
    return {
        "dates": dates,
        "symbols": symbols,
        "dropped": dropped,
        "market_above_ma60": flags,
        "tops": _rank_maps(symbols, dates),
        "benchmark": benchmark_name,
        "data_version": version,
        "start": dates[0] if dates else None,
        "end": dates[-1] if dates else None,
    }


def _code_version() -> str:
    try:
        root = Path(__file__).resolve().parents[4]
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=root, stderr=subprocess.DEVNULL, text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _lock_alive() -> bool:
    if not LOCK_FILE.is_file():
        return False
    try:
        payload = json.loads(LOCK_FILE.read_text(encoding="utf-8"))
        pid = int(payload.get("pid") or 0)
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _acquire() -> bool:
    LITE_DIR.mkdir(parents=True, exist_ok=True)
    if _lock_alive():
        return False
    LOCK_FILE.write_text(json.dumps({"pid": os.getpid(), "started_at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    return True


def _release() -> None:
    if LOCK_FILE.is_file():
        LOCK_FILE.unlink()


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _strategy_path(strategy: str) -> Path:
    if not strategy or not all(char in "0123456789abcdef" for char in strategy[1:]) or not strategy.startswith("L") or len(strategy) != 17:
        raise ValueError("strategy_id 不合法")
    return LITE_DIR / "strategies" / f"{strategy}.json"


def _load_records() -> List[Dict[str, Any]]:
    folder = LITE_DIR / "strategies"
    if not folder.is_dir():
        return []
    records = []
    for path in sorted(folder.glob("L*.json")):
        data = _read_json(path)
        if data:
            records.append(data)
    return records


def _parent_from(records: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    boards = build_boards(records)
    rows = boards["win_rate"]["rows"] or boards["avg_net_return"]["rows"]
    if not rows:
        return None
    chosen = rows[0]["strategy_id"]
    for record in records:
        if record.get("strategy_id") == chosen:
            return record.get("spec")
    return None


def _take_specs(budget: int, grade: str, start: str, end: str, data_version: str, parent: Optional[Dict[str, Any]], existing: set) -> Tuple[List[Dict[str, Any]], int]:
    chosen = []
    skipped = 0
    seen = set(existing)
    for spec in iter_candidates(grade, parent, SEED):
        digest = config_hash(spec, start, end, data_version)
        if digest in seen:
            skipped += 1
            if skipped > 20000 and len(chosen) == 0:
                break
            continue
        seen.add(digest)
        chosen.append((digest, spec))
        skipped = 0
        if len(chosen) >= budget:
            break
    return chosen, len(existing)


def _same(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) <= 1e-9
    except (TypeError, ValueError):
        return left == right


def search(budget: int = 100, grade: str = "A", start: str = "2024-01-02", end: str = "2026-11-03", results_dir: Optional[Path] = None) -> Dict[str, Any]:
    global LITE_DIR, LOCK_FILE, SUMMARY_FILE
    if budget < 1 or budget > 300:
        return {"status": "blocked", "reason": "单批数量要在 1 到 300 之间", "added": 0}
    grade = GRADE_ALIASES.get(grade, grade)
    if grade not in {"A", "A+"}:
        return {"status": "blocked", "reason": "grade 只接受 A_AND_ABOVE 或 A_PLUS", "added": 0}
    previous = (LITE_DIR, LOCK_FILE, SUMMARY_FILE)
    if results_dir is not None:
        LITE_DIR = results_dir
        LOCK_FILE = results_dir / "search.lock"
        SUMMARY_FILE = results_dir / "summary.json"
    acquired = False
    try:
        if not _acquire():
            return {"status": "running", "started": False, "added": 0, "message": "已有一轮搜索在运行"}
        acquired = True
        context = _load_context(start, end)
        if context.get("run_status") == "blocked":
            return {"status": "blocked", "reason": context.get("reason"), "added": 0}
        prepared = prepare(context)
        if not prepared["symbols"]:
            return {"status": "blocked", "reason": "没有能连续对齐的股票", "added": 0}
        existing_records = _load_records()
        existing = {item["hash"] for item in existing_records if item.get("hash")}
        chosen, _old = _take_specs(budget, grade, prepared["start"], prepared["end"], prepared["data_version"], _parent_from(existing_records), existing)
        added = 0
        failed = 0
        for index, (digest, spec) in enumerate(chosen, start=1):
            sid = strategy_id(digest)
            try:
                result = run_spec(prepared, spec)
                status = "completed"
                reason = None if result["metrics"]["trade_count"] or result["metrics"]["open_count"] else "没有完整交易"
                failed_now = False
            except Exception as exc:
                result = {"trades": [], "open_trades": [], "metrics": summarize([]), "rejects": {}}
                status = "failed"
                reason = f"{type(exc).__name__}: {exc}"
                failed_now = True
                failed += 1
            payload = {
                "strategy_id": sid,
                "hash": digest,
                "status": status,
                "reason": reason,
                "spec": spec,
                "rules": rules_of(spec),
                "metrics": result["metrics"],
                "trades": result["trades"],
                "open_trades": result["open_trades"],
                "labels": list(LABELS),
                "data_version": prepared["data_version"],
                "code_version": _code_version(),
                "seed": SEED,
                "start": prepared["start"],
                "end": prepared["end"],
                "benchmark": prepared["benchmark"],
                "limitations": [
                    "每笔交易独立使用 10 万元，不是组合账户收益。",
                    "样本标记 LIMITED_UNIVERSE 和 SURVIVORSHIP_BIASED，不能称为全市场最优。",
                    "买卖使用与成交引擎相同的佣金、印花税、涨跌停和 T+1 规则。",
                    "历史 ST 未核验。没有历史行业，也没有完整现金分红。",
                    "未完成交易不计入胜率。",
                ],
            }
            _write_json(LITE_DIR / "strategies" / f"{sid}.json", payload)
            if not failed_now:
                added += 1
            if index % 10 == 0 or index == len(chosen):
                print(f"lite {index}/{len(chosen)} {sid} trades={result['metrics']['trade_count']}", flush=True)
        summary = _build_summary(prepared, {"requested": budget, "new": len(chosen), "failed": failed, "grade": grade})
        _write_json(SUMMARY_FILE, summary)
        summary["added"] = len(chosen)
        summary["skipped_note"] = "相同配置不再重复运行。"
        return summary
    finally:
        if acquired:
            _release()
        LITE_DIR, LOCK_FILE, SUMMARY_FILE = previous


def _build_summary(prepared: Optional[Dict[str, Any]], batch: Dict[str, Any]) -> Dict[str, Any]:
    records = _load_records()
    for record in records:
        metrics = summarize(record.get("trades") or [])
        oos = summarize(trades_signaled_between(record.get("trades") or [], "2025-01-01", str(record.get("end") or "2099-12-31")))
        metrics["oos_trade_count"] = oos["trade_count"]
        metrics["oos_avg_net_return"] = oos["avg_net_return"]
        metrics["oos_win_rate"] = oos["win_rate"]
        metrics["oos_avg_net_profit"] = oos["avg_net_profit"]
        metrics["open_count"] = len(record.get("open_trades") or [])
        metrics["validation_status"] = validation_status(metrics)
        metrics["conclusion"] = conclusion(metrics)
        record["metrics"] = metrics
    dates = prepared["dates"] if prepared else []
    if not dates and records:
        start = records[0].get("start") or "2024-01-02"
        end = records[0].get("end") or "2026-11-03"
        dates = [start, end]
    boards = build_boards(records)
    oos_validation = frozen_reference(records, dates)
    positive = [item for item in records if item.get("status") == "completed" and (item["metrics"].get("avg_net_return") or 0) > 0 and item["metrics"]["trade_count"] >= MIN_TRADES]
    no_edge = [item for item in records if item.get("status") == "completed" and item["metrics"]["trade_count"] >= MIN_TRADES and item["metrics"]["conclusion"] == "没有赚钱优势"]
    return {
        "present": True,
        "method": "independent_full_capital",
        "labels": list(LABELS),
        "capital_per_trade": CAPITAL,
        "seed": SEED,
        "data_version": None if prepared is None else prepared.get("data_version"),
        "benchmark": None if prepared is None else prepared.get("benchmark"),
        "start": None if prepared is None else prepared.get("start"),
        "end": None if prepared is None else prepared.get("end"),
        "symbols": None if prepared is None else len(prepared.get("symbols") or {}),
        "baseline": dict(BASELINE, record_present=(RESULTS_DIR / BASELINE_RUN).is_dir()),
        "last_batch": batch,
        "counts": {
            "stored": len(records),
            "completed": sum(item.get("status") == "completed" for item in records),
            "failed": sum(item.get("status") == "failed" for item in records),
            "empty": sum(item.get("status") == "completed" and item["metrics"]["trade_count"] == 0 for item in records),
            "positive_enough": len(positive),
            "no_edge": len(no_edge),
        },
        "answers": {
            "best_return": (boards["avg_net_return"]["rows"] or [None])[0],
            "best_win_rate": (boards["win_rate"]["rows"] or [None])[0],
            "best_composite": (boards["composite"]["rows"] or [None])[0],
            "best_oos": oos_validation,
        },
        "boards": boards,
        "walk_forward": {"method": oos_validation.get("method"), "quarters": oos_validation.get("quarters") or []},
        "runs": [_public_row(item) for item in records],
        "message": _summary_message(boards) + ("" if oos_validation.get("status") == "OK" else " 按季度冻结后的后续交易还没有合格策略。"),
        "searched_at": datetime.now().isoformat(timespec="seconds"),
    }


def _summary_message(boards: Dict[str, Any]) -> str:
    missing = [name for name, board in (("胜率", boards["win_rate"]), ("综合优选", boards["composite"])) if board["status"] != "OK"]
    if len(missing) == 3:
        return "没有发现合格策略。样本不足、平均收益不为正或 Profit Factor 不大于 1 的规则不会被选成冠军。"
    if missing:
        return "部分排行榜没有合格策略：" + "、".join(missing) + "。没有因此降低门槛。"
    return "三个排行榜都有达到门槛的策略。它们来自有限样本的单票满仓交易，不是全市场最优，也不是组合账户收益。"


def summary_payload() -> Dict[str, Any]:
    data = _read_json(SUMMARY_FILE) or {"present": False, "message": "还没有单票买卖组合搜索。", "labels": list(LABELS), "baseline": BASELINE}
    data["running"] = _lock_alive()
    data["baseline"] = dict(BASELINE, record_present=(RESULTS_DIR / BASELINE_RUN).is_dir())
    return data


def coverage() -> Dict[str, Any]:
    summary = _read_json(RESULTS_DIR / "universe_summary.json") or {}
    return {
        "present": bool(summary.get("present")),
        "labels": list(LABELS),
        "symbols": summary.get("symbols"),
        "start": summary.get("start"),
        "built_through": summary.get("built_through"),
        "data_version": summary.get("data_version"),
        "benchmark": summary.get("benchmark"),
        "config_version": summary.get("config_version"),
        "min_count": summary.get("min_count"),
        "max_count": summary.get("max_count"),
        "baseline": dict(BASELINE, record_present=(RESULTS_DIR / BASELINE_RUN).is_dir()),
        "lite": {"stored": len(_load_records()), "summary": SUMMARY_FILE.is_file()},
        "message": "股票池按每个历史交易日重算。单票研究里的每笔交易独立使用 10 万元，不是组合账户。",
    }


def leaderboard(metric: str) -> Dict[str, Any]:
    key = {"win_rate": "win_rate", "avg_net_return": "avg_net_return", "expectancy": "composite", "composite": "composite"}.get(metric)
    if key is None:
        return {"status": "blocked", "reason": "metric 只接受 win_rate、avg_net_return、expectancy"}
    data = summary_payload()
    if not data.get("present"):
        return {"status": "missing", "reason": data.get("message"), "rows": []}
    board = (data.get("boards") or {}).get(key) or {"status": "NO_QUALIFIED_STRATEGY", "rows": [], "message": "没有发现合格策略"}
    return {"metric": metric, "labels": list(LABELS), **board}


def show(strategy: str) -> Dict[str, Any]:
    try:
        path = _strategy_path(strategy)
    except ValueError as exc:
        return {"present": False, "reason": str(exc)}
    data = _read_json(path)
    if not data:
        return {"present": False, "reason": "没有这个策略记录"}
    trades = data.get("trades") or []
    recomputed = summarize(trades)
    later = summarize(trades_signaled_between(trades, "2025-01-01", str(data.get("end") or "2099-12-31")))
    recomputed["oos_trade_count"] = later["trade_count"]
    recomputed["oos_avg_net_return"] = later["avg_net_return"]
    recomputed["oos_win_rate"] = later["win_rate"]
    recomputed["validation_status"] = validation_status(recomputed)
    data["present"] = True
    data["recomputed"] = recomputed
    stored = data.get("metrics") or {}
    data["recomputed_matches"] = all(_same(recomputed.get(key), stored.get(key)) for key in ("trade_count", "win_rate", "avg_net_return", "profit_factor", "expectancy"))
    return data


def validate(strategy: str) -> Dict[str, Any]:
    data = show(strategy)
    if data.get("present") is False:
        return data
    trades = data.get("trades") or []
    quarters = []
    for window in quarter_slices([data.get("start") or "2024-01-02", data.get("end") or "2026-11-03"]):
        train = summarize(trades_known_before(trades, window["start"]))
        test = summarize(trades_signaled_between(trades, window["start"], window["end"]))
        quarters.append({
            "quarter": window["quarter"],
            "train_trade_count": train["trade_count"],
            "train_win_rate": train["win_rate"],
            "train_avg_net_return": train["avg_net_return"],
            "train_qualified": not rejection_reasons(train, "win"),
            "test_trade_count": test["trade_count"],
            "test_win_rate": test["win_rate"],
            "test_avg_net_return": test["avg_net_return"],
            "test_conclusion": conclusion(test) if test["trade_count"] else "样本不足",
        })
    return {
        "strategy_id": strategy,
        "rules": data.get("rules"),
        "full": data.get("recomputed"),
        "recomputed_matches": data.get("recomputed_matches"),
        "quarters": quarters,
        "labels": list(LABELS),
        "message": "训练只用卖出日早于该季度的交易。测试只用信号日落在该季度的交易。参数没有按测试结果修改。",
    }


def start_search(budget: int = 100, grade: str = "A") -> Dict[str, Any]:
    if _lock_alive():
        return {"started": False, "running": True, "message": "已有一轮搜索在运行"}
    thread = threading.Thread(target=search, kwargs={"budget": budget, "grade": GRADE_ALIASES.get(grade, grade)}, daemon=True)
    thread.start()
    return {"started": True, "running": True, "budget": budget, "grade": grade}


def synthetic_book(code: str, rows: Sequence[Dict[str, Any]], entries: Dict[str, Sequence[bool]], grades: Optional[Sequence[Optional[str]]] = None) -> Dict[str, Any]:
    """测试用的单票行情。生产搜索不走这里。"""
    dates = [str(item["trade_date"]) for item in rows]
    def col(name: str):
        return [_num(item.get(name)) for item in rows]
    grade = list(grades or ["A"] * len(rows))
    return {
        "code": code,
        "dates": dates,
        "board": _board(code),
        "open": col("open"),
        "high": col("high"),
        "low": col("low"),
        "close": col("close"),
        "volume": col("volume"),
        "prev_close": col("prev_close"),
        "ma20": col("ma20"),
        "ma60": col("ma60"),
        "atr": col("atr"),
        "vol_ratio": col("vol_ratio"),
        "days_listed": [int(item.get("days_listed") or 1000) for item in rows],
        "grade": grade,
        "entries": entries,
    }
