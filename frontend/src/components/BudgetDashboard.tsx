import { createChart, LineSeries, type IChartApi, type ISeriesApi, type UTCTimestamp } from "lightweight-charts";
import { useEffect, useRef } from "react";

export interface BurnPoint {
  /** UTC epoch seconds (strictly increasing, built by the parent). */
  time: number;
  /** Cumulative tokens at that turn. */
  value: number;
}

interface BudgetDashboardProps {
  tokensUsed: number;
  tokenBudget: number;
  retries: number;
  maxRetries: number;
  p95: number | null;
  errorCounts: Record<string, number>;
  totalCalls: number;
  burnSeries: BurnPoint[];
}

const ERROR_SERIES = [
  { key: "not_found", label: "not_found", color: "bg-down" },
  { key: "validation_error", label: "validation_error", color: "bg-warn" },
  { key: "rate_limited", label: "rate_limited", color: "bg-info" },
  { key: "error", label: "error", color: "bg-down/60" },
] as const;

function pct(value: number, total: number): number {
  if (total <= 0) return 0;
  return Math.round((value / total) * 1000) / 10;
}

export default function BudgetDashboard({
  tokensUsed,
  tokenBudget,
  retries,
  maxRetries,
  p95,
  errorCounts,
  totalCalls,
  burnSeries,
}: BudgetDashboardProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<"Line"> | null>(null);

  // Chart lifecycle (created once; data is pushed by the effect below).
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = createChart(container, {
      autoSize: true,
      layout: {
        background: { color: "transparent" },
        textColor: "#64748b",
        fontFamily: "ui-monospace, SFMono-Regular, monospace",
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: "#121a25" },
        horzLines: { color: "#121a25" },
      },
      rightPriceScale: { borderColor: "#1b2533", scaleMargins: { top: 0.25, bottom: 0.15 } },
      timeScale: { borderColor: "#1b2533", timeVisible: true, secondsVisible: false },
      handleScale: false,
      handleScroll: false,
    });

    const series = chart.addSeries(LineSeries, {
      color: "#2dd4bf",
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });

    chartRef.current = chart;
    seriesRef.current = series;

    return () => {
      seriesRef.current = null;
      chartRef.current = null;
      chart.remove();
    };
  }, []);

  useEffect(() => {
    const series = seriesRef.current;
    const chart = chartRef.current;
    if (!series || !chart) return;
    series.setData(burnSeries.map((point) => ({ time: point.time as UTCTimestamp, value: point.value })));
    if (burnSeries.length > 0) chart.timeScale().fitContent();
  }, [burnSeries]);

  const budgetPct = tokenBudget > 0 ? Math.min(100, (tokensUsed / tokenBudget) * 100) : 0;
  const budgetTone = budgetPct >= 90 ? "bg-down" : budgetPct >= 70 ? "bg-warn" : "bg-accent";
  const retryPct = maxRetries > 0 ? Math.min(100, (retries / maxRetries) * 100) : 0;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="border-b border-edge px-3 py-2">
        <span className="label-caps">Budget &amp; metrics</span>
      </div>

      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-3 py-3">
        {/* Token budget meter */}
        <section>
          <div className="flex items-baseline justify-between">
            <span className="label-caps">token budget</span>
            <span className="tabular text-[11px] text-muted-bright">
              {tokensUsed.toLocaleString()} / {tokenBudget.toLocaleString()}
            </span>
          </div>
          <div className="mt-1 h-2 w-full border border-edge bg-void">
            <div className={`h-full ${budgetTone} transition-all`} style={{ width: `${budgetPct}%` }} />
          </div>
          <div className="mt-1 flex justify-between text-[10px] text-muted">
            <span>{budgetPct.toFixed(1)}% used</span>
            <span>{(tokenBudget - tokensUsed).toLocaleString()} left</span>
          </div>
        </section>

        {/* Burn-rate chart */}
        <section>
          <div className="mb-1 flex items-baseline justify-between">
            <span className="label-caps">token burn rate</span>
            <span className="text-[10px] text-muted">cumulative / turn</span>
          </div>
          <div className="relative">
            <div ref={containerRef} className="h-[150px] w-full border border-edge-soft bg-void/40" />
            {burnSeries.length === 0 && (
              <p className="pointer-events-none absolute inset-0 flex items-center justify-center text-[11px] text-muted">
                no turns yet
              </p>
            )}
          </div>
        </section>

        {/* Retry + p95 */}
        <section className="grid grid-cols-2 gap-3">
          <div className="panel p-2">
            <div className="label-caps">retries (session)</div>
            <div className="mt-1 flex items-baseline gap-1">
              <span className={`tabular text-xl ${retries > 0 ? "text-warn" : "text-ink"}`}>{retries}</span>
              <span className="text-[10px] text-muted">/ {maxRetries} per turn</span>
            </div>
            <div className="mt-1 h-1 w-full bg-void">
              <div className="h-full bg-warn transition-all" style={{ width: `${retryPct}%` }} />
            </div>
          </div>
          <div className="panel p-2">
            <div className="label-caps">p95 latency</div>
            <div className="mt-1 flex items-baseline gap-1">
              <span className="tabular text-xl text-ink">{p95 === null ? "—" : p95.toFixed(1)}</span>
              <span className="text-[10px] text-muted">ms / last 20</span>
            </div>
            <div className="mt-1 text-[10px] text-muted">{totalCalls} tool calls</div>
          </div>
        </section>

        {/* Error rates */}
        <section>
          <div className="mb-1 flex items-baseline justify-between">
            <span className="label-caps">error rate by type</span>
            <span className="text-[10px] text-muted">{totalCalls} calls</span>
          </div>
          <div className="flex h-3 w-full overflow-hidden border border-edge bg-void">
            {ERROR_SERIES.map((series) => {
              const count = errorCounts[series.key] ?? 0;
              const width = pct(count, Math.max(totalCalls, 1));
              return (
                <div
                  key={series.key}
                  className={series.color}
                  style={{ width: `${width}%` }}
                  title={`${series.label}: ${count}`}
                />
              );
            })}
          </div>
          <ul className="mt-2 space-y-0.5">
            {ERROR_SERIES.map((series) => {
              const count = errorCounts[series.key] ?? 0;
              return (
                <li key={series.key} className="flex items-center gap-2 text-[11px]">
                  <span className={`h-2 w-2 ${series.color}`} />
                  <span className="text-muted-bright">{series.label}</span>
                  <span className="ml-auto tabular text-muted">
                    {count} · {pct(count, Math.max(totalCalls, 1)).toFixed(1)}%
                  </span>
                </li>
              );
            })}
          </ul>
        </section>
      </div>
    </div>
  );
}
