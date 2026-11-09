"""策略评级。样本内结果和缺检查都不能进候选。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .metrics import compute_metrics
from .robustness import cost_stress, parameter_stability
from .thresholds import GATES, REGIME_KEYS


def _check(name: str, status: str, severity: str, detail: str) -> Dict[str, str]:
    return {"name": name, "status": status, "severity": severity, "detail": detail}


def _resolve_metrics(payload: Dict[str, Any]) -> Dict[str, Any]:
    if payload.get("equity") is not None:
        return compute_metrics(payload["equity"], payload.get("trades"))
    return dict(payload.get("metrics") or {})


def evaluate(payload: Dict[str, Any]) -> Dict[str, Any]:
    metrics = _resolve_metrics(payload)
    oos = payload.get("oos") is True
    checks: List[Dict[str, str]] = []
    if not oos:
        checks.append(_check("oos_partition", "missing", "required", "没有标明样本外区间，不能把这段收益当成样本外"))
    else:
        oos_return = payload.get("oos_return", metrics.get("cagr"))
        if oos_return is None:
            checks.append(_check("oos_return", "missing", "reject", "样本外收益没有算出来"))
        elif float(oos_return) <= 0:
            checks.append(_check("oos_return", "fail", "reject", "扣除成本后的样本外收益不为正"))
        else:
            checks.append(_check("oos_return", "pass", "reject", "样本外收益为正"))

    drawdown = metrics.get("max_drawdown")
    if drawdown is None:
        checks.append(_check("max_drawdown", "missing", "reject", "没有最大回撤"))
    elif float(drawdown) < -float(GATES["max_drawdown"]):
        checks.append(_check("max_drawdown", "fail", "reject", "最大回撤超过配置上限"))
    else:
        checks.append(_check("max_drawdown", "pass", "reject", "最大回撤未超过配置上限"))

    if payload.get("lookahead_checked") is not True or not isinstance(payload.get("lookahead_findings"), list):
        checks.append(_check("lookahead", "missing", "reject", "还没有做未来数据检查"))
    elif payload["lookahead_findings"]:
        checks.append(_check("lookahead", "fail", "reject", "存在未来数据或时间穿越"))
    else:
        checks.append(_check("lookahead", "pass", "reject", "未来数据检查没有发现项"))

    stability = parameter_stability(payload.get("parameter_results") or {})
    if stability["status"] == "missing":
        checks.append(_check("parameter_stability", "missing", "reject", stability["detail"]))
    elif stability["cliff"]:
        checks.append(_check("parameter_stability", "fail", "reject", "中心参数为正、相邻参数不为正"))
    elif stability["status"] == "weak":
        checks.append(_check("parameter_stability", "fail", "soft", "参数邻域没有形成连续有效区域"))
    else:
        checks.append(_check("parameter_stability", "pass", "reject", "相邻参数没有断崖"))

    stress = cost_stress(payload.get("cost_stress") or {})
    if stress["status"] == "missing":
        checks.append(_check("cost_stress", "missing", "reject", stress["detail"]))
    elif stress["status"] == "fail":
        checks.append(_check("cost_stress", "fail", "reject", "成本压力后的收益不为正"))
    else:
        checks.append(_check("cost_stress", "pass", "reject", "四档成本压力后的收益都为正"))

    trades = metrics.get("trade_count")
    if trades is None:
        checks.append(_check("trade_count", "missing", "soft", "没有可配对的完整交易数"))
    elif int(trades) < int(GATES["min_trades"]):
        checks.append(_check("trade_count", "fail", "soft", f"完整交易少于 {GATES['min_trades']}，统计样本不足"))
    else:
        checks.append(_check("trade_count", "pass", "soft", "交易次数达到初筛参考"))

    for name, limit_key, label in (
        ("trade_concentration", "max_trade_profit_share", "单笔盈利占比"),
        ("year_concentration", "max_year_profit_share", "单年盈利占比"),
    ):
        value = metrics.get("top_trade_profit_share" if name == "trade_concentration" else "top_year_profit_share")
        if value is None:
            checks.append(_check(name, "missing", "soft", f"没有{label}"))
        elif float(value) > float(GATES[limit_key]):
            checks.append(_check(name, "fail", "soft", f"{label}超过配置"))
        else:
            checks.append(_check(name, "pass", "soft", f"{label}未超过配置"))

    calmar = metrics.get("calmar")
    if calmar is None:
        checks.append(_check("calmar", "missing", "soft", "没有可发布的 Calmar"))
    elif float(calmar) < float(GATES["min_calmar"]):
        checks.append(_check("calmar", "fail", "soft", "Calmar 低于研究参考值"))
    else:
        checks.append(_check("calmar", "pass", "soft", "Calmar 达到研究参考值"))

    factor = metrics.get("profit_factor")
    if factor is None:
        checks.append(_check("profit_factor", "missing", "soft", "没有盈亏比"))
    elif float(factor) < float(GATES["min_profit_factor"]):
        checks.append(_check("profit_factor", "fail", "soft", "Profit Factor 低于研究参考值"))
    else:
        checks.append(_check("profit_factor", "pass", "soft", "Profit Factor 达到研究参考值"))

    regimes = payload.get("regimes") or {}
    missing_regimes = [key for key in REGIME_KEYS if (regimes.get(key) or {}).get("cagr") is None]
    if missing_regimes:
        checks.append(_check("regimes", "missing", "soft", "市场环境收益不完整"))
    elif any(float(regimes[key]["cagr"]) <= 0 for key in REGIME_KEYS):
        checks.append(_check("regimes", "fail", "soft", "至少一个市场环境的收益不为正"))
    else:
        checks.append(_check("regimes", "pass", "soft", "列出的市场环境收益都为正"))

    if any(item["status"] == "fail" and item["severity"] == "reject" for item in checks):
        grade = "D"
    elif any(item["status"] == "missing" for item in checks):
        grade = "C"
    elif any(item["status"] == "fail" for item in checks):
        grade = "B"
    else:
        grade = "A"
    primary = next((item["name"] for item in checks if item["status"] == "fail"), None)
    if primary is None:
        primary = next((item["name"] for item in checks if item["status"] == "missing"), None)
    evidence = payload.get("evidence_class") or "not_strategy_evidence"
    candidate = grade == "A" and evidence == "formal_market" and payload.get("price_basis") == "raw" and oos
    return {
        "grade": grade,
        "primary_failure": primary,
        "sample_insufficient": trades is not None and int(trades) < int(GATES["min_trades"]),
        "candidate": candidate,
        "checks": checks,
        "metrics": metrics,
        "evidence_class": evidence,
        "thresholds": dict(GATES),
    }
