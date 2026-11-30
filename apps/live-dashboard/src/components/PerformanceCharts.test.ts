// @vitest-environment jsdom
import { describe, expect, it } from "vitest"
import { chartOptions } from "./PerformanceCharts"
import { prepareChartData } from "./chartData"

describe("performance chart interaction", () => {
  it("keeps plot dragging as pan while disabling axis-drag scaling", () => {
    const container = document.createElement("div")
    Object.defineProperties(container, { clientWidth: { value: 800 }, clientHeight: { value: 320 } })
    const options = chartOptions(container)
    expect(options.handleScroll.pressedMouseMove).toBe(true)
    expect(options.handleScale.axisPressedMouseMove).toBe(false)
    expect(options.handleScale.mouseWheel).toBe(true)
  })

  it("sorts, filters, and deduplicates unsafe API points before rendering", () => {
    const data = prepareChartData(
      [
        { timestamp: "2026-01-02T00:00:00Z", equity: 102 },
        { timestamp: "invalid", equity: 999 },
        { timestamp: "2026-01-01T00:00:00.100Z", equity: 100 },
        { timestamp: "2026-01-01T00:00:00.900Z", equity: 101 },
        { timestamp: "2026-01-03T00:00:00Z", equity: Number.NaN },
        null,
      ],
      [{ instrument_id: "BTCUSDT-PERP.BINANCE", series: [
        { timestamp: "2026-01-02T00:00:00Z", close: 20 },
        { timestamp: "2026-01-01T00:00:00Z", close: 10 },
        { timestamp: "bad", close: 30 },
      ] }],
    )
    expect(data.equity.map((point) => point.value)).toEqual([101, 102])
    expect(data.markets[0].points.map((point) => point.value)).toEqual([10, 20])
    expect(Number(data.equity[0].time)).toBeLessThan(Number(data.equity[1].time))
  })
})
