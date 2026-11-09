"""样本切分和多重试验校正。2026 年的交易不参与选策略。"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

TRAIN_END = "2024-12-31"
VALIDATE_START = "2025-01-01"
VALIDATE_END = "2025-12-31"
TEST_START = "2026-01-01"


def _norm_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def split_trades(trades: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    train, validate, test = [], [], []
    for trade in trades:
        signal = str(trade.get("signal_date") or "")
        if signal <= TRAIN_END:
            train.append(trade)
        elif VALIDATE_START <= signal <= VALIDATE_END:
            validate.append(trade)
        elif signal >= TEST_START:
            test.append(trade)
    return {"train": train, "validate": validate, "test": test}


def deflated_sharpe(returns: Sequence[float], n_trials: int) -> Optional[float]:
    """用交易收益估计的夏普，相对已尝试策略数量做折扣。不是账户年化。"""
    values = [float(item) for item in returns if item is not None]
    count = len(values)
    if count < 8 or n_trials < 1:
        return None
    mean = sum(values) / count
    var = sum((item - mean) ** 2 for item in values) / (count - 1)
    if var <= 0:
        return None
    sharpe = mean / math.sqrt(var)
    std = math.sqrt(var)
    skew = sum((item - mean) ** 3 for item in values) / count / (std ** 3)
    kurt = sum((item - mean) ** 4 for item in values) / count / (var ** 2)
    benchmark = math.sqrt(2.0 * math.log(max(n_trials, 2)))
    width = (1.0 - skew * sharpe + (kurt - 1.0) / 4.0 * sharpe * sharpe) / (count - 1)
    if width <= 0:
        return None
    return _norm_cdf((sharpe - benchmark) / math.sqrt(width))
