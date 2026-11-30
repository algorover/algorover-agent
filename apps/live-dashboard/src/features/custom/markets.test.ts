import { describe, expect, it } from "vitest"
import { barTypeProblem, parameterBarTypeProblem } from "./markets"

// The same cases as the Host's ``markets.bar_type_problem`` (test_custom_strategies.MarketTests).
describe("barTypeProblem", () => {
	it("accepts what NautilusTrader reads and names the parts a bar type lacks", () => {
		for (const value of ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "BTC-USDT-SWAP.OKX-5-MINUTE-LAST-INTERNAL@1-MINUTE-EXTERNAL",
			"btcusdt-perp.binance-1-hour-last-external"])
			expect(barTypeProblem(value)).toBeNull()
		expect(barTypeProblem("BTCUSDT-PERP.BINANCE")).toEqual({ missing: ["step", "aggregation", "price_type", "source"], invalid: [],
			example: "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL" })
		expect(barTypeProblem("BTCUSDT-PERP.BINANCE-1-HOUR")?.missing).toEqual(["price_type", "source"])
		expect(barTypeProblem("BTCUSDT-PERP.BINANCE-0-HOURS-LAST-EXTERNAL")?.invalid).toEqual(["step", "aggregation"])
		expect(barTypeProblem("BTCUSDT-PERP")?.missing).toEqual(["instrument_id"])
		expect(barTypeProblem("")?.missing[0]).toBe("instrument_id")
		expect(barTypeProblem("X.BINANCE-1-HOUR-LAST-EXTERNAL@1-MINUTES")?.invalid).toEqual(["composite"])
	})

	it("checks bar type parameters only", () => {
		expect(parameterBarTypeProblem("trade_bar_type", "X.BINANCE")?.missing).toHaveLength(4)
		expect(parameterBarTypeProblem("bar_types", ["X.BINANCE-1-HOUR-LAST-EXTERNAL", "X.BINANCE-1-HOUR"])?.missing).toEqual(["price_type", "source"])
		expect(parameterBarTypeProblem("instrument_id", "X")).toBeNull()
	})
})
