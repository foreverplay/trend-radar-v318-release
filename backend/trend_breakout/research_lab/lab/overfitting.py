"""CSCV 的样本内最优在样本外低于中位数的频率。

这只是过拟合概率的辅助接口，不能代替按时间推进的样本外测试。
"""
from __future__ import annotations

from itertools import combinations
from typing import Any, Dict, List, Sequence


def _slice_indexes(length: int, slices: int) -> List[List[int]]:
    width = length // slices
    return [list(range(index * width, (index + 1) * width)) for index in range(slices)]


def _mean(matrix: Sequence[Sequence[float]], rows: Sequence[int], column: int) -> float:
    return sum(matrix[row][column] for row in rows) / len(rows)


def probability_of_overfitting(matrix: Sequence[Sequence[float]], slices: int = 8) -> Dict[str, Any]:
    if slices < 2 or slices % 2:
        return {"status": "invalid", "pbo": None, "detail": "切片数必须是大于等于 2 的偶数"}
    if not matrix or len(matrix) < slices or any(len(row) != len(matrix[0]) for row in matrix):
        return {"status": "insufficient", "pbo": None, "detail": "收益矩阵不足或各列长度不一致"}
    columns = len(matrix[0])
    if columns < 2:
        return {"status": "insufficient", "pbo": None, "detail": "至少需要两个策略列"}
    groups = _slice_indexes(len(matrix), slices)
    choices = list(combinations(range(slices), slices // 2))
    if len(choices) > 5000:
        return {"status": "refused_too_many_combinations", "pbo": None, "detail": "组合太多，缩小切片数后再算"}
    below = 0
    for chosen in choices:
        ins = [index for group in chosen for index in groups[group]]
        outs = [index for group in range(slices) if group not in chosen for index in groups[group]]
        ins_score = [_mean(matrix, ins, column) for column in range(columns)]
        best = max(range(columns), key=lambda column: (ins_score[column], -column))
        out_score = [_mean(matrix, outs, column) for column in range(columns)]
        order = sorted(range(columns), key=lambda column: (out_score[column], -column), reverse=True)
        rank = order.index(best) + 1
        if rank > (columns + 1) / 2:
            below += 1
    return {
        "status": "ok",
        "method": "cscv_below_median",
        "pbo": below / len(choices),
        "combinations": len(choices),
        "below_median": below,
        "limitation": "不能代替按时间顺序保留的样本外测试",
    }
