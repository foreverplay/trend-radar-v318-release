"""从失败评价生成下一条假设。不改旧运行，也不把收益数字写进新假设。"""
from __future__ import annotations

import re
from typing import Any, Dict

from .registry import Registry

_ID = re.compile(r"^[EH](\d+)$")
_TEXT = {
    "oos_return": "样本外扣除成本后没有留下正向收益。下一次只允许新增一个条件，而且必须使用新编号。",
    "max_drawdown": "回撤超过研究上限。下一次只检查退出或仓位中的一个变化。",
    "lookahead": "发现未来数据。先去掉穿越，再谈下一个交易条件。",
    "parameter_stability": "有效参数像是单点。下一次先看相邻参数，不增加新指标。",
    "cost_stress": "成本加压后优势消失。下一次只比较成本或成交价格假设。",
    "trade_count": "交易次数不够。下一次不要把样本不足写成稳定优势。",
    "trade_concentration": "盈利集中在少数交易。下一次检查离开这些交易后是否还有优势。",
    "year_concentration": "盈利集中在个别年份。下一次按年份拆开看。",
    "regimes": "有的市场环境没有正收益。下一次只加一个环境过滤。",
}


def next_hypothesis_id(existing: list[str]) -> str:
    numbers = [12]
    for item in existing:
        match = _ID.fullmatch(item or "")
        if match:
            numbers.append(int(match.group(1)))
    return f"H{max(numbers) + 1:03d}"


def propose(registry: Registry, run_id: str) -> Dict[str, Any]:
    run = registry.get_run(run_id)
    if run is None:
        return {"created": False, "reason": "没有这次运行"}
    if run["run_status"] == "blocked" or run["result_class"] == "blocked_not_a_return":
        return {"created": False, "reason": "数据阻断没有策略成败，不能生成下一条交易假设"}
    evaluation = registry.get_metrics(run_id)
    if not evaluation or evaluation.get("grade") == "A":
        return {"created": False, "reason": "没有可解释的失败评价，不会从 A 或空白结果繁殖实验"}
    parent = registry.get_experiment(run["experiment_id"])
    if parent is None:
        return {"created": False, "reason": "找不到原实验"}
    failure = str(evaluation.get("primary_failure") or "trade_count")
    source = "这次来源不是正式市场结果。" if run["result_class"] != "formal_market" else "来源是正式市场运行。"
    hypothesis = source + _TEXT.get(failure, "原实验没有通过当前检查。下一次只新增一个条件，并使用新编号。")
    new_id = next_hypothesis_id(registry.list_experiment_ids())
    config = {
        "experiment_id": new_id,
        "name": f"后续假设 {new_id}",
        "strategy_id": parent["strategy_id"],
        "strategy_type": "Trend",
        "hypothesis": hypothesis,
        "parent_id": run["experiment_id"],
        "origin_run_id": run_id,
        "origin_failure": failure,
        "origin_result_class": run["result_class"],
        "entry_flags": ["trend_confirmation"],
        "exit_flags": ["structure_break"],
        "holding_mode": "fixed",
        "delta": "pending",
        "pending_condition": None,
        "status": "research",
        "version": "1.0",
        "parameter_space": {},
        "execution": {"signal_time": "after_close", "execution_time": "next_trade_day", "price_model": "next_open"},
        "validation": {"method": "walk_forward"},
    }
    stored = registry.get_experiment(run["experiment_id"])
    if stored and stored.get("experiment_config"):
        import json
        parent_config = json.loads(stored["experiment_config"])
        for key in ("strategy_type", "entry_flags", "exit_flags", "holding_mode"):
            if key in parent_config:
                config[key] = parent_config[key]
    registry.insert_experiment(config)
    return {"created": True, "experiment": config}
