// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../../i18n"
import { LocaleProvider } from "../../../i18n/LocaleProvider"
import type { BacktestFill } from "../../../model/types"
import { failed, stubOperations } from "../../../test/operations"
import { BacktestFillsDialog } from "./BacktestFillsDialog"

const eth = "ETHUSDT-PERP.BINANCE"
const fill = (index: number, extra: Partial<BacktestFill> = {}): BacktestFill => ({
	order_id: `O-${index}`, ts: "2026-09-27T00:01:00+00:00", instrument_id: eth, side: "BUY", order_type: "MARKET",
	quantity: "0.396", price: "2520.74", liquidity_side: "TAKER", fees: ["0.39928522 USDT"], action: "open", realized_pnl: null, ...extra,
})

const renderDialog = () => render(<LocaleProvider initialLocale="en"><BacktestFillsDialog runId="run-1" open onOpenChange={() => undefined} /></LocaleProvider>)

describe("BacktestFillsDialog", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("shows one page of filled orders with their role and closed P&L, and pages on", async () => {
		const host = stubOperations({
			"backtest.result.fills": (args) => ({
				items: args.offset === 0
					? [fill(1), fill(2, { side: "SELL", order_type: "LIMIT", liquidity_side: "MAKER", action: "close", realized_pnl: "-0.49994763 USDT" })]
					: [fill(51, { action: "reverse", realized_pnl: "12.5 USDT", fees: [] })],
				total: 51, has_more: args.offset === 0, instruments: [eth],
			}),
		})
		await initializeI18n("en")
		renderDialog()
		expect(await screen.findByText(/Filled orders: 51/)).toBeTruthy()
		const rows = screen.getAllByRole("row")
		expect(within(rows[1]).getByText("Open")).toBeTruthy()
		expect(within(rows[1]).getByText("0.399285 USDT")).toBeTruthy()
		expect(within(rows[2]).getByText("Close")).toBeTruthy()
		expect(within(rows[2]).getByText("-0.4999 USDT").className).toContain("negative")
		// One market: no filter.
		expect(screen.queryByRole("button", { name: "Market" })).toBeNull()
		expect(screen.getByText("Page 1 of 2")).toBeTruthy()

		fireEvent.click(screen.getByRole("button", { name: "Next" }))
		expect(await screen.findByText("Reverse")).toBeTruthy()
		expect(screen.getByText("+12.5 USDT").className).toContain("positive")
		expect(screen.getByRole("button", { name: "Next" }).hasAttribute("disabled")).toBe(true)
		expect(host.calls.map((call) => call.args)).toEqual([
			{ run_ref: "run-1", limit: 50, offset: 0 },
			{ run_ref: "run-1", limit: 50, offset: 50 },
		])
	})

	it("shows what each quantity counts: coins, and contracts as coins with the contract count", async () => {
		stubOperations({ "backtest.result.fills": () => ({ items: [
			fill(1, { quantity: "130835.9", quantity_unit: { kind: "coin", unit: "SUI" } }),
			fill(2, { instrument_id: "ETH-USDT-SWAP.OKX", quantity: "514.75", quantity_unit: { kind: "contract", unit: "ETH", multiplier: "0.1" } }),
			fill(3, { quantity: "0.396", quantity_unit: null }),
		], total: 3, has_more: false, instruments: [eth] }) })
		await initializeI18n("en")
		renderDialog()
		expect(await screen.findByText("130,835.9 SUI")).toBeTruthy()
		expect(screen.getByText("51.475 ETH (514.75 contracts)")).toBeTruthy()
		// A run saved before units were recorded keeps the plain number.
		expect(screen.getByText("0.396")).toBeTruthy()
	})

	it("offers a market filter only for multi-market runs", async () => {
		stubOperations({ "backtest.result.fills": () => ({ items: [fill(1)], total: 1, has_more: false, instruments: ["BTCUSDT-PERP.BINANCE", eth] }) })
		await initializeI18n("en")
		renderDialog()
		expect((await screen.findByRole("button", { name: "Market" })).textContent).toContain("All markets")
		expect(screen.queryByText(/Page 1/)).toBeNull()
	})

	it("says when the run has no fills or they cannot be read", async () => {
		stubOperations({ "backtest.result.fills": () => ({ items: [], total: 0, has_more: false, instruments: [] }) })
		await initializeI18n("en")
		renderDialog()
		expect(await screen.findByText("This backtest has no fills.")).toBeTruthy()
		cleanup()

		stubOperations({ "backtest.result.fills": () => failed("run_not_found") })
		renderDialog()
		expect((await screen.findByRole("alert")).textContent).toBe("Could not load the fills. Try again.")
	})
})
