"""盘中轮询实时价，用临时最新价充当当日收盘，只生成预警，不确认买入。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests

from .factory_universe import eligible_stock
from .features import relative_strength
from .market_store import STORE_PATH
from .strategy_live import (
    BOARD_LABEL,
    V14_DIR,
    _board,
    _conn,
    _ensure_schema,
    _industry_map,
    _limit_prices,
    _pid_alive,
    _utc_now,
    strategy_meta,
)
from .v14_engine import ATOM_TEXT, show as v14_show

TZ = ZoneInfo("Asia/Shanghai")
STATUS_PATH = V14_DIR / "intraday_poll_status.json"
VOLUME_BASIS = "腾讯行情成交量单位是手，这里乘以 100 换成股，与日线成交量同口径。这是盘中累计成交量估算，不是收盘成交量。"
ALERT_TEXT = "盘中预警，收盘后重新确认。"
UA = {"User-Agent": "Mozilla/5.0 (compatible; trend-radar/3.1.8)"}


def shanghai_today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def in_poll_window(now: Optional[datetime] = None) -> bool:
    current = now or datetime.now(TZ)
    if current.weekday() >= 5:
        return False
    clock = current.time()
    return dtime(9, 15) <= clock <= dtime(15, 10)


def hands_to_shares(volume_hands: Optional[float]) -> Optional[float]:
    if volume_hands is None or volume_hands < 0:
        return None
    return float(volume_hands) * 100.0


def temporary_bar(closes: Sequence[float], volumes: Sequence[float], price: float, volume_shares: float) -> Optional[Dict[str, float]]:
    if price <= 0 or len(closes) < 20 or len(volumes) < 20:
        return None
    prev_close = float(closes[-1])
    prev_ma20 = sum(float(item) for item in closes[-20:]) / 20.0
    ma20 = (sum(float(item) for item in closes[-19:]) + float(price)) / 20.0
    prev_vol_ma20 = sum(float(item) for item in volumes[-20:]) / 20.0
    vol_ma20 = (sum(float(item) for item in volumes[-19:]) + float(volume_shares)) / 20.0
    if ma20 <= 0 or vol_ma20 <= 0:
        return None
    return {
        "prev_close": prev_close,
        "close": float(price),
        "prev_ma20": prev_ma20,
        "ma20": ma20,
        "volume": float(volume_shares),
        "vol_ma20": vol_ma20,
        "vol_ratio": float(volume_shares) / vol_ma20,
        "ma20_gap_pct": float(price) / ma20 - 1.0,
    }


def temporary_rs(closes: Sequence[float], price: float, bench_then: Optional[float], bench_now: Optional[float], window: int) -> Optional[float]:
    if len(closes) < window or bench_then is None or bench_now is None or bench_then <= 0 or bench_now <= 0:
        return None
    stock_return = float(price) / float(closes[-window]) - 1.0
    bench_return = float(bench_now) / float(bench_then) - 1.0
    return relative_strength(stock_return, bench_return)


def parse_tencent_body(text: str) -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for segment in text.split(";"):
        if "~" not in segment or "=" not in segment:
            continue
        body = segment.split("=", 1)[1].strip().strip('"')
        parts = body.split("~")
        if len(parts) < 7:
            continue
        code = str(parts[2]).zfill(6)
        if not code.isdigit():
            continue
        try:
            price = float(parts[3]) if parts[3] else None
        except ValueError:
            continue
        if not price or price <= 0:
            continue

        def num(index: int) -> Optional[float]:
            if len(parts) <= index or parts[index] in ("", "-"):
                return None
            try:
                return float(parts[index])
            except ValueError:
                return None

        amount = num(37)
        found[code] = {
            "symbol": code,
            "name": parts[1],
            "price": price,
            "preclose": num(4),
            "open": num(5),
            "volume_shares": hands_to_shares(num(6)),
            "high": num(33),
            "low": num(34),
            "amount": None if amount is None else amount * 10000.0,
            "quote_time": parts[30] if len(parts) > 30 else "",
            "source": "tencent_qt",
        }
    return found


def _tencent_symbol(code: str) -> Optional[str]:
    if code.startswith(("43", "83", "87", "92", "4", "8")):
        return None
    if code.startswith(("6", "9")):
        return "sh" + code
    return "sz" + code


def fetch_tencent(codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    symbols = [item for item in (_tencent_symbol(code) for code in codes) if item]
    if not symbols:
        return {}
    response = requests.get("http://qt.gtimg.cn/q=" + ",".join(symbols), headers=UA, timeout=12)
    response.raise_for_status()
    response.encoding = "gbk"
    return parse_tencent_body(response.text or "")


def _write_status(payload: Dict[str, Any]) -> None:
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATUS_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(STATUS_PATH)


def poll_status() -> Dict[str, Any]:
    if not STATUS_PATH.is_file():
        return {"running": False}
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"running": False}
    if data.get("running") and not _pid_alive(data.get("pid")):
        data["running"] = False
    return data


def start_intraday_poll() -> Dict[str, Any]:
    current = poll_status()
    if current.get("running"):
        return current
    backend = Path(__file__).resolve().parents[3]
    research = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        item for item in (str(backend / "api"), str(backend / "trend_breakout"), str(research), env.get("PYTHONPATH", "")) if item
    )
    V14_DIR.mkdir(parents=True, exist_ok=True)
    log = open(V14_DIR / "intraday_poll.log", "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "research_lab.lab.strategy_live", "poll"],
        cwd=str(backend / "trend_breakout"),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    payload = {"running": True, "pid": int(proc.pid), "started_at": _utc_now(), "done": 0, "total": 0, "note": ALERT_TEXT}
    _write_status(payload)
    return payload


def _eligible_codes() -> List[str]:
    if not STORE_PATH.is_file():
        return []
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
    return sorted(str(code) for code, name in rows if eligible_stock(str(code), str(name)))


def _load_baseline(today: str) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, float]]:
    start = f"{int(today[:4]) - 1}-01-01"
    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT symbol, trade_date, close, volume
            FROM daily_bars_raw
            WHERE security_type = 'STOCK' AND trade_date >= ? AND trade_date < ?
            ORDER BY symbol, trade_date
            """,
            (start, today),
        )
        books: Dict[str, Dict[str, Any]] = {}
        current = None
        closes: List[float] = []
        volumes: List[float] = []
        dates: List[str] = []
        for symbol, trade_date, close, volume in rows:
            code = str(symbol)
            if code != current:
                if current and len(closes) >= 20:
                    books[current] = {"dates": dates[-60:], "closes": closes[-60:], "volumes": volumes[-20:]}
                current = code
                closes, volumes, dates = [], [], []
            if close is None or volume is None:
                continue
            dates.append(str(trade_date)[:10])
            closes.append(float(close))
            volumes.append(float(volume))
        if current and len(closes) >= 20:
            books[current] = {"dates": dates[-60:], "closes": closes[-60:], "volumes": volumes[-20:]}
    finally:
        conn.close()
    return books, _benchmark_closes(today)


