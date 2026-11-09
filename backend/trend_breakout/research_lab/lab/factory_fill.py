"""补能核对来源的上市、退市、行业和除权记录。不把当前名单回填成历史。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

from research_lab.config import CORPORATE_ACTIONS_FILE, DELIST_FILE, INDUSTRY_HISTORY_FILE

from .factory_universe import eligible_stock


def _code(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    digits = "".join(char for char in text if char.isdigit())
    if len(digits) != 6:
        return None
    return digits


def _date(value: Any) -> str:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return ""
    return parsed.strftime("%Y-%m-%d")


def _listings() -> pd.DataFrame:
    import akshare as ak

    rows: List[dict] = []
    for symbol, exchange in (("主板A股", "SH"), ("科创板", "SH")):
        frame = ak.stock_info_sh_name_code(symbol)
        for _, item in frame.iterrows():
            code = _code(item.get("证券代码"))
            if code is None or code.startswith("900"):
                continue
            rows.append({"code": code, "name": item.get("证券简称"), "list_date": _date(item.get("上市日期")), "delist_date": "", "exchange": exchange, "status": "listed", "source": "sse.listed"})
    sh_delist = ak.stock_info_sh_delist("全部")
    for _, item in sh_delist.iterrows():
        code = _code(item.get("公司代码"))
        if code is None:
            continue
        rows.append({"code": code, "name": item.get("公司简称"), "list_date": _date(item.get("上市日期")), "delist_date": _date(item.get("暂停上市日期")), "exchange": "SH", "status": "delisted", "source": "sse.delist_date"})
    sz = ak.stock_info_sz_name_code("A股列表")
    for _, item in sz.iterrows():
        code = _code(item.get("A股代码"))
        if code is None or code.startswith("200"):
            continue
        rows.append({"code": code, "name": item.get("A股简称"), "list_date": _date(item.get("A股上市日期")), "delist_date": "", "exchange": "SZ", "status": "listed", "source": "szse.listed"})
    sz_delist = ak.stock_info_sz_delist("终止上市公司")
    for _, item in sz_delist.iterrows():
        code = _code(item.get("证券代码"))
        if code is None:
            continue
        rows.append({"code": code, "name": item.get("证券简称"), "list_date": _date(item.get("上市日期")), "delist_date": _date(item.get("终止上市日期")), "exchange": "SZ", "status": "delisted", "source": "szse.delist"})
    frame = pd.DataFrame(rows)
    frame["_rank"] = frame["status"].map({"delisted": 0, "listed": 1}).fillna(2)
    frame = frame.sort_values(["code", "_rank"]).drop_duplicates("code", keep="first").drop(columns="_rank")
    frame = frame[frame.apply(lambda row: eligible_stock(row.get("code"), row.get("name"), row.get("exchange")), axis=1)]
    return frame.sort_values(["status", "code"])


def _industry() -> pd.DataFrame:
    import akshare as ak

    frame = ak.stock_industry_clf_hist_sw()
    out = pd.DataFrame({
        "code": frame["symbol"].map(_code),
        "industry": frame["industry_code"].astype(str),
        "effective_date": frame["start_date"].map(_date),
        "source": "sw.industry_clf_hist",
    })
    return out.dropna(subset=["code"]).loc[lambda item: (item["code"] != "") & (item["effective_date"] != "")]


def _actions() -> pd.DataFrame:
    import akshare as ak

    rows: List[pd.DataFrame] = []
    for year in range(1991, 2026):
        try:
            frame = ak.stock_fhps_em(f"{year}1231")
        except Exception:
            continue
        if frame is None or frame.empty or "除权除息日" not in frame.columns:
            continue
        progress = frame.get("方案进度", pd.Series([""] * len(frame))).astype(str)
        kept = frame.loc[progress.str.contains("实施", na=False)].copy()
        if kept.empty:
            continue
        cash = pd.to_numeric(kept.get("现金分红-现金分红比例"), errors="coerce")
        bonus = pd.to_numeric(kept.get("送转股份-送转总比例"), errors="coerce")
        kind = []
        for cash_value, bonus_value in zip(cash.tolist(), bonus.tolist()):
            parts = []
            if cash_value is not None and cash_value == cash_value and float(cash_value) > 0:
                parts.append("现金分红")
            if bonus_value is not None and bonus_value == bonus_value and float(bonus_value) > 0:
                parts.append("送转")
            kind.append("+".join(parts) or "除权除息")
        rows.append(pd.DataFrame({
            "code": kept["代码"].map(_code),
            "ex_date": kept["除权除息日"].map(_date),
            "action_type": kind,
            "source": "eastmoney.fhps",
            "report_period": f"{year}-12-31",
        }))
    if not rows:
        return pd.DataFrame(columns=["code", "ex_date", "action_type", "source", "report_period"])
    out = pd.concat(rows, ignore_index=True)
    return out.loc[lambda item: item["code"].notna() & (item["ex_date"] != "")].drop_duplicates(["code", "ex_date", "action_type"])


def fill_reference() -> Dict[str, Any]:
    listings = _listings()
    industry = _industry()
    actions = _actions()
    DELIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    listings.to_csv(DELIST_FILE, index=False)
    industry.to_csv(INDUSTRY_HISTORY_FILE, index=False)
    actions.to_csv(CORPORATE_ACTIONS_FILE, index=False)
    return {
        "listings": int(len(listings)),
        "listed": int((listings["status"] == "listed").sum()),
        "delisted": int((listings["status"] == "delisted").sum()),
        "industry_rows": int(len(industry)),
        "corporate_actions": int(len(actions)),
        "paths": {"listings": str(DELIST_FILE.name), "industry": str(INDUSTRY_HISTORY_FILE.name), "actions": str(CORPORATE_ACTIONS_FILE.name)},
        "not_filled": [],
        "policy": ["不含名称带 ST 或 *ST 的股票", "不含北交所", "停牌按 0% 涨跌幅", "不要求历史指数成分", "ETF 统一 T+1"],
        "note": "上证终止上市清单的日期来自交易所字段 DELIST_DATE。申万行业只有行业代码和生效日。公司行为只保留已经实施的现金分红和送转，没有配股。",
    }
