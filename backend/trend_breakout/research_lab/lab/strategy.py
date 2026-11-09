"""统一策略接口。缺字段时阻断，不把缺省值当成条件成立。"""
from __future__ import annotations

from typing import Any, Dict, List


class Strategy:
    def __init__(self, spec: Dict[str, Any]):
        self.spec = spec

    def define_universe(self, context: Dict[str, Any]) -> Dict[str, Any]:
        universe = dict(self.spec["universe"])
        if universe.get("pit_required") and not context.get("pit_available"):
            universe["status"] = "blocked"
            universe["reason"] = "没有当时点的股票池，不能用当前仍上市的名单代替"
        else:
            universe["status"] = "ok"
        return universe

    def calculate_features(self, context: Dict[str, Any]) -> Dict[str, Any]:
        row = context.get("row") or {}
        keys = list(self.spec["entry_flags"]) + list(self.spec["exit_flags"])
        if self.spec.get("holding_mode") == "while_trend":
            keys.append("trend_intact")
        return {key: row[key] for key in keys if key in row}

    def generate_signals(self, context: Dict[str, Any]) -> Dict[str, Any]:
        row = context.get("row") or {}
        missing = [key for key in self.spec["entry_flags"] if key not in row]
        if missing:
            return {"action": "BLOCKED", "reason": "feature_missing", "missing": missing}
        if all(bool(row[key]) for key in self.spec["entry_flags"]):
            return {"action": "BUY", "reason": self.spec["experiment_id"], "missing": []}
        return {"action": "FLAT", "reason": "condition_false", "missing": []}

    def generate_exits(self, context: Dict[str, Any]) -> Dict[str, Any]:
        row = context.get("row") or {}
        missing: List[str] = [key for key in self.spec["exit_flags"] if key not in row]
        if self.spec.get("holding_mode") == "while_trend" and "trend_intact" not in row:
            missing.append("trend_intact")
        if self.spec.get("holding_mode") == "fixed" and context.get("max_holding_trading_days") is None:
            missing.append("max_holding_trading_days")
        if missing:
            return {"action": "BLOCKED", "reason": "feature_missing", "missing": missing}
        reasons = [key for key in self.spec["exit_flags"] if row[key]]
        if self.spec.get("holding_mode") == "while_trend" and not row["trend_intact"]:
            reasons.append("trend_not_intact")
        if self.spec.get("holding_mode") == "fixed":
            held = context.get("held_sessions")
            if held is not None and held >= int(context["max_holding_trading_days"]):
                reasons.append("max_holding")
        if reasons:
            return {"action": "SELL", "reason": "+".join(reasons), "missing": []}
        return {"action": "HOLD", "reason": "", "missing": []}

    def calculate_position_size(self, context: Dict[str, Any]) -> Dict[str, Any]:
        portfolio = context.get("portfolio") or {}
        required = ("initial_capital", "max_positions", "max_position_weight", "reserve_cash_rate", "sizing")
        missing = [key for key in required if portfolio.get(key) is None]
        if missing:
            return {"status": "blocked", "missing": missing}
        sizing = str(portfolio["sizing"])
        if sizing not in {"equal_weight", "cap_weight", "fixed_risk", "atr_risk"}:
            return {"status": "blocked", "missing": ["sizing"]}
        if sizing in {"fixed_risk", "atr_risk"} and context.get("risk_input") is None:
            return {"status": "blocked", "reason": "risk_input_missing", "missing": ["risk_input"]}
        return {
            "status": "ok",
            "sizing": sizing,
            "max_positions": portfolio["max_positions"],
            "max_position_weight": portfolio["max_position_weight"],
            "reserve_cash_rate": portfolio["reserve_cash_rate"],
            "missing": [],
        }
