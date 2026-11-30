import type { Time } from "lightweight-charts"

type ChartPoint = { time: Time; value: number }

const epoch = (timestamp: string) => Math.floor(new Date(timestamp).getTime() / 1000)
const record = (value: unknown): Record<string, unknown> | null => value != null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null

function normalizePoints(points: unknown, valueKey: "close" | "equity"): ChartPoint[] {
  const unique = new Map<number, ChartPoint>()
  if (!Array.isArray(points)) return []
  for (const candidate of points) {
    const point = record(candidate)
    if (!point || typeof point.timestamp !== "string" || typeof point[valueKey] !== "number") continue
    const time = epoch(point.timestamp), itemValue = point[valueKey]
    if (!Number.isFinite(time) || !Number.isFinite(itemValue)) continue
    unique.set(time, { time: time as Time, value: itemValue })
  }
  return [...unique.values()].sort((left, right) => Number(left.time) - Number(right.time))
}

export function prepareChartData(equity: unknown, markets: unknown) {
  const candidates = Array.isArray(markets) ? markets.flatMap((candidate) => {
    const market = record(candidate)
    if (!market || typeof market.instrument_id !== "string" || !market.instrument_id) return []
    const points = normalizePoints(market.series, "close")
    return points.length ? [{ instrument: market.instrument_id, points }] : []
  }) : []
  const normalizedMarkets = candidates.length === 1 ? candidates : candidates.map((market) => {
    const base = market.points[0].value || 1
    return { ...market, points: market.points.map((point) => ({ ...point, value: point.value / base * 100 })) }
  })
  return { equity: normalizePoints(equity, "equity"), markets: normalizedMarkets }
}
