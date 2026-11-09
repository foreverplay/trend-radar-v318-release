"""看文件和预检，不把空表或未证明口径当成可用数据。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from research_lab.trading_rules_provider import rule_schedule

from .paths import (
    CORPORATE_ACTIONS_FILE,
    DELIST_FILE,
    FINANCIAL_CALENDAR_FILE,
    INDUSTRY_HISTORY_FILE,
    PRECHECK_FILE,
    ST_STATUS_FILE,
    SUSPEND_FILE,
)

TABLES = (
    (ST_STATUS_FILE, ("code", "effective_date", "end_date", "st_status"), "历史 ST 生效区间"),
    (DELIST_FILE, ("code", "list_date", "delist_date"), "上市和退市日期"),
    (SUSPEND_FILE, ("code", "suspend_date", "resume_date"), "停牌区间"),
    (FINANCIAL_CALENDAR_FILE, ("code", "disclosure_date", "report_period"), "财务披露日期"),
    (INDUSTRY_HISTORY_FILE, ("code", "industry", "effective_date"), "历史行业"),
    (CORPORATE_ACTIONS_FILE, ("code", "ex_date", "action_type"), "公司行为"),
)


def _csv_info(path: Path, required: Sequence[str]) -> Dict[str, Any]:
    if not path.exists():
        return {"name": path.name, "present": False, "data_rows": 0, "missing_columns": list(required), "header": []}
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return {"name": path.name, "present": True, "data_rows": 0, "missing_columns": list(required), "header": []}
    header = [part.strip() for part in lines[0].split(",")]
    return {
        "name": path.name,
        "present": True,
        "data_rows": max(len(lines) - 1, 0),
        "missing_columns": [column for column in required if column not in header],
        "header": header,
    }


def coverage_report(data_dir: Optional[Path] = None, precheck_path: Optional[Path] = None) -> Dict[str, Any]:
    precheck_file = Path(precheck_path) if precheck_path else PRECHECK_FILE
    tables = []
    reasons: List[str] = []
    for path, required, label in TABLES:
        file_path = path if data_dir is None else Path(data_dir) / path.name
        info = _csv_info(file_path, required)
        info["label"] = label
        tables.append(info)
        if not info["present"]:
            reasons.append(f"{label}文件不存在")
        elif info["data_rows"] <= 0:
            reasons.append(f"{label}没有数据行")
        elif info["missing_columns"]:
            reasons.append(f"{label}缺少列 {','.join(info['missing_columns'])}")
    precheck = None
    if not precheck_file.exists():
        reasons.append("没有行情预检文件")
    else:
        precheck = json.loads(precheck_file.read_text(encoding="utf-8"))
        block = precheck.get("execution_block")
        if block:
            reasons.append(str(block))
        elif precheck.get("status") != "passed":
            reasons.append("行情预检没有通过")
    schedule = rule_schedule()
    if any(item.get("status") == "not_applied" for item in schedule["exchange_rules"]) or schedule["price_limits"]["status"] != "applied":
        reasons.append("涨跌幅、最小申报单位和 2026-07-06 修订条文未写入成交规则，正式模式拒绝套用")
    version_inputs = {
        "tables": [{key: item[key] for key in ("name", "present", "data_rows", "missing_columns")} for item in tables],
        "precheck_status": None if precheck is None else precheck.get("status"),
        "precheck_generated_at": None if precheck is None else precheck.get("generated_at"),
        "rules": [{"rule_id": item["rule_id"], "status": item["status"]} for item in schedule["exchange_rules"]],
    }
    data_version = hashlib.sha256(json.dumps(version_inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    return {
        "formal_allowed": not reasons,
        "reasons": reasons,
        "tables": tables,
        "data_version": data_version,
        "version_inputs": version_inputs,
        "rule_schedule": schedule,
    }
