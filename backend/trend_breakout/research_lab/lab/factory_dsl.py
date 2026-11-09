"""V2 策略定义。只组合已经能成交的买卖条件，重复定义不另编号。"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Any, Dict, List, Optional, Sequence

from .optimizer_lite import ENTRY_TEXT, EXIT_TEXT
from .v14_engine import ATOM_TEXT

# 新股票池没有当时点评级，评级条件不进入本轮生成。
FACTORY_ATOMS = [name for name in list(ENTRY_TEXT) + ["vol_1_2", "vol_1_5", "rs60_positive", "rs20_positive", "index_ma60"] if name != "B12"]
FACTORY_EXITS = [name for name in EXIT_TEXT if name != "grade_drop"]


def strategy_hash(conditions: Sequence[str], exit_name: str, asset: str = "stock") -> str:
    payload = {"asset": asset, "conditions": sorted(conditions), "exit": exit_name, "method": "v2_independent_100000"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def strategy_id(digest: str) -> str:
    return "F" + digest[:16]


def describe(conditions: Sequence[str], exit_name: str) -> Dict[str, str]:
    buy = " 且 ".join(ATOM_TEXT.get(name, name) for name in conditions)
    sell = EXIT_TEXT.get(exit_name, exit_name)
    return {"buy": buy, "sell": sell, "name": f"{buy} / {exit_name}"}


def generate_specs(limit: int, seed: int = 20261109, existing: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    seen = set(existing or [])
    chosen: List[Dict[str, Any]] = []
    guard = 0
    while len(chosen) < limit and guard < limit * 50:
        guard += 1
        size = 1 if rng.random() < 0.34 else 2 if rng.random() < 0.75 else 3
        conditions = sorted(rng.sample(FACTORY_ATOMS, size))
        exit_name = rng.choice(FACTORY_EXITS)
        digest = strategy_hash(conditions, exit_name)
        if digest in seen:
            continue
        seen.add(digest)
        chosen.append({"conditions": conditions, "exit": exit_name, "asset": "stock", "hash": digest, "strategy_id": strategy_id(digest), "origin": "random"})
    return chosen


def mutate_spec(parent: Dict[str, Any], rng: random.Random) -> Dict[str, Any]:
    conditions = list(parent["conditions"])
    exit_name = parent["exit"]
    if rng.random() < 0.5 and conditions:
        conditions[rng.randrange(len(conditions))] = rng.choice(FACTORY_ATOMS)
    else:
        exit_name = rng.choice(FACTORY_EXITS)
    if rng.random() < 0.25 and len(conditions) < 3:
        extra = rng.choice(FACTORY_ATOMS)
        if extra not in conditions:
            conditions.append(extra)
    if rng.random() < 0.15 and len(conditions) > 1:
        conditions.pop(rng.randrange(len(conditions)))
    conditions = sorted(set(conditions))
    digest = strategy_hash(conditions, exit_name)
    return {"conditions": conditions, "exit": exit_name, "asset": "stock", "hash": digest, "strategy_id": strategy_id(digest), "origin": "mutate", "parent_id": parent.get("strategy_id")}


def cross_spec(left: Dict[str, Any], right: Dict[str, Any], rng: random.Random) -> Dict[str, Any]:
    pool = list(dict.fromkeys(list(left["conditions"]) + list(right["conditions"])))
    rng.shuffle(pool)
    conditions = sorted(pool[: rng.randint(1, min(3, len(pool)))])
    exit_name = left["exit"] if rng.random() < 0.5 else right["exit"]
    digest = strategy_hash(conditions, exit_name)
    return {
        "conditions": conditions,
        "exit": exit_name,
        "asset": "stock",
        "hash": digest,
        "strategy_id": strategy_id(digest),
        "origin": "cross",
        "parent_id": left.get("strategy_id"),
        "other_parent_id": right.get("strategy_id"),
    }