def _benchmark_closes(today: str) -> Dict[str, float]:
    from .daily_universe import _load_benchmark

    frame, _name = _load_benchmark()
    if frame is None or getattr(frame, "empty", True):
        return {}
    found = {}
    for _, row in frame.iterrows():
        day = str(row.get("trade_date"))[:10]
        close = row.get("close")
        if day < today and close is not None:
            found[day] = float(close)
    return found


def _condition_view(metrics: Dict[str, float], rs60: Optional[float], rs20: Optional[float], conditions: Sequence[str]) -> List[Dict[str, Any]]:
    rows = []
    for name in conditions:
        label = ATOM_TEXT.get(name, name)
        if name == "B01":
            met = metrics["prev_close"] <= metrics["prev_ma20"] and metrics["close"] > metrics["ma20"]
            detail = f"临时收盘 {metrics['close']:.3f}，MA20 {metrics['ma20']:.3f}；昨收 {metrics['prev_close']:.3f}，昨MA20 {metrics['prev_ma20']:.3f}"
        elif name == "vol_1_5":
            met = metrics["vol_ratio"] >= 1.5
            detail = f"估算量比 {metrics['vol_ratio']:.2f}（需≥1.5）。{VOLUME_BASIS}"
        elif name == "vol_1_2":
            met = metrics["vol_ratio"] >= 1.2
            detail = f"估算量比 {metrics['vol_ratio']:.2f}（需≥1.2）。{VOLUME_BASIS}"
        elif name == "rs60_positive":
            met = rs60 is not None and rs60 > 0
            detail = "RS60 缺少基准或 60 日价格" if rs60 is None else f"临时 RS60={rs60:.4f}（最新价替代当日收盘）"
        elif name == "rs20_positive":
            met = rs20 is not None and rs20 > 0
            detail = "RS20 缺少基准或 20 日价格" if rs20 is None else f"临时 RS20={rs20:.4f}"
        else:
            met = False
            detail = "盘中临时口径暂不计算该条件，收盘后用完整日线确认"
        rows.append({"id": name, "label": label, "met": met, "detail": detail})
    return rows


