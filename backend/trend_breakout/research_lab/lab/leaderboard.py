"""排行榜只收正式样本外候选。相关不等于已经做了组合回测。"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence


BOARDS = (
    "oos_cagr",
    "calmar",
    "max_drawdown",
    "sharpe",
    "profit_factor",
    "regime",
    "correlation",
    "score",
)


def _pearson(left: Sequence[float], right: Sequence[float]) -> float:
    mean_left = sum(left) / len(left)
    mean_right = sum(right) / len(right)
    cov = sum((a - mean_left) * (b - mean_right) for a, b in zip(left, right))
    var_left = sum((a - mean_left) ** 2 for a in left)
    var_right = sum((b - mean_right) ** 2 for b in right)
    if var_left <= 0 or var_right <= 0:
        raise ValueError("收益没有波动，不能算相关")
    return cov / (var_left ** 0.5 * var_right ** 0.5)


def boards(runs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    allowed = [item for item in runs if item.get("candidate") is True]
    return {
        "boards": {name: [] for name in BOARDS},
        "rows": allowed,
        "excluded": len(list(runs)) - len(allowed),
        "reason": "未完成正式样本外验证的运行不进入候选榜",
    }


def rank_candidates(runs: Sequence[Dict[str, Any]], board: str) -> List[Dict[str, Any]]:
    allowed = [item for item in runs if item.get("candidate") is True]
    if board == "max_drawdown":
        return sorted(allowed, key=lambda item: float(item["max_drawdown"]), reverse=True)
    if board == "score":
        return sorted(allowed, key=lambda item: float(item["score"]), reverse=True)
    key = {"oos_cagr": "oos_cagr", "calmar": "calmar", "sharpe": "sharpe", "profit_factor": "profit_factor"}.get(board)
    if key is None:
        return []
    return sorted(allowed, key=lambda item: float(item[key]), reverse=True)


def compare(runs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    blocked = {"status": "blocked", "correlation": None, "combined_return": None, "reason": "没有至少两组正式样本外候选，不能计算相关性或组合收益"}
    if len(runs) < 2 or any(not item.get("candidate") for item in runs):
        return blocked
    series = [item.get("daily_returns") for item in runs]
    if any(not isinstance(item, list) or len(item) < 20 for item in series) or len({len(item) for item in series}) != 1:
        return {"status": "blocked", "correlation": None, "combined_return": None, "reason": "对齐的日收益不足，不能计算相关"}
    try:
        value = _pearson(series[0], series[1])
    except ValueError as exc:
        return {"status": "blocked", "correlation": None, "combined_return": None, "reason": str(exc)}
    return {
        "status": "correlation_only",
        "correlation": value,
        "combined_return": None,
        "reason": "只计算了日收益相关。没有重跑组合账户，不能把两条收益相加当成组合结果",
    }
