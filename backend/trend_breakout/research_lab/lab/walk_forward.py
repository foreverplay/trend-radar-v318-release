"""按时间切训练、验证、测试和封存段。不打乱日期。"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Sequence


def _parse(value: str) -> date:
    year, month, day = (int(part) for part in value.split("-"))
    return date(year, month, day)


def _add_years(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


def _cut(items: Sequence[str], embargo: int, minimum: int, tail: bool) -> Optional[tuple[List[str], List[str]]]:
    if len(items) <= embargo + minimum:
        return None
    if tail:
        return list(items[:-embargo]), list(items[-embargo:])
    return list(items[embargo:]), list(items[:embargo])


def _one_window(dates: Sequence[str], origin: date, train_years: int, validate_years: int, test_years: int, embargo: int) -> Optional[Dict[str, Any]]:
    cuts = [origin]
    for years in (train_years, validate_years, test_years):
        cuts.append(_add_years(cuts[-1], years))
    if _parse(dates[-1]) < cuts[-1] - timedelta(days=10):
        return None
    names = ("train", "validate", "test")
    segments = {
        name: [item for item in dates if cuts[index] <= _parse(item) < cuts[index + 1]]
        for index, name in enumerate(names)
    }
    embargoed: List[str] = []
    for name, tail in (("train", True), ("validate", False), ("validate", True), ("test", False)):
        cut = _cut(segments[name], embargo, 60, tail)
        if cut is None:
            return None
        segments[name], removed = cut
        embargoed.extend(removed)
    return {"origin": origin.isoformat(), "segments": segments, "embargo": sorted(set(embargoed))}


def split_walk_forward(
    dates: Sequence[str],
    train_years: int = 3,
    validate_years: int = 1,
    test_years: int = 1,
    embargo_sessions: int = 5,
    sealed_years: int = 1,
) -> Dict[str, Any]:
    if embargo_sessions < 1 or min(train_years, validate_years, test_years, sealed_years) < 1:
        return {"status": "invalid", "reason": "切分年数和禁运天数必须为正", "windows": [], "sealed": []}
    if len(set(dates)) != len(dates):
        return {"status": "invalid", "reason": "交易日有重复，拒绝继续", "windows": [], "sealed": []}
    ordered = sorted(dates)
    if len(ordered) < 2:
        return {"status": "insufficient", "reason": "交易日不足", "windows": [], "sealed": []}
    end = _parse(ordered[-1])
    sealed_cut = _add_years(end, -sealed_years)
    prefix = [item for item in ordered if _parse(item) < sealed_cut]
    sealed = [item for item in ordered if _parse(item) >= sealed_cut]
    if len(sealed) <= embargo_sessions + 60 or not prefix:
        return {"status": "insufficient", "reason": "区间不够同时放下训练、验证、测试和未参与调参的封存段", "windows": [], "sealed": []}
    sealed = sealed[embargo_sessions:]
    windows = []
    origin = _parse(prefix[0])
    while True:
        window = _one_window(prefix, origin, train_years, validate_years, test_years, embargo_sessions)
        if window is None:
            break
        leaked = set(sealed) & set(window["segments"]["train"] + window["segments"]["validate"] + window["segments"]["test"])
        if leaked:
            return {"status": "invalid", "reason": "封存日期进入了调参区间", "windows": [], "sealed": []}
        windows.append(window)
        origin = _add_years(origin, 1)
    if not windows:
        return {"status": "insufficient", "reason": "数据长度不够做 3 年训练、1 年验证和 1 年测试，没有缩短成年份齐全的假窗口", "windows": [], "sealed": []}
    return {
        "status": "ok",
        "order": "chronological",
        "windows": windows,
        "sealed": sealed,
        "embargo_sessions": embargo_sessions,
        "note": "封存段不参与上面任一窗口的训练、验证或测试",
    }