def _strategy_ids() -> List[str]:
    conn = _conn()
    try:
        _ensure_schema(conn)
        stored = [str(row[0]) for row in conn.execute("SELECT strategy_id FROM strategy_scan_meta")]
    finally:
        conn.close()
    status_path = V14_DIR / "prescan_status.json"
    extra: List[str] = []
    if status_path.is_file():
        try:
            extra = [str(item) for item in json.loads(status_path.read_text(encoding="utf-8")).get("strategy_ids") or []]
        except json.JSONDecodeError:
            extra = []
    found = []
    for item in stored + extra:
        if item.startswith("V") and item not in found:
            found.append(item)
    return found


def _save_quotes(quotes: Dict[str, Dict[str, Any]], fetched_at: str) -> None:
    conn = _conn()
    try:
        _ensure_schema(conn)
        for quote in quotes.values():
            conn.execute(
                """
                INSERT INTO live_quotes(symbol, name, price, open, high, low, preclose, volume_shares, amount, quote_time, source, fetched_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(symbol) DO UPDATE SET
                    name=excluded.name, price=excluded.price, open=excluded.open, high=excluded.high, low=excluded.low,
                    preclose=excluded.preclose, volume_shares=excluded.volume_shares, amount=excluded.amount,
                    quote_time=excluded.quote_time, source=excluded.source, fetched_at=excluded.fetched_at
                """,
                (
                    quote["symbol"], quote.get("name"), quote.get("price"), quote.get("open"), quote.get("high"), quote.get("low"),
                    quote.get("preclose"), quote.get("volume_shares"), quote.get("amount"), quote.get("quote_time"), quote.get("source"), fetched_at,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def refresh_pre_alerts(quotes: Dict[str, Dict[str, Any]], books: Dict[str, Dict[str, Any]], benchmark: Dict[str, float], bench_now: Optional[float], today: str) -> int:
    written = 0
    conn = _conn()
    try:
        _ensure_schema(conn)
        industries = _industry_map(list(quotes.keys()))
        for strategy_id in _strategy_ids():
            record = v14_show(strategy_id)
            if not record.get("present"):
                continue
            meta = strategy_meta(record)
            conditions = meta["conditions"]
            rows = []
            for code, book in books.items():
                quote = quotes.get(code)
                if not quote or quote.get("volume_shares") is None:
                    continue
                metrics = temporary_bar(book["closes"], book["volumes"], float(quote["price"]), float(quote["volume_shares"]))
                if metrics is None or len(book["closes"]) < 60 or len(book["dates"]) < 60:
                    continue
                bench_then = benchmark.get(book["dates"][-60])
                rs60 = temporary_rs(book["closes"], float(quote["price"]), bench_then, bench_now, 60)
                rs20 = temporary_rs(book["closes"], float(quote["price"]), benchmark.get(book["dates"][-20]) if len(book["dates"]) >= 20 else None, bench_now, 20)
                view = _condition_view(metrics, rs60, rs20, conditions)
                met = sum(1 for item in view if item["met"])
                if met <= 0:
                    continue
                preclose = quote.get("preclose")
                limit_up, limit_down, limit_pct = _limit_prices(code, preclose)
                change_pct = None
                if preclose and float(preclose) > 0:
                    change_pct = float(metrics["close"]) / float(preclose) - 1.0
                rows.append((met, abs(metrics["ma20_gap_pct"]), code, quote.get("name") or code, {
                    "trade_date": today,
                    "close": metrics["close"],
                    "ma20": metrics["ma20"],
                    "ma20_gap_pct": metrics["ma20_gap_pct"],
                    "volume_ratio": metrics["vol_ratio"],
                    "volume": metrics["volume"],
                    "vol_ma20": metrics["vol_ma20"],
                    "rs60": rs60,
                    "conditions": view,
                    "conditions_met": met,
                    "conditions_total": len(view),
                    "confirmed": False,
                    "price_basis": "临时最新价充当当日收盘价",
                    "volume_basis": VOLUME_BASIS,
                    "notice": ALERT_TEXT,
                    "industry": industries.get(code) or "—",
                    "board_label": BOARD_LABEL.get(_board(code), _board(code)),
                    "preclose": preclose,
                    "limit_up": limit_up,
                    "limit_down": limit_down,
                    "limit_pct": limit_pct,
                    "change_pct": change_pct,
                    "quote": {
                        "price": quote.get("price"),
                        "open": quote.get("open"),
                        "high": quote.get("high"),
                        "low": quote.get("low"),
                        "preclose": preclose,
                        "quote_time": quote.get("quote_time"),
                        "source": quote.get("source"),
                    },
                }))
            rows.sort(key=lambda item: (-item[0], item[1], item[2]))
            conn.execute("DELETE FROM strategy_pre_alert WHERE strategy_id=? AND strategy_hash=?", (strategy_id, meta["strategy_hash"]))
            for met, _gap, code, name, snapshot in rows[:200]:
                conn.execute(
                    """
                    INSERT INTO strategy_pre_alert(strategy_id, strategy_hash, symbol, name, trade_date, snapshot, updated_at)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    (strategy_id, meta["strategy_hash"], code, name, today, json.dumps(snapshot, ensure_ascii=False), _utc_now()),
                )
                written += 1
        conn.commit()
    finally:
        conn.close()
    return written


_BASELINE: Dict[str, Any] = {}


def run_poll_once(status: Dict[str, Any]) -> Dict[str, Any]:
    today = shanghai_today()
    codes = _eligible_codes()
    status.update({"total": len(codes), "done": 0, "trade_date": today, "scope": "沪深A股，已排除ST和北交所"})
    _write_status(status)
    quotes: Dict[str, Dict[str, Any]] = {}
    errors = 0
    for offset in range(0, len(codes), 60):
        chunk = codes[offset:offset + 60]
        try:
            quotes.update(fetch_tencent(chunk))
        except requests.RequestException:
            errors += 1
        status["done"] = min(offset + len(chunk), len(codes))
        status["quoted"] = len(quotes)
        _write_status(status)
        time.sleep(0.12)
    bench_quote = {}
    try:
        bench_quote = parse_tencent_body(requests.get("http://qt.gtimg.cn/q=sh000300", headers=UA, timeout=8).content.decode("gbk", errors="replace"))
    except requests.RequestException:
        errors += 1
    bench_now = None
    for item in bench_quote.values():
        bench_now = item.get("price")
    fetched_at = _utc_now()
    _save_quotes(quotes, fetched_at)
    if _BASELINE.get("today") != today:
        books, benchmark = _load_baseline(today)
        _BASELINE["today"] = today
        _BASELINE["books"] = books
        _BASELINE["benchmark"] = benchmark
    books = _BASELINE["books"]
    benchmark = _BASELINE["benchmark"]
    if bench_now is None and benchmark:
        bench_now = benchmark[max(benchmark)]
    alerts = refresh_pre_alerts(quotes, books, benchmark, bench_now, today)
    status.update({
        "done": len(codes),
        "quoted": len(quotes),
        "errors": errors,
        "alerts": alerts,
        "fetched_at": fetched_at,
        "finished_at": _utc_now(),
        "note": ALERT_TEXT + VOLUME_BASIS,
    })
    _write_status(status)
    return status


def run_poll_loop() -> None:
    status = {"running": True, "pid": os.getpid(), "started_at": _utc_now(), "done": 0, "total": 0, "note": ALERT_TEXT}
    _write_status(status)
    while True:
        if not in_poll_window():
            status["running"] = True
            status["paused"] = "非交易时段，暂停轮询实时价"
            _write_status(status)
            time.sleep(30)
            continue
        status["paused"] = None
        try:
            run_poll_once(status)
        except Exception as exc:
            status["error"] = str(exc)
            _write_status(status)
        time.sleep(45)
