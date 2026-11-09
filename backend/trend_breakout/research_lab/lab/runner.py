"""运行实验。数据或规则未通过时只留下阻断记录。"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .catalog import EXPERIMENTS, SUITE_V1, engine_overlay
from .coverage import coverage_report
from .paths import CODE_FILES
from .registry import Registry
from .reports import render_report

_SEQUENCE = 0


def new_run_id(experiment_id: str) -> str:
    global _SEQUENCE
    _SEQUENCE += 1
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"{experiment_id}_{stamp}_{_SEQUENCE}"


def code_version() -> str:
    digest = hashlib.sha256()
    for path in CODE_FILES:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def config_hash(payload: Dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def resolve_spec(experiment_id: str, registry: Registry) -> Dict[str, Any]:
    if experiment_id in EXPERIMENTS:
        return copy.deepcopy(EXPERIMENTS[experiment_id])
    row = registry.get_experiment(experiment_id)
    if row is None:
        raise KeyError(experiment_id)
    return json.loads(row["experiment_config"])


def _write(results: Path, run_id: str, manifest: Dict[str, Any], report: str) -> Path:
    directory = results / run_id
    if directory.exists():
        raise RuntimeError(f"结果目录已存在，拒绝覆盖: {run_id}")
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (directory / "report.md").write_text(report, encoding="utf-8")
    return directory


def _record(registry: Registry, results: Path, spec: Dict[str, Any], report_data: Dict[str, Any], reason: str) -> Dict[str, Any]:
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    run_id = new_run_id(spec["experiment_id"])
    manifest = {
        "run_id": run_id,
        "status": "blocked",
        "reason": reason,
        "mode": "formal",
        "result_class": "blocked_not_a_return",
        "evidence_class": "not_strategy_evidence",
        "experiment_id": spec["experiment_id"],
        "config_hash": config_hash({"spec": spec, "overlay": engine_overlay(spec)}),
        "code_hash": code_version(),
        "data_version": report_data.get("data_version") or "unversioned",
        "started_at": started,
        "finished_at": started,
        "network": "disabled",
        "metrics": None,
    }
    _write(results, run_id, manifest, render_report(spec, None, reason))
    registry.insert_run({
        "run_id": run_id,
        "experiment_id": spec["experiment_id"],
        "code_version": manifest["code_hash"],
        "config_hash": manifest["config_hash"],
        "data_version": manifest["data_version"],
        "started_at": started,
        "finished_at": started,
        "run_status": "blocked",
        "error_message": reason,
        "result_class": "blocked_not_a_return",
    })
    return {"run_id": run_id, "run_status": "blocked", "error_message": reason, "experiment_id": spec["experiment_id"]}


def run_experiment(
    experiment_id: str,
    registry: Registry,
    results: Path,
    coverage: Optional[Dict[str, Any]] = None,
    sqlite_path: Optional[Path] = None,
) -> Dict[str, Any]:
    registry.ensure_suite()
    spec = resolve_spec(experiment_id, registry)
    if spec.get("delta") == "pending" or ("pending_condition" in spec and spec.get("pending_condition") is None):
        return _record(registry, results, spec, coverage or {"data_version": "unversioned"}, "新假设还没有填入单一新增条件，拒绝运行")
    report = coverage if coverage is not None else coverage_report()
    if not report.get("formal_allowed"):
        reason = "；".join(report.get("reasons") or ["正式回测条件不足"])
        return _record(registry, results, spec, report, reason)
    if sqlite_path is None:
        return _record(registry, results, spec, report, "没有显式行情库路径，拒绝猜测文件")
    from execution_loop import inspect_database

    inspected = inspect_database(Path(sqlite_path))
    if not inspected.get("execution_table"):
        return _record(registry, results, spec, report, str(inspected.get("execution_block") or "行情口径未证明"))
    return _record(registry, results, spec, report, "行情口径虽已入选，正式模式的佣金、涨跌幅和申报单位仍未核验，拒绝在这里临时成交")


def run_batch(registry: Registry, results: Path, suite: str = "v1") -> List[Dict[str, Any]]:
    if suite != "v1":
        raise KeyError(suite)
    return [run_experiment(experiment_id, registry, results) for experiment_id in SUITE_V1]
