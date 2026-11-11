"""Load V3.1.8 board payloads from JSON or push markdown."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SECTION_MAP = {
    "成熟入场榜": "mature_entry",
    "趋势全榜": "trend_all",
    "观察池": "watch_pool",
    "过热延伸": "extended",
}

HEADER_MAP = {
    "股票": "stock",
    "阶段": "stage",
    "趋势等级": "trend_grade",
    "TrendGrade": "trend_grade",
    "成熟度": "maturity",
    "入场状态": "entry_status",
    "EntryStatus": "entry_status",
    "路径": "path",
    "趋势涨幅%": "trend_gain_pct",
    "技术分": "tech",
    "Tech": "tech",
    "延续分": "cont",
    "Cont": "cont",
    "板块分": "sector",
    "Sector": "sector",
    "保护价": "protect",
    "破坏价": "break_price",
    "退出信号": "exit_signal",
    "ExitSignal": "exit_signal",
}


def normalize_board_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """样例 JSON 常见中文列名；前端读英文键。缺英文键时从中文别名补上。"""
    out = dict(row)
    for src, dst in HEADER_MAP.items():
        if src not in row:
            continue
        cur = out.get(dst)
        if cur is None or cur == "":
            out[dst] = row[src]
    return out


def normalize_boards_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    boards = payload.get("boards")
    if not isinstance(boards, dict):
        return payload
    out = dict(payload)
    out["boards"] = {
        key: [normalize_board_row(row) for row in rows]
        if isinstance(rows, list)
        else rows
        for key, rows in boards.items()
    }
    return out


def parse_push_markdown(text: str, t_date: Optional[str] = None) -> Dict[str, Any]:
    boards: Dict[str, List[Dict[str, Any]]] = {
        "mature_entry": [],
        "trend_all": [],
        "watch_pool": [],
        "extended": [],
    }
    current = None
    header = None
    regime = None
    market_score = None
    disclaimer = None
    for line in text.splitlines():
        if line.startswith("regime=") or "MarketScore=" in line:
            m = re.search(r"regime=([^\s（(]+)", line)
            if m:
                regime = m.group(1)
            m2 = re.search(r"MarketScore=([0-9.]+)", line)
            if m2:
                market_score = float(m2.group(1))
        if line.startswith(">") and "禁止荐买" in line:
            disclaimer = line.lstrip("> ").strip()
        m = re.match(r"^##\s+(\S+)", line)
        if m:
            title = m.group(1)
            current = None
            header = None
            for k, v in SECTION_MAP.items():
                if title.startswith(k):
                    current = v
                    break
            continue
        if current is None:
            continue
        if line.startswith("|") and "股票" in line:
            header = [c.strip() for c in line.strip("|").split("|")]
            continue
        if line.startswith("|") and re.match(r"^\|\s*-+", line):
            continue
        if line.startswith("|") and header:
            cols = [c.strip() for c in line.strip("|").split("|")]
            row: Dict[str, Any] = {}
            for h, c in zip(header, cols):
                row[HEADER_MAP.get(h, h)] = c
            sm = re.match(r"(.+?)\((\d{6})\)", row.get("stock", ""))
            if sm:
                row["name"] = sm.group(1).strip()
                row["code"] = sm.group(2)
            boards[current].append(row)

    if not t_date:
        m = re.search(r"(20\d{2}-\d{2}-\d{2})", text)
        t_date = m.group(1) if m else None

    return {
        "version": "V3.1.8",
        "t_date": t_date,
        "title": f"趋势分析雷达 V3.1.8 观察榜 {t_date or ''}".strip(),
        "regime": regime,
        "market_score": market_score,
        "disclaimer": disclaimer
        or "观察池；A+≠今天必买；禁止荐买 / 预测必涨。",
        "counts": {k: len(v) for k, v in boards.items()},
        "boards": boards,
        "source": "markdown",
    }


def load_boards_json(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def find_sample_root() -> Path:
    here = Path(__file__).resolve()
    # backend/api -> backend -> release/data/sample
    cand = here.parents[2] / "data" / "sample"
    if cand.is_dir():
        return cand
    return here.parents[1] / "trend_breakout"


def list_board_dates(sample_root: Optional[Path] = None) -> List[str]:
    root = sample_root or find_sample_root()
    dates = set()
    for p in root.glob("boards_v318_*.json"):
        m = re.search(r"boards_v318_(\d{8})\.json", p.name)
        if m:
            ymd = m.group(1)
            dates.add(f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}")
    for p in root.glob("push_close_v318_*.md"):
        m = re.search(r"push_close_v318_(\d{8})\.md", p.name)
        if m:
            ymd = m.group(1)
            dates.add(f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}")
    return sorted(dates, reverse=True)


def attach_refresh(payload: Dict[str, Any], sample_root: Path) -> Dict[str, Any]:
    # 刷榜进程写入；页面据此知道当前文件是否还是上一轮导出。
    path = sample_root.parent / "cache" / "board_refresh.json"
    if not path.is_file():
        return payload
    try:
        payload["refresh"] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return payload
    return payload


def load_latest(sample_root: Optional[Path] = None) -> Dict[str, Any]:
    root = sample_root or find_sample_root()
    jsons = sorted(root.glob("boards_v318_*.json"), reverse=True)
    if jsons:
        return attach_refresh(finalize_boards_payload(load_boards_json(jsons[0]), root), root)
    mds = sorted(root.glob("push_close_v318_*.md"), reverse=True)
    if mds:
        return attach_refresh(
            finalize_boards_payload(parse_push_markdown(mds[0].read_text(encoding="utf-8")), root),
            root,
        )
    raise FileNotFoundError(f"No boards sample under {root}")


def load_by_date(date: str, sample_root: Optional[Path] = None) -> Dict[str, Any]:
    root = sample_root or find_sample_root()
    ymd = date.replace("-", "")
    jp = root / f"boards_v318_{ymd}.json"
    if jp.is_file():
        return finalize_boards_payload(load_boards_json(jp), root)
    mp = root / f"push_close_v318_{ymd}.md"
    if mp.is_file():
        return finalize_boards_payload(parse_push_markdown(mp.read_text(encoding="utf-8"), t_date=date), root)
    raise FileNotFoundError(f"No boards for date {date}")


BOARD_LABELS = {
    "mature_entry": "成熟入场榜",
    "trend_all": "趋势全榜",
    "watch_pool": "观察池",
    "extended": "过热延伸",
}

CANDIDATE_BOARD_KEYS = {
    "MAIN": "mature_entry",
    "TREND_FULL": "trend_all",
    "WATCH_POOL": "watch_pool",
    "EXTENDED": "extended",
}

FLAG_BOARD_KEYS = {
    "in_mature_entry": "mature_entry",
    "in_trend_full": "trend_all",
    "in_watch_pool": "watch_pool",
    "in_extended": "extended",
}


def _norm_code(value: Any) -> str:
    text = re.sub(r"\D", "", str(value or ""))
    return text.zfill(6) if text else ""


def _ymd_to_iso(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"


def _backfill_root(sample_root: Path) -> Path:
    # data/sample -> repo root / backend/trend_breakout/cache/backfill_isolated
    return sample_root.resolve().parents[1] / "backend" / "trend_breakout" / "cache" / "backfill_isolated"


def _trend_root(sample_root: Path) -> Path:
    return sample_root.resolve().parents[1] / "backend" / "trend_breakout"


def _fmt_board_num(value: Any, digits: int = 1) -> Optional[str]:
    if value is None or value == "" or value == "—":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{num:.{digits}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _candidates_path_for_day(day: str, sample_root: Path) -> Optional[Path]:
    """同日完整 TREND_FULL 在 candidates；展示 JSON 推送口径会截断到约 25 条。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return None
    ymd = day.replace("-", "")
    backfill = _backfill_root(sample_root) / ymd / "candidates_v318.json"
    if backfill.is_file():
        return backfill
    latest = _trend_root(sample_root) / "candidates_v318.json"
    if not latest.is_file():
        return None
    try:
        payload = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    cand_day = str(payload.get("t_date") or "").replace("/", "-")[:10]
    return latest if cand_day == day else None


