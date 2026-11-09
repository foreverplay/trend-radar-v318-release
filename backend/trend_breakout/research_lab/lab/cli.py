"""strategy-lab 命令。正式结果不会在数据门关上时被编出来。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..data.providers import provider_report
from .catalog import EXPERIMENTS, SUITE_V1
from .coverage import coverage_report
from .factory_data import inspect_store
from .factory_fill import fill_reference
from .market_store import cache_missing_stocks, sync_market
from .daily_universe import build_verified_sample, compare_universe, search_dynamic, show_universe
from .data_checks import DataValidator
from .executable import overview, run_strategy, run_suite, screen_run
from .historical_trend import UniverseError
from .leaderboard import boards, compare
from .paths import EXPERIMENTS_DIR, REGISTRY_FILE, RESULTS_DIR
from .plan import plan_status
from .registry import Registry
from .reports import render_report
from .runner import resolve_spec, run_batch, run_experiment
from .suggest import propose
from .walk_forward import split_walk_forward


def _registry(value: str | None) -> Registry:
    registry = Registry(Path(value) if value else REGISTRY_FILE)
    registry.initialize()
    return registry


def _results(value: str | None) -> Path:
    path = Path(value) if value else RESULTS_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _print(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _export_specs(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for spec in EXPERIMENTS.values():
        (directory / f"{spec['experiment_id']}.json").write_text(
            json.dumps(spec, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    (directory / "suite_v1.json").write_text(json.dumps(list(SUITE_V1), ensure_ascii=False, indent=2), encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="strategy-lab")
    parser.add_argument("--registry")
    parser.add_argument("--results")
    commands = parser.add_subparsers(dest="command", required=True)

    data = commands.add_parser("data")
    data_action = data.add_subparsers(dest="action", required=True)
    data_action.add_parser("validate")
    data_action.add_parser("coverage")
    data_action.add_parser("providers")
    data_action.add_parser("doctor")
    data_action.add_parser("factory")
    data_action.add_parser("factory-fill")
    cache_stocks = data_action.add_parser("cache-stocks")
    cache_stocks.add_argument("--limit", type=int)
    sync = data_action.add_parser("sync")
    sync.add_argument("--no-etf", action="store_true")

    experiment = commands.add_parser("experiment")
    experiment_action = experiment.add_subparsers(dest="action", required=True)
    experiment_action.add_parser("init")
    run = experiment_action.add_parser("run")
    run.add_argument("--id", required=True)
    run.add_argument("--sqlite")
    run.add_argument("--mode", choices=("exploratory", "auto", "screening"))
    batch = experiment_action.add_parser("batch")
    batch.add_argument("--suite", default="v1")
    batch.add_argument("--mode", choices=("exploratory", "auto", "screening"))
    show = experiment_action.add_parser("show")
    show.add_argument("--run-id", required=True)

    report = commands.add_parser("report")
    report.add_argument("--run-id")
    report.add_argument("--latest", action="store_true")
    screen = commands.add_parser("screen")
    screen_action = screen.add_subparsers(dest="action", required=True)
    screen_run_cmd = screen_action.add_parser("run")
    screen_run_cmd.add_argument("--date", default="latest")
    screen_show = screen_action.add_parser("show")
    screen_show.add_argument("--strategy", default="trend")
    commands.add_parser("leaderboard")
    validation = commands.add_parser("validation")
    validation_action = validation.add_subparsers(dest="action", required=True)
    validation_run = validation_action.add_parser("run")
    validation_run.add_argument("--strategy", required=True)
    compare_command = commands.add_parser("compare")
    compare_command.add_argument("--strategies", required=True)
    research = commands.add_parser("research")
    research_action = research.add_subparsers(dest="action", required=True)
    suggest = research_action.add_parser("suggest")
    suggest.add_argument("--run-id")
    commands.add_parser("plan")
    universe = commands.add_parser("universe")
    universe_action = universe.add_subparsers(dest="action", required=True)
    universe_build = universe_action.add_parser("build")
    universe_build.add_argument("--start", required=True)
    universe_build.add_argument("--end", required=True)
    universe_build.add_argument("--min-grade", default="A")
    universe_show = universe_action.add_parser("show")
    universe_show.add_argument("--date", required=True)
    universe_show.add_argument("--min-grade", default="A")
    universe_compare = universe_action.add_parser("compare")
    universe_compare.add_argument("--start", required=True)
    universe_compare.add_argument("--end", required=True)
    universe_compare.add_argument("--min-grade", default="A")
    optimizer = commands.add_parser("optimizer")
    optimizer_action = optimizer.add_subparsers(dest="action", required=True)
    optimizer_search = optimizer_action.add_parser("search")
    optimizer_search.add_argument("--universe", default=None)
    optimizer_search.add_argument("--start", default=None)
    optimizer_search.add_argument("--end", default=None)
    optimizer_search.add_argument("--budget", type=int, default=None)
    optimizer_search.add_argument("--grade", default=None)
    optimizer_search.add_argument("--asset", default=None)
    optimizer_search.add_argument("--mode", default=None)
    optimizer_search.add_argument("--scope", default=None)
    optimizer_search.add_argument("--baseline-budget", type=int, default=None)
    optimizer_search.add_argument("--budget-per-asset", type=int, default=None)
    optimizer_action.add_parser("coverage")
    optimizer_action.add_parser("audit")
    optimizer_action.add_parser("walk-forward")
    optimizer_evolve = optimizer_action.add_parser("evolve")
    optimizer_evolve.add_argument("--generations", type=int, default=1)
    optimizer_evolve.add_argument("--population", type=int, default=100)
    optimizer_reverse = optimizer_action.add_parser("reverse-mine")
    optimizer_reverse.add_argument("--targets", default="5,10,20,30")
    optimizer_reverse.add_argument("--holding-periods", default="5,10,20,40,60,120")
    optimizer_action.add_parser("cache-etf")
    optimizer_etf = optimizer_action.add_parser("etf-show")
    optimizer_etf.add_argument("--symbol", required=True)
    optimizer_trade = optimizer_action.add_parser("trade-report")
    optimizer_trade.add_argument("--strategy-id", required=True)
    optimizer_board = optimizer_action.add_parser("leaderboard")
    optimizer_board.add_argument("--metric", default="avg_net_return")
    optimizer_board.add_argument("--asset", default=None)
    optimizer_show = optimizer_action.add_parser("show")
    optimizer_show.add_argument("--strategy-id", required=True)
    optimizer_validate = optimizer_action.add_parser("validate")
    optimizer_validate.add_argument("--strategy-id", required=True)

    factory = commands.add_parser("factory")
    factory_action = factory.add_subparsers(dest="action", required=True)
    factory_run_cmd = factory_action.add_parser("run")
    factory_run_cmd.add_argument("--budget", type=int, default=10000)
    factory_run_cmd.add_argument("--limit-symbols", type=int)
    factory_action.add_parser("report")
    factory_action.add_parser("pause")
    factory_backup = factory_action.add_parser("backup")
    factory_backup.add_argument("--to", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "factory":
        from .factory_run import report_payload, run_job
        from .factory_store import PAUSE_FILE, backup
        if args.action == "run":
            payload = run_job(args.budget, symbol_limit=args.limit_symbols)
            _print({"status": payload.get("status") or payload.get("message"), "done": payload.get("done"), "failed": payload.get("failed"), "experiments": payload.get("experiments"), "message": payload.get("message")})
            return 0 if payload.get("status") != "BLOCKED_DATA" else 2
        if args.action == "pause":
            PAUSE_FILE.parent.mkdir(parents=True, exist_ok=True)
            PAUSE_FILE.write_text("pause\n", encoding="utf-8")
            _print({"status": "paused"})
            return 0
        if args.action == "backup":
            _print({"backup": backup(Path(args.to))})
            return 0
        _print(report_payload())
        return 0
    if args.command == "plan":
        _print(plan_status())
        return 0
    if args.command == "data" and args.action == "coverage":
        report = coverage_report()
        _print({"formal_allowed": report["formal_allowed"], "data_version": report["data_version"], "reasons": report["reasons"]})
        return 0
    if args.command == "data" and args.action in {"providers", "doctor"}:
        payload = provider_report()
        from .paths import RESULTS_DIR as results_dir
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / "provider_status.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        _print(payload)
        return 0
    if args.command == "data" and args.action == "factory":
        payload = inspect_store()
        out = RESULTS_DIR / "v2"
        out.mkdir(parents=True, exist_ok=True)
        (out / "data_quality.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        _print({"formal_status": payload.get("formal_status"), "stock_grade": payload.get("stock_grade"), "etf_grade": payload.get("etf_grade"), "stock_symbols": payload.get("stock_symbols"), "etf_symbols": payload.get("etf_symbols"), "blocker_count": len(payload.get("blockers") or [])})
        return 0 if payload.get("present") else 2
    if args.command == "data" and args.action == "factory-fill":
        payload = fill_reference()
        _print(payload)
        return 0 if payload.get("listings") else 2
    if args.command == "data" and args.action == "cache-stocks":
        payload = cache_missing_stocks(args.limit)
        _print({key: payload.get(key) for key in ("present", "added", "factors", "failed", "reason", "note")})
        return 0 if payload.get("added") or payload.get("factors") else 2
    if args.command == "data" and args.action == "sync":
        payload = sync_market(fetch_etf=not args.no_etf)
        _print({
            "accepted": len(payload["accepted"]),
            "rejected": len(payload["rejected"]),
            "etf_errors": payload["etf_errors"],
            "formal_allowed": False,
            "note": payload["note"],
        })
        return 0 if payload["accepted"] else 2
    if args.command == "universe" and args.action == "build":
        payload = build_verified_sample(args.start, args.end, args.min_grade)
        _print(payload)
        return 0 if payload.get("present") else 2
    if args.command == "universe" and args.action == "show":
        payload = show_universe(args.date, args.min_grade)
        _print(payload)
        return 0 if payload.get("present") else 2
    if args.command == "universe" and args.action == "compare":
        payload = compare_universe(args.start, args.end, args.min_grade)
        _print(payload)
        return 0 if payload.get("present") else 2
    if args.command == "optimizer":
        from .optimizer_lite import coverage as lite_coverage
        from .optimizer_lite import leaderboard as lite_leaderboard
        from .optimizer_lite import search as lite_search
        from .optimizer_lite import show as lite_show
        from .optimizer_lite import validate as lite_validate
        if args.action == "coverage":
            _print(lite_coverage())
            return 0
        if args.action == "audit":
            from .v14_engine import audit_strategy
            payload = audit_strategy()
            _print(payload)
            return 0 if payload.get("present") and payload.get("problem_count") == 0 and payload.get("recomputed_matches") else 2
        if args.action == "walk-forward":
            from .v14_engine import walk_forward_report
            _print(walk_forward_report())
            return 0
        if args.action == "cache-etf":
            from .market_store import cache_missing_etfs
            payload = cache_missing_etfs()
            _print({key: payload.get(key) for key in ("present", "reason", "listed", "already_cached", "missing", "added", "failed", "note")})
            return 0 if payload.get("added") or payload.get("missing") == 0 else 2
        if args.action == "etf-show":
            from .v14_engine import etf_show
            payload = etf_show(args.symbol)
            _print(payload)
            return 0 if payload.get("present") else 2
        if args.action == "trade-report":
            from .v14_engine import show as v14_show
            payload = v14_show(args.strategy_id) if str(args.strategy_id).startswith("V") else lite_show(args.strategy_id)
            _print({"present": payload.get("present"), "strategy_id": payload.get("strategy_id"), "rules": payload.get("rules"), "metrics": payload.get("metrics") or payload.get("recomputed"), "trades": payload.get("trades")})
            return 0 if payload.get("present") else 2
        if args.action == "reverse-mine":
            from .v14_engine import reverse_mine
            thresholds = [int(item) / 100.0 for item in str(args.targets).split(",") if item]
            holds = [int(item) for item in str(args.holding_periods).split(",") if item]
            payload = reverse_mine(thresholds, holds)
            _print({"added": payload.get("added"), "high_samples": payload.get("high_samples"), "features": payload.get("features"), "champion": payload.get("champion"), "oos": payload.get("oos")})
            return 0 if payload.get("present") else 2
        if args.action == "evolve":
            from .v14_engine import evolve
            payload = evolve(args.population, args.generations)
            stock = payload.get("stock") or {}
            _print({"added": payload.get("added"), "status": payload.get("status"), "reason": payload.get("reason"), "champion": stock.get("champion"), "oos": stock.get("oos")})
            return 0 if payload.get("added") else 2
        if args.action == "search" and args.asset:
            from .v14_engine import search_etf, search_stock
            if args.asset == "etf":
                payload = search_etf(args.baseline_budget or 120, args.budget_per_asset or 0)
                _print({"covered": payload.get("covered_symbols"), "note": payload.get("universe_note"), "rows": [{key: row.get(key) for key in ("symbol", "name", "stored", "added", "champion")} for row in payload.get("rows") or []]})
                return 0 if payload.get("present") else 2
            if args.asset == "stock":
                payload = search_stock(args.budget or 10000, args.mode or "grid")
                stock = payload.get("stock") or {}
                _print({"added": payload.get("added"), "status": payload.get("status"), "reason": payload.get("reason"), "stored": stock.get("stored"), "champion": stock.get("champion"), "oos": stock.get("oos")})
                return 0 if payload.get("added") else 2
            if args.asset == "all":
                etf_payload = search_etf(args.baseline_budget or 120, args.budget_per_asset or 300)
                stock_payload = search_stock(args.budget or 10000, args.mode or "grid")
                _print({"etf_note": etf_payload.get("universe_note"), "stock_added": stock_payload.get("added"), "stock_champion": (stock_payload.get("stock") or {}).get("champion")})
                return 0
            _print({"status": "blocked", "reason": "asset 只接受 stock、etf、all"})
            return 2
        if args.action == "leaderboard" and args.asset:
            from .v14_engine import leaderboard as v14_board
            payload = v14_board(args.asset, args.metric)
            _print(payload)
            return 0 if payload.get("status") in {"OK", "NO_QUALIFIED_STRATEGY"} else 2
        if args.action == "leaderboard":
            payload = lite_leaderboard(args.metric)
            _print(payload)
            return 0 if payload.get("status") in {"OK", "NO_QUALIFIED_STRATEGY"} else 2
        if args.action == "show":
            if str(args.strategy_id).startswith("V"):
                from .v14_engine import show as v14_show
                payload = v14_show(args.strategy_id)
                payload.pop("trades", None)
            else:
                payload = lite_show(args.strategy_id)
            _print(payload)
            return 0 if payload.get("present") else 2
        if args.action == "validate":
            payload = lite_validate(args.strategy_id)
            _print(payload)
            return 0 if payload.get("strategy_id") else 2
        if args.budget is not None or args.grade:
            payload = lite_search(args.budget or 100, args.grade or "A_AND_ABOVE", args.start or "2024-01-02", args.end or "2026-11-03")
            _print({
                "added": payload.get("added"),
                "status": payload.get("status"),
                "reason": payload.get("reason"),
                "message": payload.get("message"),
                "counts": payload.get("counts"),
                "answers": payload.get("answers"),
                "labels": payload.get("labels"),
            })
            return 0 if payload.get("added") is not None and payload.get("status") != "blocked" else 2
        if not args.universe or not args.start or not args.end:
            _print({"status": "blocked", "reason": "组合账户搜索需要 --universe --start --end。独立交易搜索使用 --budget。"})
            return 2
        try:
            payload = search_dynamic(args.start, args.end, args.universe, _results(args.results))
        except UniverseError as exc:
            _print({"run_status": "blocked", "reason": str(exc)})
            return 2
        _print({key: value for key, value in payload.items() if key != "runs"})
        _print({"runs": payload.get("runs")})
        return 0 if payload.get("completed") else 2
    if args.command == "data" and args.action == "validate":
        report = coverage_report()
        _print({"ok": False, "formal_allowed": report["formal_allowed"], "reasons": report["reasons"], "validator": DataValidator.__name__})
        return 2
    registry = _registry(args.registry)
    results = _results(args.results)
    if args.command == "experiment" and args.action == "init":
        registry.ensure_suite()
        spec_dir = Path(args.registry).parent / "specs" if args.registry else EXPERIMENTS_DIR / "specs"
        _export_specs(spec_dir)
        _print({"registered": registry.list_experiment_ids(), "spec_count": len(list(spec_dir.glob('E*.json')))})
        return 0
    if args.command == "experiment" and args.action == "run":
        if args.mode:
            outcome = run_strategy(args.id, args.mode, results)
            _print(outcome)
            return 0 if outcome["run_status"] == "completed" else 2
        outcome = run_experiment(args.id, registry, results, sqlite_path=Path(args.sqlite) if args.sqlite else None)
        _print(outcome)
        return 0 if outcome["run_status"] == "completed" else 2
    if args.command == "experiment" and args.action == "batch":
        if args.suite == "v1.1" or args.mode:
            summary = run_suite(args.mode or "auto", results)
            _print(summary)
            if summary["failed"]:
                return 1
            return 0 if summary["completed"] else 2
        outcomes = run_batch(registry, results, args.suite)
        _print({"count": len(outcomes), "runs": outcomes})
        return 0 if outcomes and all(item["run_status"] == "completed" for item in outcomes) else 2
    if args.command == "experiment" and args.action == "show":
        run = registry.get_run(args.run_id)
        if run is None:
            _print({"found": False})
            return 2
        _print({"run": run, "metrics": registry.get_metrics(args.run_id)})
        return 0
    if args.command == "screen":
        payload = screen_run()
        if args.action == "run":
            _print({"present": payload.get("present"), "as_of": payload.get("as_of"), "candidate_count": payload.get("candidate_count"), "message": payload.get("message")})
            return 0 if payload.get("present") else 2
        rows = payload.get("rows") or []
        if args.strategy == "E13":
            rows = [item for item in rows if "E13" in item.get("strategies", [])]
        elif args.strategy in {"E01", "E14", "E16"}:
            rows = [item for item in rows if args.strategy in item.get("strategies", [])]
        elif args.strategy == "dividend":
            rows = payload.get("dividend_etf") or []
        _print({"strategy": args.strategy, "count": len(rows), "rows": rows[:30], "message": payload.get("message")})
        return 0 if payload.get("present") else 2
    if args.command == "report" and args.latest:
        board = overview(results)
        _print(board.get("last_backtest") or {"present": False, "message": "还没有完成的 V1.1 回测"})
        return 0 if board.get("last_backtest") else 2
    if args.command == "report":
        if not args.run_id:
            _print({"found": False, "message": "需要 --run-id 或 --latest"})
            return 2
        run = registry.get_run(args.run_id)
        if run is None:
            _print({"found": False})
            return 2
        spec = resolve_spec(run["experiment_id"], registry)
        text = render_report(spec, registry.get_metrics(args.run_id), run.get("error_message"))
        target = results / run["run_id"] / "report.md"
        if target.parent.exists():
            target.write_text(text, encoding="utf-8")
        _print({"run_id": args.run_id, "report": text})
        return 0
    if args.command == "leaderboard":
        rows = []
        for run in registry.list_runs():
            metrics = registry.get_metrics(run["run_id"]) or {}
            rows.append({"candidate": metrics.get("candidate") is True, "run_id": run["run_id"]})
        _print(boards(rows))
        return 0
    if args.command == "validation":
        _print({"strategy": args.strategy, **split_walk_forward([])})
        return 2
    if args.command == "compare":
        _print(compare([{"experiment_id": item, "candidate": False} for item in args.strategies.split(",") if item]))
        return 2
    if args.command == "research":
        run_id = args.run_id
        if not run_id:
            runs = [item for item in registry.list_runs() if item["run_status"] != "blocked"]
            if not runs:
                _print({"created": False, "reason": "没有已评估的失败实验，不能编造下一条假设"})
                return 0
            run_id = runs[-1]["run_id"]
        _print(propose(registry, run_id))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
