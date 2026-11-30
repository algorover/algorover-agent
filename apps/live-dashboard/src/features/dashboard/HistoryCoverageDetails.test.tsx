// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, expect, it } from "vitest"
import { initializeI18n } from "../../i18n"
import { HistoryCoverageDetails } from "./HistoryCoverageDetails"

afterEach(cleanup)
const details = {
  requested_start: "2026-08-13T00:00:00+00:00", requested_end: "2026-11-11T00:00:00+00:00",
  available_start: "2026-09-30T15:39:00+00:00", available_end: "2026-11-11T00:00:00+00:00",
  missing_intervals: [{ start: "2026-08-13T00:03:00+00:00", end: "2026-09-30T15:36:00+00:00" }],
  missing_interval_count: "1", suggested_days: "41",
}

it.each(["zh-CN", "zh-TW", "en", "ko"] as const)("renders UTC ranges and a dynamic window in %s", async (language) => {
  await initializeI18n(language)
  const view = render(<HistoryCoverageDetails parameters={details} />)
  expect(screen.getByRole("region").textContent).toContain("2026-08-13 00:00:00 UTC → 2026-11-11 00:00:00 UTC")
  expect(view.container.textContent).toContain("2026-09-30 15:39:00 UTC")
  expect(view.container.textContent).toContain("2026-09-30 15:36:00 UTC")
  expect(view.container.textContent).toContain("41")
  expect(view.container.textContent).not.toContain("Hyperliquid")
  expect(view.container.textContent).not.toContain("{{")
})

it("distinguishes no data from incomplete evidence and never suggests zero days", async () => {
  await initializeI18n("zh-CN")
  const view = render(<HistoryCoverageDetails parameters={{ ...details, available_start: null, available_end: null, suggested_days: "0" }} />)
  expect(screen.getByText("本次请求未观测到可用行情。")).toBeTruthy()
  expect(screen.getByText(/尚未确认可用的整天窗口/)).toBeTruthy()
  view.rerender(<HistoryCoverageDetails parameters={{ ...details, available_start: undefined, suggested_days: "Infinity" }} />)
  expect(screen.getByText("本次未提供完整的可用范围。")).toBeTruthy()
  expect(screen.getByText(/尚未确认可用的整天窗口/)).toBeTruthy()
})

it.each([{}, { ...details, requested_end: "invalid" }, { ...details, missing_intervals: "invalid" }])("keeps old or malformed failures on the legacy display", async (parameters) => {
  await initializeI18n("en")
  const view = render(<HistoryCoverageDetails parameters={parameters} />)
  expect(view.container.childElementCount).toBe(0)
})

it("bounds gap rendering and names the remaining count", async () => {
  await initializeI18n("en")
  const gaps = Array.from({ length: 30 }, (_, index) => ({
    start: new Date(Date.UTC(2026, 8, 1, index)).toISOString(),
    end: new Date(Date.UTC(2026, 8, 1, index, 3)).toISOString(),
  }))
  render(<HistoryCoverageDetails parameters={{ ...details, missing_intervals: gaps, missing_interval_count: "30" }} />)
  expect(screen.getAllByRole("listitem")).toHaveLength(20)
  expect(screen.getByText("10 more missing intervals are not expanded.")).toBeTruthy()
})