def _board_row_from_candidate(row: Dict[str, Any]) -> Dict[str, Any]:
    code = _norm_code(row.get("code6") or row.get("code") or row.get("symbol"))
    name = str(row.get("name") or "").strip() or code
    path_raw = "RAPID" if row.get("rapid_main_rise") else (row.get("grade_path") or None)
    gain = None
    trend_return = row.get("trend_return")
    if trend_return is not None and trend_return != "":
        try:
            gain = f"{float(trend_return) * 100:.1f}"
        except (TypeError, ValueError):
            gain = None
    return normalize_board_row(
        {
            "stock": f"{name}({code})" if code else name,
            "name": name,
            "code": code,
            "stage": row.get("lifecycle") or row.get("phase_cn"),
            "trend_grade": row.get("grade_v318") or row.get("grade"),
            "maturity": row.get("maturity"),
            "entry_status": row.get("entry_window") or row.get("entry_status"),
            "path": path_raw,
            "trend_gain_pct": gain,
            "tech": _fmt_board_num(row.get("tech_score")),
            "cont": _fmt_board_num(row.get("continuity_score")),
            "sector": _fmt_board_num(row.get("sector_score")),
            "protect": _fmt_board_num(row.get("protection_price"), 2),
            "break_price": _fmt_board_num(row.get("break_price"), 2),
            "exit_signal": row.get("exit_signal"),
        }
    )


