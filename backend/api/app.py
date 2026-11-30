"""Minimal FastAPI for Trend Radar V3.1.8 boards."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from boards_loader import (
    find_sample_root,
    list_board_dates,
    list_dividend_dates,
    load_by_date,
    load_dividend_by_date,
    load_dividend_latest,
    load_latest,
    stock_board_history,
)
import quote_service
import research_reader

app = FastAPI(
    title="趋势分析雷达 V3.1.8 + 红利模块 V3.1.9 API",
    description="观察池 API；Growth 四榜 + 红利三区独立；禁止荐买 / 预测必涨。A+ = 图形质量，不等于今天必买。",
    version="3.1.9",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SAMPLE = find_sample_root()


@app.middleware("http")
async def no_store_boards(request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    if request.url.path.startswith("/api/boards") or request.url.path.startswith("/api/research") or request.url.path == "/api/meta" or request.url.path == "/research" or request.url.path.startswith("/research/strategy/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "ok": True,
        "version": "V3.1.8",
        "modules": {"growth": "V3.1.8", "dividend": "V3.1.9"},
        "sample_root": str(SAMPLE),
        "disclaimer": "观察池；禁止荐买 / 预测必涨",
    }


@app.get("/api/meta")
def meta() -> Dict[str, Any]:
    meta_path = SAMPLE / "market_meta.json"
    market = {}
    if meta_path.is_file():
        market = json.loads(meta_path.read_text(encoding="utf-8"))
    return {
        "version": "V3.1.8",
        "modules": {"growth": "V3.1.8", "dividend": "V3.1.9"},
        "dates": list_board_dates(SAMPLE),
        "dividend_dates": list_dividend_dates(SAMPLE),
        "market_meta": market,
        "boards_rules": {
            "mature_entry": "A+/A + PRIME/CONFIRMED",
            "trend_all": "A+/A/B/C",
            "watch_pool": "B/C + EARLY/BUILDING",
            "extended": "A+/A + EXTENDED",
        },
        "dividend_boards_rules": {
            "quality": "优质红利（趋势观察评级 A+/A，且可持续分红）",
            "opportunity": "当前机会（趋势观察评级至少 A，且红利等级 A+/A）",
            "risk_watch": "风险观察（趋势观察评级 A+/A 中的陷阱/高风险/趋势破坏）",
        },
        "disclaimer": "观察池；A+≠今天必买；禁止荐买 / 预测必涨。红利三区独立于 Growth 四榜。",
    }


@app.get("/api/boards/latest")
def boards_latest() -> Dict[str, Any]:
    try:
        return load_latest(SAMPLE)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/api/boards/dividend/latest")
def dividend_boards_latest() -> Dict[str, Any]:
    try:
        return load_dividend_latest(SAMPLE)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/api/boards/dividend/{date}")
def dividend_boards_date(date: str) -> Dict[str, Any]:
    try:
        return load_dividend_by_date(date, SAMPLE)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/api/boards/stock/{code}/history")
def boards_stock_history(code: str, years: int = 1) -> Dict[str, Any]:
    try:
        return stock_board_history(code, SAMPLE, years=years)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/api/boards/{date}")
def boards_date(date: str) -> Dict[str, Any]:
    try:
        return load_by_date(date, SAMPLE)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


def _quote_call(fn, code: str, **kwargs):
    try:
        return fn(code, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"行情源暂不可用: {type(e).__name__}") from e


@app.get("/api/quotes/{code}/trends")
def quote_trends(code: str, date: Optional[str] = None) -> Dict[str, Any]:
    return _quote_call(quote_service.get_trends, code, trade_date=date)


@app.get("/api/quotes/{code}/klines")
def quote_klines(code: str, period: str = "day", as_of: Optional[str] = None) -> Dict[str, Any]:
    if period not in ("day", "month"):
        raise HTTPException(status_code=400, detail="period 仅支持 day 或 month")
    return _quote_call(quote_service.get_klines, code, period=period, as_of=as_of)


@app.get("/api/quotes/{code}/flow")
def quote_flow(code: str, date: Optional[str] = None) -> Dict[str, Any]:
    return _quote_call(quote_service.get_flow, code, trade_date=date)


@app.get("/api/quotes/{code}/rise-reason")
def quote_rise_reason(code: str, name: str = "", date: Optional[str] = None) -> Dict[str, Any]:
    return _quote_call(quote_service.get_rise_reason, code, name=name, trade_date=date)


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse(url="/research", status_code=302)


@app.get("/research", response_class=HTMLResponse)
def research_page() -> str:
    return Path(__file__).with_name("research_page.html").read_text(encoding="utf-8")


@app.get("/research/strategy/{strategy_id}", response_class=HTMLResponse)
def research_strategy_page(strategy_id: str) -> str:
    if not strategy_id or "/" in strategy_id or strategy_id in {".", ".."}:
        raise HTTPException(status_code=404, detail="策略不存在")
    return Path(__file__).with_name("research_page.html").read_text(encoding="utf-8")


@app.get("/research/assets/echarts.min.js")
def research_echarts() -> FileResponse:
    path = Path(__file__).resolve().parents[2] / "frontend" / "node_modules" / "echarts" / "dist" / "echarts.min.js"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="缺少日K图表组件")
    return FileResponse(path, media_type="application/javascript", headers={"Cache-Control": "public, max-age=86400"})


def _research_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except research_reader.ResearchReadError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


@app.get("/api/research/status")
def research_status() -> Dict[str, Any]:
    return _research_call(research_reader.status_payload)


@app.get("/api/research/runs")
def research_runs() -> Dict[str, Any]:
    return _research_call(research_reader.list_runs)


@app.get("/api/research/runs/{run_id}")
def research_run(run_id: str) -> Dict[str, Any]:
    return _research_call(research_reader.run_detail, run_id)


@app.get("/api/research/runs/{run_id}/grades")
def research_grades(run_id: str, date: Optional[str] = None, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    return _research_call(research_reader.grades, run_id, date, page, page_size)


@app.get("/api/research/runs/{run_id}/orders")
def research_orders(run_id: str, date: Optional[str] = None, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    return _research_call(research_reader.table_section, run_id, "orders", date, page, page_size)


@app.get("/api/research/runs/{run_id}/trades")
def research_trades(run_id: str, date: Optional[str] = None, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    return _research_call(research_reader.table_section, run_id, "trades", date, page, page_size)


@app.get("/api/research/runs/{run_id}/positions")
def research_positions(run_id: str, date: Optional[str] = None, page: int = 1, page_size: int = 50) -> Dict[str, Any]:
    return _research_call(research_reader.table_section, run_id, "daily_positions", date, page, page_size)


@app.get("/api/research/runs/{run_id}/equity")
def research_equity(run_id: str, page: int = 1, page_size: int = 200) -> Dict[str, Any]:
    return _research_call(research_reader.table_section, run_id, "equity", None, page, page_size)


@app.get("/api/research/runs/{run_id}/metrics")
def research_metrics(run_id: str) -> Dict[str, Any]:
    return _research_call(research_reader.metrics, run_id)


def _lab():
    import sys
    root = Path(__file__).resolve().parents[1] / "trend_breakout"
    for path in (root, root / "research_lab"):
        text = str(path)
        if text not in sys.path:
            sys.path.insert(0, text)


@app.get("/api/research/plan")
def research_plan() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.plan import plan_status
    return plan_status()


@app.get("/api/research/overview")
def research_overview() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.executable import overview
    return overview()


@app.get("/api/research/screen")
def research_screen() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.market_store import SCREEN_FILE
    if not SCREEN_FILE.is_file():
        return {"present": False, "rows": [], "message": "还没有选股结果。运行 strategy-lab screen run --date latest。"}
    payload = json.loads(SCREEN_FILE.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {"present": False, "rows": [], "message": "选股文件无法读取。"}


@app.get("/api/research/universe/summary")
def research_universe_summary() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.daily_universe import summary_payload
    return summary_payload()


@app.get("/api/research/optimizer/summary")
def research_optimizer_summary() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.optimizer_lite import summary_payload as lite_summary
    return lite_summary()


@app.get("/api/research/optimizer/strategy/{strategy_id}")
def research_optimizer_strategy(strategy_id: str) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.optimizer_lite import show as lite_show
    payload = lite_show(strategy_id)
    if payload.get("present") is False:
        raise HTTPException(status_code=404, detail=payload.get("reason") or "没有这个策略")
    return payload


@app.get("/api/research/lab/overview")
def research_lab_overview() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import overview_payload as lab_overview
    return lab_overview()


@app.get("/api/research/lab/leaderboard")
def research_lab_leaderboard(board: str = "avg_return", asset: str = "stock", limit: int = 30) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import unified_leaderboards
    return unified_leaderboards(board, asset, limit)


@app.get("/api/research/lab/knowledge")
def research_lab_knowledge() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import knowledge_payload
    return knowledge_payload()


@app.get("/api/research/archive/legacy")
def research_archive_legacy() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import archive_legacy_payload
    return archive_legacy_payload()


@app.get("/api/research/v14/library")
def research_v14_library(sort: str = "avg_return", hold_max: float = 0, min_win: float = 0, min_trades: int = 30, positive: int = 1, grade: str = "any", limit: int = 40) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import library as v14_library
    if sort not in {"annualized", "avg_return", "win_rate", "payoff", "drawdown"}:
        raise HTTPException(status_code=400, detail="排序只接受 annualized、avg_return、win_rate、payoff 或 drawdown")
    if grade not in {"any", "A", "none"}:
        raise HTTPException(status_code=400, detail="评级筛选只接受 any、A 或 none")
    return v14_library(sort, hold_max or None, min_win, min_trades, bool(positive), grade, limit)


@app.get("/api/research/v2/report")
def research_v2_report() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.factory_run import report_payload
    return report_payload()


@app.get("/api/research/v14/summary")
def research_v14_summary() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import summary_payload as v14_summary
    return v14_summary()


@app.get("/api/research/v14/strategy/{strategy_id}")
def research_v14_strategy(strategy_id: str) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import show as v14_show
    payload = v14_show(strategy_id)
    if payload.get("present") is False:
        raise HTTPException(status_code=404, detail=payload.get("reason") or "没有这个策略")
    meta = payload.get("spec") or {}
    from research_lab.lab.strategy_live import rule_hash
    from research_lab.lab.optimizer_lite import EXIT_TEXT
    from research_lab.lab.v14_engine import normalize_conditions, rule_text

    conditions = normalize_conditions(meta.get("conditions") or [])
    payload["strategy_version"] = {
        "strategy_hash": rule_hash(meta),
        "conditions": conditions,
        "exit": meta.get("exit"),
        "buy_rule": rule_text(conditions),
        "sell_rule": EXIT_TEXT.get(meta.get("exit"), meta.get("exit")),
    }
    return payload


@app.get("/api/research/lab/live/config")
def research_live_config() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import live_config_payload
    return live_config_payload()


@app.post("/api/research/lab/live/config")
def research_live_config_set(max_entry_gap_pct: Optional[float] = None) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import set_max_entry_gap_pct
    return set_max_entry_gap_pct(max_entry_gap_pct)


@app.get("/api/research/lab/live/buyable")
def research_live_buyable() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import buyable_rows

    return buyable_rows()


@app.get("/api/research/lab/live/triggered")
def research_live_triggered(ids: str = "") -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import triggered_buy_counts

    wanted = [part.strip() for part in ids.split(",") if part.strip()]
    if len(wanted) > 80:
        raise HTTPException(status_code=400, detail="一次最多查询 80 套策略")
    return {"counts": triggered_buy_counts(wanted)}


@app.get("/api/research/lab/live/prescan")
def research_live_prescan_status() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import prescan_status
    return prescan_status()


@app.post("/api/research/lab/live/prescan")
def research_live_prescan(board: str = "avg_return", limit: int = 40) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import start_leaderboard_prescan
    if limit < 1 or limit > 80:
        raise HTTPException(status_code=400, detail="预扫描数量要在 1 到 80 之间")
    if board not in {"avg_return", "total_profit", "win_rate", "payoff", "short_cycle", "long_cycle", "worst_loss"}:
        raise HTTPException(status_code=400, detail="未知排行榜")
    return start_leaderboard_prescan(board, limit)


@app.get("/api/research/lab/live/poll")
def research_live_poll_status() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.live_intraday import poll_status
    return poll_status()


@app.post("/api/research/lab/live/poll")
def research_live_poll_start() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.live_intraday import start_intraday_poll
    return start_intraday_poll()


@app.get("/api/research/lab/live/{strategy_id}/board")
def research_live_board(strategy_id: str, status: Optional[str] = None) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import board_payload
    payload = board_payload(strategy_id, status=status)
    if not payload.get("present"):
        raise HTTPException(status_code=404, detail=payload.get("reason") or "无法加载实时看板")
    return payload


@app.post("/api/research/lab/live/{strategy_id}/scan")
def research_live_scan(strategy_id: str) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import queue_strategy_scan
    payload = queue_strategy_scan(strategy_id)
    if payload.get("present") is False:
        raise HTTPException(status_code=404, detail=payload.get("reason") or "扫描失败")
    return payload


@app.post("/api/research/lab/live/{strategy_id}/positions")
def research_live_manual_position(
    strategy_id: str,
    symbol: str,
    buy_date: str,
    buy_price: float,
    quantity: int,
    amount: Optional[float] = None,
    note: Optional[str] = None,
    signal_id: Optional[str] = None,
) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.strategy_live import save_manual_position
    payload = save_manual_position(
        strategy_id,
        symbol=symbol,
        buy_date=buy_date,
        buy_price=buy_price,
        quantity=quantity,
        amount=amount,
        note=note,
        signal_id=signal_id,
    )
    if not payload.get("present"):
        raise HTTPException(status_code=404, detail=payload.get("reason") or "保存失败")
    return payload


@app.get("/api/research/v14/chart")
def research_v14_chart(strategy_id: str, symbol: str, buy_date: str) -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import chart as v14_chart
    payload = v14_chart(strategy_id, symbol, buy_date)
    if payload.get("present") is False:
        raise HTTPException(status_code=404, detail=payload.get("reason") or "没有这张图的数据")
    return payload


@app.post("/api/research/v14/search")
def research_v14_search(budget: int = 10000, mode: str = "grid") -> Dict[str, Any]:
    _lab()
    from research_lab.lab.v14_engine import start_stock_search
    if budget < 1 or budget > 20000:
        raise HTTPException(status_code=400, detail="股票搜索预算要在 1 到 20000 之间")
    if mode not in {"grid", "random", "fast"}:
        raise HTTPException(status_code=400, detail="mode 只接受 grid、random 或 fast")
    return start_stock_search(budget, mode)


@app.post("/api/research/optimizer/search")
def research_optimizer_search(budget: int = 100, grade: str = "A_AND_ABOVE") -> Dict[str, Any]:
    _lab()
    from research_lab.lab.optimizer_lite import start_search
    if budget < 1 or budget > 300:
        raise HTTPException(status_code=400, detail="单批数量要在 1 到 300 之间")
    return start_search(budget, grade)


@app.get("/api/research/experiments")
def research_experiments() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.executable import experiment_board
    return experiment_board()


@app.post("/api/research/screen/run")
def research_screen_run() -> Dict[str, Any]:
    _lab()
    from research_lab.lab.executable import screen_run
    payload = screen_run()
    return {
        "present": payload.get("present"),
        "as_of": payload.get("as_of"),
        "candidate_count": payload.get("candidate_count"),
        "message": payload.get("message"),
    }


@app.post("/api/research/experiments/{strategy_id}/run")
def research_experiment_run(strategy_id: str, mode: str = "auto") -> Dict[str, Any]:
    _lab()
    from research_lab.lab.executable import STRATEGIES, run_strategy
    if strategy_id not in STRATEGIES:
        raise HTTPException(status_code=400, detail="只能运行 E01、E13、E14、E15、E16")
    if mode not in {"auto", "exploratory", "screening"}:
        raise HTTPException(status_code=400, detail="模式不合法")
    return run_strategy(strategy_id, mode)


@app.post("/api/run/publish")
def run_publish(as_of: Optional[str] = None) -> Dict[str, Any]:
    """Optional heavy endpoint — disabled by default.

    Set ALLOW_PUBLISH=1 to enable. Requires full kline DB + candidates.
    """
    if os.environ.get("ALLOW_PUBLISH") != "1":
        raise HTTPException(
            status_code=403,
            detail="Disabled. Set ALLOW_PUBLISH=1 and ensure ASHARE_KLINE_ROOT + candidates are configured. Prefer CLI: python -m v3.publish_close_v318",
        )
    # Document-only stub: real publish is heavy and should run via CLI script.
    return {
        "ok": False,
        "message": "Use backend/scripts/run_close_scan.sh or: cd backend/trend_breakout && python -m v3.publish_close_v318",
        "as_of": as_of,
    }


def main() -> None:
    import uvicorn

    host = os.environ.get("API_HOST", "127.0.0.1")
    port = int(os.environ.get("API_PORT", "8765"))
    uvicorn.run("app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
