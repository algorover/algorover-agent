import type { MarketplaceStrategy, Metrics, PublisherBacktest, Run } from "./types"

export function annualizedReturn(total?: number, start?: string, end?: string) {
  const years = start && end ? (new Date(end).getTime() - new Date(start).getTime()) / (365.2425 * 86_400_000) : 0
  const growth = total == null ? NaN : 1 + total / 100
  return years > 0 && Number.isFinite(growth) ? growth <= 0 ? -100 : 100 * (growth ** (1 / years) - 1) : undefined
}

export function runMetrics(run?: Run): Metrics {
  const annualized = run?.metrics?.annualized_return_pct ?? annualizedReturn(run?.metrics?.return_pct, run?.period?.start, run?.period?.end)
  const metrics = run?.metrics ?? {}
  // In old files realized_pnl is really the equity change; it is shown only as total P&L, and the unknown breakdown is not filled with zeros.
  const current = metrics.pnl_schema_version === 2
  return {
    ...metrics,
    total_pnl: current ? metrics.total_pnl : (metrics.total_pnl ?? metrics.realized_pnl),
    realized_pnl: current ? metrics.realized_pnl : undefined,
    unrealized_pnl: current ? metrics.unrealized_pnl : undefined,
    return_pct: annualized,
    annualized_return_pct: annualized,
  }
}

export function marketplaceMetrics(strategy: MarketplaceStrategy): Metrics {
  return {
    annualized_return_pct:
      strategy.annualized_return_pct ?? annualizedReturn(strategy.return_pct, strategy.backtest_start, strategy.backtest_end),
    max_drawdown_pct: strategy.max_drawdown_pct,
    sharpe: strategy.sharpe,
  }
}

export function marketplacePublisherBacktest(strategy: MarketplaceStrategy): PublisherBacktest {
  return {
    period:
      strategy.backtest_start && strategy.backtest_end
        ? { start: strategy.backtest_start, end: strategy.backtest_end }
        : undefined,
    metrics: marketplaceMetrics(strategy),
  }
}

// Interpolate the model's rolling percentile cuts; extend the last slope to a maximum of 100.
export function estimatedPercentile(q50: number, cuts: number[]): number | null {
  if (!Number.isFinite(q50) || q50 < 0 || !Array.isArray(cuts) || cuts.length !== 3 ||
    !cuts.every((cut, i) => Number.isFinite(cut) && cut > (i ? cuts[i - 1] : 0))) return null
  const [p25, p75, p95] = cuts
  if (q50 < p25) return 25 * (q50 / p25)
  if (q50 < p75) return 25 + 50 * ((q50 - p25) / (p75 - p25))
  return Math.min(100, 75 + 20 * ((q50 - p75) / (p95 - p75)))
}
