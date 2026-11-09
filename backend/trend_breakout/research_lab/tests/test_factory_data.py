"""V2.0 数据门禁：样本不足时不能变成正式全市场结果。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_lab.lab.factory_data import grade_inventory, reference_flags, trailing_amount
from research_lab.lab.factory_universe import eligible_stock, is_bj_code, is_st_name


def test_trailing_amount_uses_only_days_through_today():
    assert trailing_amount([1, 2, 3, 4], 3) == [None, None, 2.0, 3.0]


def test_st_and_bj_names_are_excluded_from_eligible_universe():
    assert is_st_name("ST美晨")
    assert is_st_name("*ST国华")
    assert not is_st_name("招商银行")
    assert is_bj_code("920000", "BJ")
    assert eligible_stock("600036", "招商银行", "SH")
    assert not eligible_stock("920000", "安徽凤凰", "BJ")


def test_known_reference_files_do_not_clear_missing_history():
    flags = reference_flags(5000, 4900, 300, 40, 2000, 5000, 5000, 4500, True)
    assert flags["list_date"] is True
    assert flags["includes_delisted"] is True
    assert flags["adj_factor"] is True
    assert flags["pit_amount"] is True


def test_current_sample_stays_blocked_for_formal_research():
    report = grade_inventory({
        "columns": ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"],
        "stock_symbols": 33,
        "stock_basis": ["RAW"],
        "etf_symbols": 1592,
        "etf_basis": ["RAW"],
        "includes_delisted": False,
    })
    assert report["formal_status"] == "BLOCKED_DATA"
    assert report["stock_grade"] == "B"
    assert report["exploratory_stock"] is True
    assert report["exploratory_etf"] is True
    assert any(item["code"] == "FULL_MARKET" for item in report["blockers"])
    assert any(item["code"] == "DELISTED_BARS" for item in report["blockers"])


def test_qfq_prices_cannot_be_used_as_execution_prices():
    report = grade_inventory({
        "columns": ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "adj_factor"],
        "stock_symbols": 5000,
        "stock_basis": ["QFQ"],
        "etf_symbols": 0,
        "etf_basis": [],
        "includes_delisted": True,
        "adj_factor": True,
        "list_date": True,
        "delist_date": True,
        "industry_history": True,
        "corporate_actions": True,
        "pit_amount": True,
    })
    assert report["formal_status"] == "BLOCKED_DATA"
    assert report["stock_grade"] == "D"
    assert any(item["code"] == "PRICE_BASIS" for item in report["blockers"])


def test_complete_raw_inventory_can_pass_the_gate():
    report = grade_inventory({
        "columns": ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"],
        "stock_symbols": 5000,
        "stock_basis": ["RAW"],
        "etf_symbols": 1000,
        "etf_basis": ["RAW"],
        "includes_delisted": True,
        "adj_factor": True,
        "list_date": True,
        "delist_date": True,
        "industry_history": True,
        "corporate_actions": True,
        "pit_amount": True,
    })
    assert report["formal_status"] == "ALLOWED"
    assert report["blockers"] == []
