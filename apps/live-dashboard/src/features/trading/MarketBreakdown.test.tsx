// @vitest-environment jsdom
import { cleanup, render, screen, within } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import { initializeI18n } from "../../i18n"
import { MarketBreakdown, marketRows } from "./MarketBreakdown"
import type { Instance, Market } from "./store"

const BTC = "BTCUSDT-PERP.BINANCE"
const ETH = "ETHUSDT-PERP.BINANCE"
const SOL = "SOLUSDT-PERP.BINANCE"

const instance = (changes: Partial<Instance> = {}): Instance => ({
	instance_id: "si_1", strategy: { slug: "basket", version: "1" }, mode: "demo", desired: { state: "running" },
	actual: { state: "running", reason: null, since: "", actions: [] }, risk: { mode: "normal", reasons: [], restrictions: [] },
	instruments: [BTC, ETH, SOL], ...changes,
})

const position = (instrument_id: string, unrealized: string, owner = "si_1") => ({
	instrument_id, instance_id: owner, side: "LONG", quantity: "1", avg_px_open: "1", mark_price: "1", unrealized_pnl: unrealized,
	realized_pnl: "0", currency: "USDT", ts_opened: null })

const market = (changes: Partial<Market> = {}): Market => ({
	node_running: true, updated_at: "2026-11-12T00:00:00Z",
	positions: [position(BTC, "12"), position(ETH, "-4"), position(SOL, "99", "si_other")],
	realized_pnl: [{ instance_id: "si_1", currency: "USDT", amount: "-3" }],
	realized_pnl_by_market: [
		{ instance_id: "si_1", instrument_id: BTC, currency: "USDT", amount: "5" },
		{ instance_id: "si_1", instrument_id: ETH, currency: "USDT", amount: "-8" },
		{ instance_id: "si_other", instrument_id: SOL, currency: "USDT", amount: "40" },
	],
	account: { rows: [], read_at: null, stale: false }, reconcile: null, ...changes,
})

describe("per-market money of a strategy on several markets", () => {
	beforeEach(async () => { await initializeI18n("en") })
	afterEach(cleanup)

	it("gives each market its own position and P&L, and nothing of another strategy", () => {
		const rows = marketRows(instance(), market())
		expect(rows.map((row) => [row.instrument_id, row.positions.length, row.unrealized, row.realized])).toEqual([
			[BTC, 1, [["USDT", 12]], [["USDT", 5]]],
			[ETH, 1, [["USDT", -4]], [["USDT", -8]]],
			[SOL, 0, [], []],
		])
	})

	it("marks signal-only and restricted markets", () => {
		const rows = marketRows(instance({ signal_instruments: [SOL],
			risk: { mode: "reduce_only", reasons: [], restrictions: [{ scope: ETH, mode: "reduce_only" }] } }), market())
		expect(rows.map((row) => [row.signal, row.restriction])).toEqual([[false, null], [false, "reduce_only"], [true, null]])
		render(<MarketBreakdown instance={instance({ signal_instruments: [SOL],
			risk: { mode: "reduce_only", reasons: [], restrictions: [{ scope: ETH, mode: "reduce_only" }] } })} market={market()} />)
		const table = screen.getByTestId("markets-si_1")
		const cells = (name: string) => within(within(table).getByText(name).closest("tr") as HTMLElement).getAllByRole("cell").map((cell) => cell.textContent)
		expect(cells("BTCUSDT Perp")).toEqual(["BTCUSDT Perp", "Long 1", "+12 USDT", "+5 USDT", "Normal"])
		expect(cells("ETHUSDT Perp").at(-1)).toBe("Reduce only")
		expect(cells("SOLUSDT Perp")).toEqual(["SOLUSDT Perp", "No position", "—", "—", "Signal only"])
	})

	it("labels a held quantity with what it counts when the Runtime reports the unit", () => {
		render(<MarketBreakdown instance={instance()} market={market({ quantity_units: {
			[BTC]: { kind: "contract", unit: "BTC", multiplier: "0.01" }, [ETH]: { kind: "coin", unit: "ETH" } } })} />)
		const table = screen.getByTestId("markets-si_1")
		const held = (name: string) => within(within(table).getByText(name).closest("tr") as HTMLElement).getAllByRole("cell")[1].textContent
		expect(held("BTCUSDT Perp")).toBe("Long 0.01 BTC (1 contracts)")
		expect(held("ETHUSDT Perp")).toBe("Long 1 ETH")
	})

	it("says nothing about realized P&L an older Runtime does not report per market", () => {
		expect(marketRows(instance(), market({ realized_pnl_by_market: undefined })).map((row) => row.realized)).toEqual([null, null, null])
	})

	it("is not shown for a strategy on one market", () => {
		const { container } = render(<MarketBreakdown instance={instance({ instruments: [BTC] })} market={market()} />)
		expect(container.innerHTML).toBe("")
	})
})
