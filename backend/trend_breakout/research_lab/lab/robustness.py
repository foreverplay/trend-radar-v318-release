"""参数邻域和成本压力只接受已经单独跑出来的结果。"""
from __future__ import annotations

from typing import Any, Dict, Mapping

from .thresholds import COST_STRESS_KEYS


def parameter_neighbors(center: float, step: float, radius: int = 2) -> list[float]:
    if step <= 0 or radius < 1:
        raise ValueError("参数邻域的步长和半径必须为正")
    return [center + (offset - radius) * step for offset in range(radius * 2 + 1)]


def parameter_stability(results: Mapping[str, float]) -> Dict[str, Any]:
    items = list(results.items())
    if len(items) < 3:
        return {"status": "missing", "cliff": None, "detail": "邻域结果少于 3 个，不能判断参数是否稳"}
    center_index = len(items) // 2
    center = float(items[center_index][1])
    neighbors = [float(value) for index, (_, value) in enumerate(items) if index != center_index]
    cliff = center > 0 and all(value <= 0 for value in neighbors)
    positive = sum(value > 0 for value in [center, *neighbors])
    stable = (not cliff) and positive >= len(items) - 1
    if cliff:
        status = "fail"
    elif stable:
        status = "pass"
    else:
        status = "weak"
    return {"status": status, "cliff": cliff, "center": items[center_index][0], "positive_count": positive}


def cost_stress(measured: Mapping[str, Any]) -> Dict[str, Any]:
    missing = [key for key in COST_STRESS_KEYS if measured.get(key) is None]
    if missing:
        return {"status": "missing", "missing": missing, "detail": "成本压力必须各自重新成交，不能把标准收益乘一个系数"}
    values = {key: float(measured[key]) for key in COST_STRESS_KEYS}
    failed = [key for key, value in values.items() if value <= 0]
    return {"status": "fail" if failed else "pass", "failed": failed, "values": values}
