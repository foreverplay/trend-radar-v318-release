"""V1.0 验收对照。代码接上不等于已经有正式结果。"""
from __future__ import annotations

from typing import Any, Dict, List

from research_lab.trading_rules_provider import rule_schedule

from .catalog import EXPERIMENTS, public_summary
from .coverage import coverage_report
from .paths import REGISTRY_FILE
from .registry import Registry

_LABELS = {"blocked": "数据阻断", "code_only": "代码已接上", "accepted": "正式验收"}


def _item(item_id: str, name: str, state: str, note: str) -> Dict[str, str]:
    return {"id": item_id, "name": name, "state": state, "state_label": _LABELS[state], "note": note}


def plan_status() -> Dict[str, Any]:
    report = coverage_report()
    reasons = report["reasons"]
    data_state = "blocked" if any("预检" in item or "口径" in item or "名义价" in item or "daily_bars" in item for item in reasons) else "code_only"
    universe_state = "blocked" if any(any(word in item for word in ("ST", "退市", "停牌", "财务", "行业", "公司行为")) for item in reasons) else "code_only"
    rule_state = "blocked" if any("2026-07-06" in item or "涨跌幅" in item for item in reasons) else "code_only"
    items: List[Dict[str, str]] = [
        _item("1", "历史行情数据管理", data_state, "成交价必须先证明是原始名义价"),
        _item("2", "历史股票池及状态", universe_state, "空表和当前名单不能消除幸存者偏差"),
        _item("3", "统一回测引擎", "code_only", "成交只有 execution_loop 一条路径"),
        _item("4", "A股历史交易规则", rule_state, "2026-07-06 只记录生效日，修订条款未写入成交"),
        _item("5", "交易成本", "code_only", "印花税按已核验日期；佣金在正式模式拒绝"),
        _item("6", "T+1 和涨跌停约束", "code_only", "合成行情里验证过，不是全市场正式结果"),
        _item("7", "标准策略接口", "code_only", "缺字段会阻断，不会补成买入"),
        _item("8", "12 个首批实验", "code_only", "E02 到 E12 相对 E01 各只多一个条件，还没有市场成交"),
        _item("9", "批量实验执行", "code_only", "批量命令会逐个留下阻断记录"),
        _item("10", "实验版本和数据版本", "code_only", "新的 run_id 不覆盖旧指标"),
        _item("11", "样本外验证", "code_only", "切分程序已接上，没有足够长的正式样本"),
        _item("12", "参数稳定性", "code_only", "只解释外部传入的邻域结果"),
        _item("13", "市场环境分析", "code_only", "环境标签只用当时已经能看到的收益"),
        _item("14", "策略评分与淘汰", "code_only", "样本内和缺检查不能成为 A 级候选"),
        _item("15", "策略排行榜", "code_only", "候选榜目前为空"),
        _item("16", "实验报告", "code_only", "没有的数字写无"),
        _item("17", "AI 研究假设", "code_only", "只根据失败评价生成新编号，不计算收益"),
        _item("18", "自动化测试", "code_only", "测试覆盖成交约束和评价，不是全市场验收"),
    ]
    counts = {"accepted": 0, "code_only": 0, "blocked": 0}
    for item in items:
        counts[item["state"]] += 1
    return {
        "version": "v1.0",
        "formal_backtest_allowed": report["formal_allowed"],
        "accepted": counts["accepted"],
        "summary": f"18 项正式验收里，当前 {counts['accepted']} 项通过。{counts['blocked']} 项被数据或未核验规则挡住，{counts['code_only']} 项只是代码能力。",
        "counts": counts,
        "items": items,
        "blocked_reasons": reasons,
        "data_version": report["data_version"],
        "rule_schedule": rule_schedule(),
        "experiments": [public_summary(spec) for spec in EXPERIMENTS.values()],
        "candidate_count": _candidates(),
        "registry_present": REGISTRY_FILE.exists(),
    }


def _candidates() -> int:
    if not REGISTRY_FILE.exists():
        return 0
    try:
        registry = Registry(REGISTRY_FILE)
        total = 0
        for run in registry.list_runs():
            metrics = registry.get_metrics(run["run_id"])
            if metrics and metrics.get("candidate") is True:
                total += 1
        return total
    except Exception:
        return 0
