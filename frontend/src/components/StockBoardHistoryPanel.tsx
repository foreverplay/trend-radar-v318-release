import { useEffect, useMemo, useState } from "react";
import { fetchKlines, fetchStockBoardHistory } from "../api";
import type { KlineBar, StockBoardHistory } from "../types";
import { zhCell } from "../zhLabels";
import { BarDetailPanel, KlineChart } from "./QuoteCharts";
import {
  MA_DEFAULT,
  MA_LINES,
  parseMaPeriods,
  toggleMaPeriod,
} from "../../../../market-data-hub/web/quoteCharts.ts";
import { klineBarDetail } from "../../../../market-data-hub/web/barDetail.ts";
import CopyCodeButton, { normalizeStockCode } from "./CopyCodeButton";

export default function StockBoardHistoryPanel({
  code,
  nameHint = "",
  asOf,
  onClose,
  onPickBoardDate,
}: {
  code: string;
  nameHint?: string;
  asOf: string;
  onClose: () => void;
  onPickBoardDate?: (date: string) => void;
}) {
  const pure = normalizeStockCode(code) || code;
  const [years, setYears] = useState(1);
  const [history, setHistory] = useState<StockBoardHistory | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [period, setPeriod] = useState<"day" | "month">("day");
  const [maOn, setMaOn] = useState(MA_DEFAULT);
  const [bars, setBars] = useState<KlineBar[]>([]);
  const [chartLoading, setChartLoading] = useState(true);
  const [picked, setPicked] = useState("");
  const [focusDate, setFocusDate] = useState("");

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setErr(null);
    fetchStockBoardHistory(pure, years)
      .then((payload) => {
        if (!alive) return;
        setHistory(payload);
        const first = payload.appearances[0]?.date || "";
        setFocusDate(first);
        if (first) setPicked(first);
      })
      .catch((e) => {
        if (!alive) return;
        setErr(String(e.message || e));
        setHistory(null);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [pure, years]);

  useEffect(() => {
    let alive = true;
    setChartLoading(true);
    const day = asOf || focusDate || history?.appearances[0]?.date || "";
    if (!day) {
      setBars([]);
      setChartLoading(false);
      return () => {
        alive = false;
      };
    }
    fetchKlines(pure, period, day)
      .then((payload) => {
        if (!alive) return;
        setBars(payload.available ? payload.bars || [] : []);
      })
      .catch(() => {
        if (!alive) return;
        setBars([]);
      })
      .finally(() => {
        if (alive) setChartLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [pure, period, asOf, focusDate, history]);

  const selectedTime = picked || focusDate;
  const pickedIndex = selectedTime ? bars.findIndex((bar) => bar.time === selectedTime) : -1;
  const detail = useMemo(
    () => (pickedIndex >= 0 ? klineBarDetail(bars, pickedIndex, period) : null),
    [bars, pickedIndex, period],
  );
  const titleName = history?.name || nameHint || pure;

  return (
    <section className="stock-history">
      <div className="stock-history-head">
        <div>
          <p className="kicker">历史进榜</p>
          <h2>
            {titleName} {pure}
            <CopyCodeButton code={pure} />
          </h2>
          <label className="history-years">
            扫描区间
            <select
              value={years}
              onChange={(e) => setYears(Number(e.target.value))}
            >
              <option value={1}>近 1 年</option>
              <option value={2}>近 2 年</option>
              <option value={3}>近 3 年</option>
              <option value={5}>近 5 年</option>
              <option value={0}>本地全部可得</option>
            </select>
          </label>
          <p className="muted">
            {loading
              ? "正在扫描本地历史榜单…"
              : history
                ? `请求${years > 0 ? `近 ${years} 年` : "全部可得"}（${history.request_start || "—"} 至 ${history.request_end || "—"}）。本地有榜文件 ${history.dates_available ?? "—"} 个交易日，本窗口扫描 ${history.dates_scanned} 天，命中 ${history.hit_count} 天。本地覆盖 ${history.available_start || "—"} 至 ${history.available_end || "—"}。${history.note || ""}`
                : err || "没有结果"}
          </p>
        </div>
        <button type="button" className="ghost" onClick={onClose}>
          返回榜单
        </button>
      </div>

      <div className="stock-history-grid">
        <aside className="stock-history-dates">
          <p className="kicker">进入趋势榜的日期</p>
          {loading ? (
            <p className="muted">读取中…</p>
          ) : !history?.appearances.length ? (
            <p className="muted">本地历史榜单里没有找到这只股票。</p>
          ) : (
            <ul>
              {history.appearances.map((item) => {
                const active = item.date === focusDate;
                return (
                  <li key={item.date}>
                    <button
                      type="button"
                      className={active ? "on" : ""}
                      onClick={() => {
                        setFocusDate(item.date);
                        setPicked(item.date);
                        onPickBoardDate?.(item.date);
                      }}
                    >
                      <strong>{item.date}</strong>
                      <span>
                        {item.boards
                          .map((board) => {
                            const grade = board.trend_grade ? ` ${board.trend_grade}` : "";
                            return `${board.board_label}${grade}`;
                          })
                          .join(" · ")}
                      </span>
                      <span className="muted">
                        {item.boards
                          .map((board) => {
                            const bits = [
                              board.stage ? zhCell("stage", board.stage) : "",
                              board.entry_status ? zhCell("entry_status", board.entry_status) : "",
                              board.maturity ? zhCell("maturity", board.maturity) : "",
                            ].filter(Boolean);
                            return bits.join(" / ");
                          })
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </aside>

        <article className="quote-pane stock-history-chart">
          <div className="quote-pane-head">
            <p className="kicker">{period === "day" ? "日K" : "月K"}</p>
            <div className="quote-tabs">
              <button type="button" className={period === "day" ? "on" : ""} onClick={() => setPeriod("day")}>
                日K
              </button>
              <button type="button" className={period === "month" ? "on" : ""} onClick={() => setPeriod("month")}>
                月K
              </button>
            </div>
          </div>
          <div className="quote-tabs ma-tabs">
            {MA_LINES.map((item) => {
              const on = parseMaPeriods(maOn).includes(item.period);
              return (
                <button
                  key={item.period}
                  type="button"
                  className={on ? "ma-on" : ""}
                  style={on ? { color: item.color } : undefined}
                  onClick={() => setMaOn((current) => toggleMaPeriod(current, item.period))}
                >
                  <i style={{ background: item.color, opacity: on ? 1 : 0.35 }} />
                  MA{item.period}
                </button>
              );
            })}
          </div>
          {bars.length ? (
            <KlineChart
              bars={bars}
              period={period}
              maKey={maOn}
              selectedTime={selectedTime}
              layout="full"
              onPick={setPicked}
            />
          ) : (
            <p className="chart-empty">{chartLoading ? "正在读取日K…" : "暂无日K"}</p>
          )}
          {detail ? (
            <BarDetailPanel detail={detail} onClose={() => setPicked("")} />
          ) : bars.length ? (
            <p className="bar-detail-hint">点击任一根 K 线查看该{period === "day" ? "日" : "月"}详情；左侧日期会标到对应 K 线。</p>
          ) : null}
        </article>
      </div>
    </section>
  );
}