def expand_trend_all_from_candidates(payload: Dict[str, Any], sample_root: Path) -> Dict[str, Any]:
    """用同日 candidates 的完整 TREND_FULL 替换推送截断后的趋势全榜（含全部 A+/A/B/C）。"""
    day = str(payload.get("t_date") or "")[:10]
    path = _candidates_path_for_day(day, sample_root)
    if path is None:
        return payload
    try:
        cand = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return payload
    rows = cand.get("TREND_FULL") or []
    if not isinstance(rows, list) or not rows:
        return payload
    out = dict(payload)
    boards = dict(out.get("boards") or {})
    boards["trend_all"] = [_board_row_from_candidate(row) for row in rows]
    out["boards"] = boards
    counts = dict(out.get("counts") or {})
    counts["trend_all"] = len(boards["trend_all"])
    out["counts"] = counts
    return out


def finalize_boards_payload(payload: Dict[str, Any], sample_root: Path) -> Dict[str, Any]:
    return expand_trend_all_from_candidates(normalize_boards_payload(payload), sample_root)


def list_history_board_dates(sample_root: Optional[Path] = None) -> List[str]:
    """展示榜 JSON + 回填 candidates 里所有可核对交易日。"""
    root = sample_root or find_sample_root()
    dates = set(list_board_dates(root))
    backfill = _backfill_root(root)
    if backfill.is_dir():
        for folder in backfill.iterdir():
            if folder.is_dir() and re.fullmatch(r"\d{8}", folder.name) and (folder / "candidates_v318.json").is_file():
                dates.add(_ymd_to_iso(folder.name))
    latest = _trend_root(root) / "candidates_v318.json"
    if latest.is_file():
        try:
            payload = json.loads(latest.read_text(encoding="utf-8"))
            day = str(payload.get("t_date") or "").replace("/", "-")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                dates.add(day)
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    return sorted(dates, reverse=True)


