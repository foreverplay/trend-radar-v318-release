"""报告只抄已经给出的数字。没有的指标写无。"""
from __future__ import annotations

from typing import Any, Dict, Optional


def _text(value: Any) -> str:
    if value is None or value == "":
        return "无"
    if isinstance(value, float):
        return f"{value:.6f}"
    return str(value)


def render_report(spec: Dict[str, Any], evaluation: Optional[Dict[str, Any]], reason: Optional[str] = None) -> str:
    metrics = {} if not evaluation else evaluation.get("metrics") or {}
    grade = "C" if not evaluation else evaluation.get("grade")
    conclusion = reason or ("未形成可引用的正式结果" if not evaluation else f"评级 {grade}")
    lines = [
        f"策略名称：{spec.get('name')}",
        f"实验编号：{spec.get('experiment_id')}",
        f"策略版本：{spec.get('version') or '无'}",
        "",
        f"研究假设：{spec.get('hypothesis')}",
        "",
        "回测区间：无",
        "训练集区间：无",
        "验证集区间：无",
        "样本外区间：无",
        "",
        f"样本外年化收益：{_text((evaluation or {}).get('oos_return') if evaluation else None)}",
        f"最大回撤：{_text(metrics.get('max_drawdown'))}",
        f"Calmar：{_text(metrics.get('calmar'))}",
        f"Sharpe：{_text(metrics.get('sharpe'))}",
        f"胜率：{_text(metrics.get('win_rate'))}",
        f"盈亏比：{_text(metrics.get('profit_factor'))}",
        f"Profit Factor：{_text(metrics.get('profit_factor'))}",
        f"交易次数：{_text(metrics.get('trade_count'))}",
        f"平均持仓天数：{_text(metrics.get('average_holding_days'))}",
        f"资金利用率：{_text(metrics.get('exposure'))}",
        "",
        "年度收益：无",
        "市场环境表现：无",
        "交易成本分析：无",
        "参数稳定性：无",
        "样本外表现衰减：无",
        "",
        f"实验结论：{conclusion}",
        "主要优势：无",
        "主要缺陷：无",
        "下一步研究建议：无",
        "",
        f"最终评级：{grade}",
        "证据级别：不是正式市场策略结果" if not evaluation or evaluation.get("evidence_class") != "formal_market" else "证据级别：正式市场运行",
    ]
    return "\n".join(lines) + "\n"
