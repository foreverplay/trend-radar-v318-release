"""把已经核对过成交额的不复权行情写入研究库。写不进生产库。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from .paths import DATA_DIR, RESULTS_DIR
from ..data.providers.local_provider import bfq_dir, longtou_db

STORE_PATH = DATA_DIR / "raw_store.sqlite"
SCREEN_FILE = RESULTS_DIR / "screen_latest.json"
PROVIDER_FILE = RESULTS_DIR / "provider_status.json"
ETF_CODES = ("510300", "510880", "515180")
DIVIDEND_ETFS = ("510880", "515180")
# 2026-11-08 从 AKShare fund_etf_spot_em 读到的简称。只用于显示，不参与价格。
ETF_NAMES = {
    "510300": "沪深300ETF华泰柏瑞",
    "510880": "红利ETF华泰柏瑞",
    "515180": "红利ETF易方达",
}
BACKTEST_START = "2024-01-02"
BACKTEST_END = "2024-12-31"
AMOUNT_MIN = 100_000_000.0


def sync_market(fetch_etf: bool = True) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    accepted: List[dict] = []
    rejected: List[dict] = []
    frames: List[pd.DataFrame] = []
    for path in sorted(bfq_dir().glob("*.parquet")):
        code = path.stem
        if not code.isdigit():
            continue
        try:
            frame = _read_price_file(path, code, "akshare.stock_zh_a_daily", "")
        except Exception as exc:
            rejected.append({"symbol": code, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if frame is None:
            rejected.append({"symbol": code, "reason": "成交额对不上收盘价，不能标成 RAW"})
            continue
        frames.append(frame)
        accepted.append({
            "symbol": code,
            "rows": int(len(frame)),
            "min": str(frame["trade_date"].min()),
            "max": str(frame["trade_date"].max()),
            "security_type": "STOCK",
            "volume_note": _volume_note(frame),
        })
    etf_errors = []
    if fetch_etf:
        for code in ETF_CODES:
            try:
                fetched = _fetch_etf(code)
            except Exception as exc:
                etf_errors.append({"symbol": code, "reason": f"{type(exc).__name__}: {exc}"})
                continue
            if fetched is None:
                etf_errors.append({"symbol": code, "reason": "成交额对不上价格，或接口没有返回成交额"})
                continue
            frames.append(fetched)
            accepted.append({
                "symbol": code,
                "rows": int(len(fetched)),
                "min": str(fetched["trade_date"].min()),
                "max": str(fetched["trade_date"].max()),
                "security_type": "ETF",
                "volume_note": _volume_note(fetched),
            })
    index = _load_index()
    names = _load_names([item["symbol"] for item in accepted])
    _write_store(frames, index, names, accepted)
    payload = {
        "price_basis": "RAW",
        "accepted": accepted,
        "rejected": rejected,
        "etf_errors": etf_errors,
        "index_rows": 0 if index is None else int(len(index)),
        "index_symbol": None if index is None else "sh000001",
        "universe": "verified_bfq_sample_not_full_market",
        "survivorship": "SURVIVORSHIP_BIASED",
        "formal_allowed": False,
        "note": "只收成交额能对上不复权收盘价的行情。本地 daily_bars 口径未证明，没有写进这个库。",
    }
    (RESULTS_DIR / "raw_sync.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _read_price_file(path: Path, symbol: str, source: str, adjust: str) -> Optional[pd.DataFrame]:
    frame = pd.read_parquet(path)
    return _normalize_prices(frame, symbol, source, adjust, "STOCK")


def _normalize_prices(frame: pd.DataFrame, symbol: str, source: str, adjust: str, security_type: str) -> Optional[pd.DataFrame]:
    renamed = frame.rename(columns={
        "日期": "date", "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
        "成交量": "volume", "成交额": "amount",
    })
    if "date" not in renamed.columns or "close" not in renamed.columns:
        return None
    out = pd.DataFrame({
        "symbol": symbol,
        "trade_date": pd.to_datetime(renamed["date"]).dt.strftime("%Y-%m-%d"),
        "open": pd.to_numeric(renamed["open"], errors="coerce"),
        "high": pd.to_numeric(renamed["high"], errors="coerce"),
        "low": pd.to_numeric(renamed["low"], errors="coerce"),
        "close": pd.to_numeric(renamed["close"], errors="coerce"),
        "volume": pd.to_numeric(renamed["volume"], errors="coerce") if "volume" in renamed.columns else pd.NA,
        "amount": pd.to_numeric(renamed["amount"], errors="coerce") if "amount" in renamed.columns else pd.NA,
    })
    out = out.dropna(subset=["open", "high", "low", "close", "volume"])
    out = out.drop_duplicates("trade_date").sort_values("trade_date")
    if out["trade_date"].duplicated().any() or out.empty:
        return None
    checked = _prove_raw(out)
    if checked is None:
        return None
    checked["price_basis"] = "RAW"
    checked["source"] = source
    checked["adjust"] = adjust
    checked["security_type"] = security_type
    return checked.reset_index(drop=True)


def _volume_note(frame: pd.DataFrame) -> Optional[str]:
    if "volume_note" not in frame.columns or not frame["volume_note"].notna().any():
        return None
    return str(frame["volume_note"].dropna().iloc[0])


def _prove_raw(frame: pd.DataFrame) -> Optional[pd.DataFrame]:
    part = frame.tail(20).copy()
    if len(part) < 10 or part["amount"].isna().all():
        return None
    ratio = (part["amount"] / part["volume"]) / part["close"]
    ratio = ratio.replace([float("inf"), float("-inf")], pd.NA).dropna()
    if len(ratio) < 10:
        return None
    median = float(ratio.median())
    if 0.5 <= median <= 1.5:
        return frame
    if 50 <= median <= 150:
        scaled = frame.copy()
        scaled["volume"] = scaled["volume"] * 100.0
        scaled["volume_note"] = "amount_implied_hands_times_100"
        return scaled
    return None


def _fetch_etf(code: str) -> Optional[pd.DataFrame]:
    import akshare as ak

    raw = ak.fund_etf_hist_em(symbol=code, period="daily", start_date="20100101", end_date="20261108", adjust="")
    if raw is None or len(raw) == 0:
        return None
    return _normalize_prices(raw, code, "akshare.fund_etf_hist_em", "", "ETF")


def _load_index() -> Optional[pd.DataFrame]:
    path = longtou_db()
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "index_bars" not in tables:
            return None
        frame = pd.read_sql_query(
            "SELECT trade_date, open, high, low, close, volume, amount FROM index_bars WHERE symbol = 'sh000001' ORDER BY trade_date",
            conn,
        )
    finally:
        conn.close()
    if frame.empty:
        return None
    frame.insert(0, "symbol", "sh000001")
    return frame


def _load_names(symbols: List[str]) -> pd.DataFrame:
    path = longtou_db()
    empty = pd.DataFrame(columns=["symbol", "name", "industry_name", "quote_date"])
    if not symbols or not path.is_file():
        frame = empty
    else:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            frame = empty
            if "stock_quotes" in tables:
                marks = ",".join("?" for _ in symbols)
                frame = pd.read_sql_query(
                    f"SELECT symbol, name, industry_name, trade_date AS quote_date FROM stock_quotes WHERE symbol IN ({marks})",
                    conn,
                    params=symbols,
                )
            if "industry_members" in tables and symbols:
                marks = ",".join("?" for _ in symbols)
                members = pd.read_sql_query(
                    f"SELECT symbol, industry_name FROM industry_members WHERE symbol IN ({marks})",
                    conn,
                    params=symbols,
                )
                frame = _prefer_narrow_industry(frame, members, conn)
        finally:
            conn.close()
    if frame.empty:
        frame = empty
    for symbol, name in ETF_NAMES.items():
        if symbol not in set(frame["symbol"].astype(str)):
            frame = pd.concat([frame, pd.DataFrame([{"symbol": symbol, "name": name, "industry_name": None, "quote_date": None}])], ignore_index=True)
        else:
            missing = frame["symbol"].astype(str).eq(symbol) & frame["name"].isna()
            frame.loc[missing, "name"] = name
    return frame


def _prefer_narrow_industry(frame: pd.DataFrame, members: pd.DataFrame, conn: sqlite3.Connection) -> pd.DataFrame:
    if members.empty:
        return frame
    names = sorted(set(members["industry_name"].dropna().astype(str)))
    if not names:
        return frame
    marks = ",".join("?" for _ in names)
    counts = pd.read_sql_query(
        f"SELECT industry_name, COUNT(*) AS members FROM industry_members WHERE industry_name IN ({marks}) GROUP BY industry_name",
        conn,
        params=names,
    )
    size = dict(zip(counts["industry_name"], counts["members"]))
    chosen = {}
    for symbol, part in members.groupby("symbol"):
        options = [str(item) for item in part["industry_name"].dropna().tolist()]
        if not options:
            continue
        chosen[str(symbol)] = sorted(options, key=lambda item: (size.get(item, 10**9), item))[0]
    if frame.empty:
        frame = pd.DataFrame({"symbol": list(chosen), "name": None, "industry_name": list(chosen.values()), "quote_date": None})
        return frame
    frame = frame.copy()
    frame["symbol"] = frame["symbol"].astype(str)
    for symbol, industry in chosen.items():
        if symbol not in set(frame["symbol"]):
            frame = pd.concat([frame, pd.DataFrame([{"symbol": symbol, "name": None, "industry_name": industry, "quote_date": None}])], ignore_index=True)
            continue
        current = frame.loc[frame["symbol"] == symbol, "industry_name"]
        if current.isna().all() or (current.astype(str).str.strip() == "").all():
            frame.loc[frame["symbol"] == symbol, "industry_name"] = industry
    return frame


def _write_store(frames: List[pd.DataFrame], index: Optional[pd.DataFrame], names: pd.DataFrame, accepted: List[dict]) -> None:
    if STORE_PATH.exists():
        STORE_PATH.unlink()
    conn = sqlite3.connect(STORE_PATH)
    try:
        columns = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "price_basis", "source", "adjust", "security_type"]
        if frames:
            bars = pd.concat(frames, ignore_index=True)
            for column in columns:
                if column not in bars.columns:
                    bars[column] = None
            bars[columns].to_sql("daily_bars_raw", conn, index=False)
        else:
            conn.execute(
                "CREATE TABLE daily_bars_raw (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL, price_basis TEXT, source TEXT, adjust TEXT, security_type TEXT)"
            )
        if index is None:
            conn.execute("CREATE TABLE index_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
        else:
            index.to_sql("index_bars", conn, index=False)
        meta = pd.DataFrame(accepted)
        if names is not None and not names.empty:
            meta = meta.merge(names, on="symbol", how="left")
        meta.to_sql("symbol_meta", conn, index=False)
        conn.commit()
    finally:
        conn.close()


ETF_CACHE_FILE = RESULTS_DIR / "etf_cache_progress.json"
STOCK_CACHE_FILE = RESULTS_DIR / "stock_cache_progress.json"


def _etf_code(value: object) -> Optional[str]:
    text = str(value or "").strip()
    if text.upper().startswith(("SH", "SZ")):
        text = text[2:]
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) != 6 or not digits.startswith(("15", "16", "51", "56", "58")):
        return None
    return digits


def cache_missing_etfs() -> Dict[str, Any]:
    """把现货清单里本地还没有的 ETF 不复权日K补进研究库。不删除已有行情。"""
    import akshare as ak
    from datetime import datetime

    if not STORE_PATH.is_file():
        return {"present": False, "reason": "本地研究库不存在，没有写入。"}
    spot = ak.fund_etf_spot_em()
    columns = {str(column): column for column in spot.columns}
    code_column = next((columns[name] for name in ("代码", "基金代码", "symbol") if name in columns), None)
    name_column = next((columns[name] for name in ("名称", "基金简称", "name") if name in columns), None)
    if code_column is None:
        return {"present": False, "reason": "ETF 清单没有代码列，没有写入。"}
    wanted = []
    seen = set()
    code_index = list(spot.columns).index(code_column)
    name_index = None if name_column is None else list(spot.columns).index(name_column)
    for row in spot.itertuples(index=False):
        code = _etf_code(row[code_index])
        if code is None or code in seen:
            continue
        seen.add(code)
        name = "" if name_index is None else str(row[name_index] or "")
        wanted.append((code, name))
    conn = sqlite3.connect(STORE_PATH)
    try:
        present = {str(row[0]) for row in conn.execute("SELECT DISTINCT symbol FROM daily_bars_raw")}
    finally:
        conn.close()
    missing = [(code, name) for code, name in wanted if code not in present]
    end_date = datetime.now().strftime("%Y%m%d")
    added = 0
    failed: List[dict] = []
    for index, (code, name) in enumerate(missing, start=1):
        _write_cache_progress(len(wanted), len(present), len(missing), added, index, code, failed, True)
        try:
            frame = _fetch_etf_until(code, end_date)
        except Exception as exc:
            failed.append({"symbol": code, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if frame is None:
            failed.append({"symbol": code, "reason": "成交额对不上价格，或接口没有返回不复权行情"})
            continue
        _append_etf(frame, name)
        added += 1
        print(f"etf cache {index}/{len(missing)} {code} rows={len(frame)}", flush=True)
    payload = _write_cache_progress(len(wanted), len(present), len(missing), added, len(missing), None, failed, False)
    payload["note"] = "只补了当前现货清单里本地没有的 ETF，使用不复权日K。退市基金不在这个清单里。今天的成交额没有用来决定历史能不能回测。"
    ETF_CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _fetch_etf_until(code: str, end_date: str) -> Optional[pd.DataFrame]:
    import akshare as ak

    raw = ak.fund_etf_hist_em(symbol=code, period="daily", start_date="20100101", end_date=end_date, adjust="")
    if raw is None or len(raw) == 0:
        return None
    return _normalize_prices(raw, code, "akshare.fund_etf_hist_em", "", "ETF")


def _append_bars(frame: pd.DataFrame, name: str, industry: Optional[str] = None) -> None:
    symbol = str(frame["symbol"].iloc[0])
    security_type = str(frame["security_type"].iloc[0])
    columns = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "price_basis", "source", "adjust", "security_type"]
    subset = frame.reindex(columns=columns)
    rows = []
    for row in subset.itertuples(index=False, name=None):
        rows.append(tuple(None if value is None or (not isinstance(value, str) and pd.isna(value)) else value for value in row))
    note = None
    if "volume_note" in frame.columns and frame["volume_note"].notna().any():
        note = str(frame["volume_note"].dropna().iloc[0])
    conn = sqlite3.connect(STORE_PATH)
    try:
        conn.execute("BEGIN")
        conn.execute("DELETE FROM daily_bars_raw WHERE symbol = ?", (symbol,))
        conn.executemany(
            "INSERT INTO daily_bars_raw (symbol, trade_date, open, high, low, close, volume, amount, price_basis, source, adjust, security_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.execute("DELETE FROM symbol_meta WHERE symbol = ?", (symbol,))
        conn.execute(
            "INSERT INTO symbol_meta (symbol, rows, min, max, security_type, volume_note, name, industry_name, quote_date) VALUES (?,?,?,?,?,?,?,?,?)",
            (symbol, int(len(frame)), str(frame["trade_date"].min()), str(frame["trade_date"].max()), security_type, note, name or None, industry, None),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _append_etf(frame: pd.DataFrame, name: str) -> None:
    _append_bars(frame, name, None)


def _write_cache_progress(listed: int, already: int, missing: int, added: int, done: int, symbol: Optional[str], failed: List[dict], running: bool) -> Dict[str, Any]:
    payload = {
        "running": running,
        "listed": listed,
        "already_cached": already,
        "missing": missing,
        "added": added,
        "done": done,
        "current": symbol,
        "failed": len(failed),
        "failures": failed[-20:],
        "note": "正在把没有本地行情的 ETF 不复权日K写入研究库。已有行情不会删除。",
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    ETF_CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _write_factors(symbol: str, rows: List[tuple]) -> None:
    conn = sqlite3.connect(STORE_PATH)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS adj_factor (symbol TEXT, trade_date TEXT, adj_factor REAL, source TEXT, method TEXT, PRIMARY KEY(symbol, trade_date))")
        conn.execute("DELETE FROM adj_factor WHERE symbol = ?", (symbol,))
        conn.executemany(
            "INSERT INTO adj_factor (symbol, trade_date, adj_factor, source, method) VALUES (?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _factor_rows(raw: pd.DataFrame, adjusted: pd.DataFrame) -> List[tuple]:
    renamed = adjusted.rename(columns={"日期": "date", "收盘": "hfq_close"})
    if "date" not in renamed.columns or "hfq_close" not in renamed.columns:
        return []
    right = pd.DataFrame({
        "trade_date": pd.to_datetime(renamed["date"]).dt.strftime("%Y-%m-%d"),
        "hfq_close": pd.to_numeric(renamed["hfq_close"], errors="coerce"),
    }).dropna()
    merged = raw.merge(right, on="trade_date", how="inner")
    output = []
    symbol = str(raw["symbol"].iloc[0])
    for day, close, hfq_close in zip(merged["trade_date"], merged["close"], merged["hfq_close"]):
        if close is None or hfq_close is None or pd.isna(close) or pd.isna(hfq_close) or float(close) <= 0 or float(hfq_close) <= 0:
            continue
        output.append((symbol, str(day), float(hfq_close) / float(close), "akshare.stock_zh_a_hist", "hfq_close_over_raw_close"))
    return output


def cache_missing_stocks(limit: Optional[int] = None, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
    """补清单里还没有的不复权日K，并单独保存后复权/不复权比值。不删除已有行情，不用这个比值做成交价。"""
    import akshare as ak
    from datetime import datetime
    from research_lab.config import DELIST_FILE
    from .factory_universe import eligible_stock

    if not STORE_PATH.is_file():
        return {"present": False, "reason": "本地研究库不存在，没有写入。"}
    if not DELIST_FILE.is_file():
        return {"present": False, "reason": "还没有上市和退市清单。"}
    master = pd.read_csv(DELIST_FILE, dtype=str).fillna("")
    wanted = []
    seen = set()
    for _, row in master.iterrows():
        code = str(row.get("code") or "")
        if not code.isdigit() or len(code) != 6 or code in seen or code.startswith(("200", "900")):
            continue
        if not eligible_stock(code, row.get("name"), row.get("exchange")):
            continue
        seen.add(code)
        wanted.append((code, str(row.get("name") or ""), str(row.get("industry") or "")))
    if symbols is not None:
        chosen = {str(item) for item in symbols}
        wanted = [item for item in wanted if item[0] in chosen]
    conn = sqlite3.connect(STORE_PATH)
    try:
        present = {str(row[0]) for row in conn.execute("SELECT DISTINCT symbol FROM daily_bars_raw WHERE security_type = 'STOCK'")}
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        factored = set()
        if "adj_factor" in tables:
            factored = {str(row[0]) for row in conn.execute("SELECT DISTINCT symbol FROM adj_factor")}
    finally:
        conn.close()
    end_date = datetime.now().strftime("%Y%m%d")
    added = 0
    factors = 0
    failed: List[dict] = []
    missing = [item for item in wanted if item[0] not in present or item[0] not in factored]
    if limit is not None:
        missing = missing[:limit]
    for index, (code, name, industry) in enumerate(missing, start=1):
        _write_stock_progress(len(wanted), len(present), len(missing), added, factors, index, code, failed, True)
        try:
            frame = None
            if code not in present:
                raw = ak.stock_zh_a_hist(symbol=code, period="daily", start_date="19900101", end_date=end_date, adjust="")
                frame = None if raw is None or len(raw) == 0 else _normalize_prices(raw, code, "akshare.stock_zh_a_hist", "", "STOCK")
                if frame is None:
                    failed.append({"symbol": code, "reason": "成交额对不上价格，或接口没有返回不复权行情"})
                    continue
                _append_bars(frame, name, industry or None)
                added += 1
                present.add(code)
            if code not in factored:
                adjusted = ak.stock_zh_a_hist(symbol=code, period="daily", start_date="19900101", end_date=end_date, adjust="hfq")
                base = frame
                if base is None:
                    conn = sqlite3.connect(f"file:{STORE_PATH}?mode=ro", uri=True)
                    try:
                        base = pd.read_sql_query("SELECT symbol, trade_date, close FROM daily_bars_raw WHERE symbol = ?", conn, params=(code,))
                    finally:
                        conn.close()
                factor_rows = [] if adjusted is None or base is None or base.empty else _factor_rows(base, adjusted)
                if factor_rows:
                    _write_factors(code, factor_rows)
                    factors += 1
                    factored.add(code)
        except Exception as exc:
            failed.append({"symbol": code, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if index % 20 == 0 or index == len(missing):
            print(f"stock cache {index}/{len(missing)} {code} added={added} factors={factors}", flush=True)
    payload = _write_stock_progress(len(wanted), len(present), len(missing), added, factors, len(missing), None, failed, False)
    payload["note"] = "补的是上市和终止上市清单中的不复权日K。复权因子是后复权收盘价除以不复权收盘价，只供研究，不作为成交价。今天的成交额没有用来筛选历史样本。"
    STOCK_CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _write_stock_progress(listed: int, already: int, missing: int, added: int, factors: int, done: int, symbol: Optional[str], failed: List[dict], running: bool) -> Dict[str, Any]:
    payload = {
        "running": running,
        "listed": listed,
        "already_cached": already,
        "missing": missing,
        "added": added,
        "factors": factors,
        "done": done,
        "current": symbol,
        "failed": len(failed),
        "failures": failed[-20:],
        "note": "正在补股票不复权日K。已有行情不会删除。",
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    STOCK_CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