def _hit_from_display_row(row: Dict[str, Any], board: str) -> Dict[str, Any]:
    return {
        "board": board,
        "board_label": BOARD_LABELS[board],
        "trend_grade": row.get("trend_grade") or row.get("趋势等级") or row.get("grade_v318") or row.get("grade"),
        "stage": row.get("stage") or row.get("phase_cn") or row.get("lifecycle"),
        "entry_status": row.get("entry_status") or row.get("入场状态"),
        "maturity": row.get("maturity"),
        "path": row.get("path") or row.get("grade_path"),
        "trend_gain_pct": row.get("trend_gain_pct"),
        "source": "display_board",
    }


def _hit_from_candidate_row(row: Dict[str, Any], board: str) -> Dict[str, Any]:
    return {
        "board": board,
        "board_label": BOARD_LABELS[board],
        "trend_grade": row.get("grade_v318") or row.get("grade") or row.get("plan_grade"),
        "stage": row.get("phase_cn") or row.get("lifecycle"),
        "entry_status": None,
        "maturity": None,
        "path": row.get("grade_path") or row.get("section_cn"),
        "trend_gain_pct": row.get("trend_gain_pct"),
        "source": "candidates_v318",
    }


def _membership_from_candidates(path: Path, needle: str) -> Tuple[str, List[Dict[str, Any]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    name = ""
    found: Dict[str, Dict[str, Any]] = {}
    for section, board in CANDIDATE_BOARD_KEYS.items():
        for row in payload.get(section) or []:
            if _norm_code(row.get("code6") or row.get("code") or row.get("symbol")) != needle:
                continue
            if not name:
                name = str(row.get("name") or "").strip()
            found[board] = _hit_from_candidate_row(row, board)
            for flag, flagged_board in FLAG_BOARD_KEYS.items():
                if row.get(flag):
                    found[flagged_board] = _hit_from_candidate_row(row, flagged_board)
    return name, list(found.values())


def _membership_from_display(day: str, root: Path, needle: str) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        payload = load_by_date(day, root)
    except FileNotFoundError:
        return "", []
    name = ""
    hit_boards: List[Dict[str, Any]] = []
    boards = payload.get("boards") or {}
    for key in BOARD_LABELS:
        for row in boards.get(key) or []:
            if _norm_code(row.get("code") or row.get("stock")) != needle:
                continue
            if not name:
                name = str(row.get("name") or "").strip()
                if not name:
                    stock = str(row.get("stock") or "")
                    m = re.match(r"(.+?)\((\d{6})\)", stock)
                    name = m.group(1).strip() if m else stock
            hit_boards.append(_hit_from_display_row(row, key))
            break
    return name, hit_boards


def _filter_dates_by_years(dates: Sequence[str], years: int) -> Tuple[List[str], Optional[str], Optional[str]]:
    if not dates:
        return [], None, None
    end = max(dates)
    if years <= 0:
        return sorted(dates, reverse=True), min(dates), end
    end_dt = datetime.strptime(end, "%Y-%m-%d").date()
    try:
        start_dt = end_dt.replace(year=end_dt.year - years)
    except ValueError:
        start_dt = end_dt.replace(month=2, day=28, year=end_dt.year - years)
    start = start_dt.isoformat()
    chosen = [day for day in dates if start <= day <= end]
    return sorted(chosen, reverse=True), start, end


def stock_board_history(code: str, sample_root: Optional[Path] = None, years: int = 1) -> Dict[str, Any]:
    """扫描本地展示榜和回填全量趋势候选，列出该股进入各趋势榜的日期。

    years=1 表示从本地最新榜单日起向前一年；years=0 表示全部本地可得日期。
    优先用 candidates_v318 的 TREND_FULL 等全量入榜结果，避免只看到页面截断的前 25 名。
    """
    root = sample_root or find_sample_root()
    needle = _norm_code(code)
    if len(needle) != 6:
        raise ValueError("股票代码须为 6 位数字")
    if years < 0 or years > 10:
        raise ValueError("years 只接受 0 到 10，0 表示不限制")

    all_dates = list_history_board_dates(root)
    dates, request_start, request_end = _filter_dates_by_years(all_dates, years)
    backfill = _backfill_root(root)
    trend_root = _trend_root(root)
    appearances: List[Dict[str, Any]] = []
    name = ""
    candidate_days = 0
    display_days = 0

    for day in dates:
        ymd = day.replace("-", "")
        hit_boards: List[Dict[str, Any]] = []
        day_name = ""
        cand_path = backfill / ymd / "candidates_v318.json"
        latest = trend_root / "candidates_v318.json"
        if cand_path.is_file():
            day_name, hit_boards = _membership_from_candidates(cand_path, needle)
            candidate_days += 1
        elif latest.is_file():
            try:
                latest_payload = json.loads(latest.read_text(encoding="utf-8"))
                if str(latest_payload.get("t_date") or "")[:10] == day:
                    day_name, hit_boards = _membership_from_candidates(latest, needle)
                    candidate_days += 1
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        if not hit_boards:
            day_name, hit_boards = _membership_from_display(day, root, needle)
            if hit_boards:
                display_days += 1
        if day_name and not name:
            name = day_name
        if hit_boards:
            # 同一天同一榜去重，全量候选优先
            uniq: Dict[str, Dict[str, Any]] = {}
            for item in hit_boards:
                uniq[str(item["board"])] = item
            appearances.append({"date": day, "boards": list(uniq.values())})

    appearances.sort(key=lambda item: item["date"], reverse=True)
    available_start = min(all_dates) if all_dates else None
    available_end = max(all_dates) if all_dates else None
    coverage_days = None
    if available_start and available_end:
        coverage_days = (datetime.strptime(available_end, "%Y-%m-%d").date() - datetime.strptime(available_start, "%Y-%m-%d").date()).days
    short = bool(years > 0 and coverage_days is not None and coverage_days < years * 365 - 5)
    note_parts = [
        f"默认按近 {years} 年窗口扫描" if years > 0 else "扫描本地全部可得榜单日期",
        "优先使用回填目录里的全量趋势候选（含趋势全榜完整名单），不是页面上只展示的前几十名。",
        "没有本地榜单文件的交易日不会出现。",
    ]
    if short:
        note_parts.append(
            f"本地榜单目前大约只覆盖 {available_start} 至 {available_end}（约 {coverage_days} 天），还不满 {years} 年；结果只反映已有文件。"
        )
    return {
        "code": needle,
        "name": name or needle,
        "years": years,
        "request_start": request_start,
        "request_end": request_end,
        "available_start": available_start,
        "available_end": available_end,
        "dates_available": len(all_dates),
        "dates_scanned": len(dates),
        "candidate_days": candidate_days,
        "display_days": display_days,
        "hit_count": len(appearances),
        "appearances": appearances,
        "board_labels": BOARD_LABELS,
        "coverage_short": short,
        "note": "".join(note_parts),
    }


# ---- Dividend Trend V3.1.9 (additive; Growth boards unchanged) ----

DIVIDEND_SECTION_MAP = {
    "优质红利": "quality",
    "当前机会": "opportunity",
    "风险观察": "risk_watch",
}

DIVIDEND_SECTION_TITLES = {
    "quality": "优质红利",
    "opportunity": "当前机会",
    "risk_watch": "风险观察",
}


def _empty_dividend_boards() -> Dict[str, Dict[str, Any]]:
    return {
        key: {"id": key, "title": title, "rows": []}
        for key, title in DIVIDEND_SECTION_TITLES.items()
    }


def normalize_dividend_payload(raw: Dict[str, Any], source: str = "json") -> Dict[str, Any]:
    """Map Chinese board keys → stable API ids; keep Chinese title on each section."""
    boards = _empty_dividend_boards()
    src_boards = raw.get("boards") or {}
    if isinstance(src_boards, dict):
        for cn_title, rows in src_boards.items():
            api_id = DIVIDEND_SECTION_MAP.get(cn_title)
            if not api_id:
                # already-normalized id
                if cn_title in DIVIDEND_SECTION_TITLES and isinstance(rows, dict):
                    boards[cn_title] = {
                        "id": cn_title,
                        "title": rows.get("title") or DIVIDEND_SECTION_TITLES[cn_title],
                        "rows": list(rows.get("rows") or []),
                    }
                elif cn_title in DIVIDEND_SECTION_TITLES and isinstance(rows, list):
                    boards[cn_title]["rows"] = list(rows)
                continue
            if isinstance(rows, dict):
                boards[api_id] = {
                    "id": api_id,
                    "title": rows.get("title") or cn_title,
                    "rows": list(rows.get("rows") or []),
                }
            else:
                boards[api_id]["rows"] = list(rows or [])

    as_of = raw.get("as_of") or raw.get("t_date")
    t_date = None
    if isinstance(as_of, str) and as_of:
        t_date = as_of[:10] if len(as_of) >= 10 else as_of

    counts = {k: len(v.get("rows") or []) for k, v in boards.items()}
    return {
        "strategy": raw.get("strategy") or "DIVIDEND_TREND",
        "version": raw.get("version") or "V3.1.9",
        "phase": raw.get("phase"),
        "t_date": t_date,
        "as_of": as_of,
        "generated_at": raw.get("generated_at"),
        "timezone": raw.get("timezone") or "Asia/Shanghai",
        "title": f"红利趋势榜 V3.1.9 {t_date or ''}".strip(),
        "disclaimer": raw.get("disclaimer")
        or "观察池；红利三区须当日趋势观察评级 A+/A，当前机会红利等级也须 A+/A；禁止荐买 / 预测必涨。",
        "counts": counts,
        "boards": boards,
        "grade_counts": raw.get("grade_counts") or {},
        "risk_counts": raw.get("risk_counts") or {},
        "entry_counts": raw.get("entry_counts") or {},
        "n_scored": raw.get("n_scored"),
        "n_trap": raw.get("n_trap"),
        "known_gaps": raw.get("known_gaps") or [],
        "publish_close_v318_untouched": raw.get("publish_close_v318_untouched", True),
        "source": source,
    }


def list_dividend_dates(sample_root: Optional[Path] = None) -> List[str]:
    root = sample_root or find_sample_root()
    dates = set()
    for p in root.glob("dividend_board_*.json"):
        if p.name.endswith("_summary.json"):
            continue
        m = re.search(r"dividend_board_(\d{8})\.json", p.name)
        if m:
            ymd = m.group(1)
            dates.add(f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}")
    return sorted(dates, reverse=True)


def load_dividend_latest(sample_root: Optional[Path] = None) -> Dict[str, Any]:
    root = sample_root or find_sample_root()
    dated = sorted(
        (p for p in root.glob("dividend_board_*.json") if not p.name.endswith("_summary.json")),
        reverse=True,
    )
    if dated:
        return normalize_dividend_payload(load_boards_json(dated[0]), source="json")
    latest = root / "dividend_board_latest_summary.json"
    if latest.is_file():
        return normalize_dividend_payload(load_boards_json(latest), source="json-summary")
    raise FileNotFoundError(f"No dividend boards sample under {root}")


def load_dividend_by_date(date: str, sample_root: Optional[Path] = None) -> Dict[str, Any]:
    root = sample_root or find_sample_root()
    ymd = date.replace("-", "")
    jp = root / f"dividend_board_{ymd}.json"
    if jp.is_file():
        return normalize_dividend_payload(load_boards_json(jp), source="json")
    sp = root / f"dividend_board_{ymd}_summary.json"
    if sp.is_file():
        return normalize_dividend_payload(load_boards_json(sp), source="json-summary")
    raise FileNotFoundError(f"No dividend boards for date {date}")
