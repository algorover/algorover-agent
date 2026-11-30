// @vitest-environment jsdom
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { compile } from "sass"
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest"
import { setConfirmationHandler } from "../../api/operations"
import type { LiveTarget } from "../../app/routes"
import { ToastProvider } from "../../components/ui/toast"
import { ConfirmProvider } from "../../components/confirm/ConfirmProvider"
import { initializeI18n } from "../../i18n"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { failed, needsConfirmation, stubOperations } from "../../test/operations"
import { applyEvent, applySnapshot, cursorOf, emptyTradingState, type Market, type Snapshot, type StateObject } from "./store"
import { TradingPage } from "./TradingPage"
import { MARKET_REFRESH_MS, PENDING_KEY_TTL_MS } from "./useTrading"

const MINE = "a".repeat(64)
const KEY = "tak_binance_demo"

const object = <S extends string>(state: S, actions: StateObject["actions"] = [], reason: StateObject["reason"] = null): StateObject<S> =>
	({ state, reason, since: "2026-09-28T00:00:00Z", actions })
const stop = { action: "stop", operation: "trading.instance.stop", arguments: { trading_account_key: KEY, instance_id: "si_1", stop_policy: "keep" },
	requires_confirmation: true, danger: "normal" }

const snapshot = (seq = 3): Snapshot => ({
	trading_account_key: KEY, venue: "BINANCE", mode: "demo", seq,
	engine: object("ready"),
	instances: [{ instance_id: "si_1", strategy: { slug: "trend-alpha", version: "1.2.3" }, mode: "demo",
		desired: { state: "running" }, actual: object("running", [stop]), risk: { mode: "normal", reasons: [] },
		instruments: ["BTCUSDT-PERP.BINANCE"], preset: "default" }],
	exposures: [{ ...object("owned"), instrument_id: "BTCUSDT-PERP.BINANCE", instance_id: "si_1", position_qty: "0.010", open_orders: 1, detail: {} }],
	open_intents: [],
})

const market = (nodeRunning = true): Market => ({
	node_running: nodeRunning, updated_at: nodeRunning ? "2026-09-28T01:00:00Z" : null,
	positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", instance_id: "si_1", side: "LONG", quantity: "0.010", avg_px_open: "60000",
		mark_price: "61000", unrealized_pnl: "10", realized_pnl: "0", currency: "USDT", ts_opened: "2026-09-28T00:30:00Z" }],
	realized_pnl: [{ instance_id: "si_1", currency: "USDT", amount: "-2.5" }],
	account: { rows: [{ currency: "USDT", total: "1000", free: "900", margin_used: "100", unrealized_pnl: "10" }], read_at: "2026-09-28T00:59:00Z", stale: false },
	reconcile: null,
})

const strategies = [{ name: "trend_alpha", display_name: "Trend Alpha", content_locale: "en", presets: ["default"],
	marketplace: { slug: "trend-alpha", version: "1.2.3" } }]

const service = {
	state: "running", power: { inhibit: "active", reason: null }, settings: { prevent_sleep: true },
	engines: [
		{ trading_account_key: KEY, account_ref: MINE, venue: "BINANCE", mode: "demo", process: "running", engine: object("ready"), actions: [] },
		{ trading_account_key: "tak_other", account_ref: "b".repeat(64), venue: "OKX", mode: "live", process: "running", engine: object("ready"), actions: [] },
	],
}

class FakeEventSource {
	static last: FakeEventSource | null = null
	readonly url: string
	onerror: (() => void) | null = null
	closed = false
	private listeners: Record<string, Array<(event: MessageEvent) => void>> = {}

	constructor(url: string) {
		this.url = url
		FakeEventSource.last = this
	}

	addEventListener(type: string, listener: (event: MessageEvent) => void) {
		(this.listeners[type] ??= []).push(listener)
	}

	emit(type: string, data: unknown) {
		for (const listener of this.listeners[type] ?? []) listener(new MessageEvent(type, { data: JSON.stringify(data) }))
	}

	close() {
		this.closed = true
	}
}

const openTab = async (name: RegExp) => {
	const list = await screen.findByRole("tablist", { name: "Account data" })
	fireEvent.mouseDown(within(list).getByRole("tab", { name }), { button: 0, ctrlKey: false })
}

const renderPage = async (onNavigate = vi.fn(), focus: { focus?: LiveTarget | null; onFocusHandled?: () => void } = {}) => {
	await initializeI18n("en")
	render(<LocaleProvider initialLocale="en"><ToastProvider><ConfirmProvider><TradingPage accountRef={MINE} onNavigate={onNavigate} strategies={strategies} {...focus} /></ConfirmProvider></ToastProvider></LocaleProvider>)
	return onNavigate
}

const engineOf = ([venue, mode]: string[]) => ({ trading_account_key: `tak_${venue}_${mode}`, account_ref: MINE, venue, mode, process: "running",
	engine: object("ready"), actions: [] })

const accountSnapshot = (venue: unknown, mode: unknown, deployed?: StateObject) => {
	const base = { ...snapshot(), trading_account_key: `tak_${String(venue)}_${String(mode)}`, venue: String(venue), mode: String(mode), exposures: [] }
	return { ...base, instances: [{ ...base.instances[0], instance_id: deployed ? "si_new" : `si_old_${String(venue)}_${String(mode)}`,
		actual: deployed ?? object("stopped") }] }
}

const stubAccountReads = () => ({ "trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
	"trading.events.list": () => ({ events: [] }) })

const selectedTile = () => screen.getAllByTestId(/^account-tile-/).find((tile) => tile.getAttribute("aria-selected") === "true")?.dataset.testid
const STORED_ACCOUNT = "algorover.live.selectedAccount"

describe("TradingPage", () => {
	beforeEach(() => {
		window.localStorage.clear()  // the selected account is remembered per browser
		FakeEventSource.last = null
		vi.stubGlobal("EventSource", FakeEventSource)
	})

	afterEach(() => {
		cleanup()
		vi.unstubAllGlobals()
		setConfirmationHandler(async () => false)
	})

	it("shows only the signed-in user's accounts with the buttons their state objects offer", async () => {
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }) })
		await renderPage()
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getAllByText("Running").length).toBeGreaterThan(0)
		expect(within(instance).getByRole("button", { name: "Stop (keep positions)" })).toBeTruthy()
		expect(screen.queryByText(/OKX/)).toBeNull()
		expect(host.calls.filter((call) => call.operation === "trading.state.get").map((call) => call.args)).toEqual([{ venue: "BINANCE", mode: "demo" }])
		expect(screen.getByText(/Sleep prevention/).textContent).toContain("On")
	})

	it("asks the Host for fresh strategy entitlements for the shown account, quietly", async () => {
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.entitlement.refresh": () => { throw new Error("marketplace_unavailable") } })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		await waitFor(() => expect(host.calls.filter((call) => call.operation === "trading.entitlement.refresh")
			.map((call) => call.args)).toEqual([{ venue: "BINANCE", mode: "demo" }]), { timeout: 2000 })
		// A failed refresh is not the user's concern: the Host retries on its own.
		expect(screen.queryByText(/marketplace_unavailable/)).toBeNull()
	})

	it("warns while this computer is low on memory, without refusing anything", async () => {
		const low = { ...service, memory: { available_bytes: 1.2 * 1024 ** 3, low: true } }
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => low, "trading.state.get": () => snapshot() })
		await renderPage()
		// Only the user's own engine counts (the other one belongs to another account of this machine's service).
		expect((await screen.findByTestId("memory-low")).textContent).toContain("Only 1.2 GB of memory is free on this computer and 1 trading accounts are running.")
		expect(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Stop (keep positions)" })).toBeTruthy()
		await waitFor(() => expect(FakeEventSource.last!.url).toContain(KEY))
		act(() => FakeEventSource.last!.emit("trading.service", { type: "service_event", event_type: "service.memory_changed", ts: "",
			payload: { available_bytes: 6 * 1024 ** 3, low: false } }))
		expect(screen.queryByTestId("memory-low")).toBeNull()
	})

	it("refreshes prices of the account on screen every 3 s and of the others every 15 s", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		onTestFinished(() => { vi.useRealTimers() })
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BINANCE_demo")
		const host = stubOperations({ ...stubAccountReads(),
			"trading.service.status": () => ({ ...service, engines: [["BINANCE", "demo"], ["OKX", "demo"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode) })
		await renderPage()
		await waitFor(() => expect(selectedTile()).toBe("account-tile-tak_BINANCE_demo"))
		const reads = (venue: string) => host.calls.filter((call) => call.operation === "trading.market.get" && call.args?.venue === venue).length
		await waitFor(() => expect(reads("OKX")).toBeGreaterThan(0))
		const before = { shown: reads("BINANCE"), other: reads("OKX") }
		await act(async () => { await vi.advanceTimersByTimeAsync(MARKET_REFRESH_MS * 4) })
		expect(reads("BINANCE") - before.shown).toBe(4)
		expect(reads("OKX") - before.other).toBe(0)
		await act(async () => { await vi.advanceTimersByTimeAsync(MARKET_REFRESH_MS) })
		expect(reads("OKX") - before.other).toBe(1)
		// Choosing the other account refreshes it at once instead of showing prices up to 15 s old.
		fireEvent.click(screen.getByTestId("account-tile-tak_OKX_demo"))
		await waitFor(() => expect(reads("OKX") - before.other).toBe(2))
	})

	it("reopens the data tab the user left this account on", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }), "diagnostics.failure.list": () => ({ failures: [] }) })
		await renderPage()
		await openTab(/^Accounts/)
		const selectedTab = () => within(screen.getByRole("tablist", { name: "Account data" }))
			.getAllByRole("tab").find((tab) => tab.getAttribute("aria-selected") === "true")?.textContent
		expect(selectedTab()).toMatch(/^Accounts/)
		cleanup()

		await renderPage()
		await screen.findByRole("tablist", { name: "Account data" })
		expect(selectedTab()).toMatch(/^Accounts/)
	})

	it("wraps the header status group without breaking its badge text", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot() })
		await renderPage()
		const badge = await screen.findByText("1 running")
		const status = badge.parentElement
		const header = status?.parentElement
		if (!status || !header) throw new Error("Trading header status is missing")

		const style = document.createElement("style")
		style.textContent = compile(resolve(dirname(fileURLToPath(import.meta.url)), "live-layout.scss")).css
		document.head.appendChild(style)
		try {
			expect(getComputedStyle(header).flexWrap).toBe("wrap")
			expect(getComputedStyle(status).flexWrap).toBe("wrap")
			expect(getComputedStyle(badge).whiteSpace).toBe("nowrap")
		} finally {
			style.remove()
		}
	})

	it("shows quantities with what they count on positions, fills and activity", async () => {
		// An exchange that trades contracts reports contract counts: 0.010 here is 0.010 contracts of 0.01 BTC.
		const units = { "BTCUSDT-PERP.BINANCE": { kind: "contract" as const, unit: "BTC", multiplier: "0.01" } }
		const fillRow = { trade_id: "t1", instrument_id: "BTCUSDT-PERP.BINANCE", side: "BUY", quantity: "250", price: "60000",
			commission: "0.1 USDT", ts_event: "2026-09-28T00:30:00Z", liquidity_side: "TAKER", order_type: "MARKET", instance_id: "si_1" }
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), quantity_units: units }),
			"trading.fills.list": () => ({ items: [{ ...fillRow, client_order_id: "O-1", commissions: ["0.1 USDT"], fills: [fillRow] }], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [{ seq: 2, type: "fill.recorded", ts: "2026-09-28T00:30:00Z",
				payload: { side: "BUY", quantity: "250", instrument_id: "BTCUSDT-PERP.BINANCE", price: "60000" } }] }),
			"diagnostics.failure.list": () => ({ failures: [] }) })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		const positions = screen.getByRole("heading", { name: "Open positions" }).closest(".runtime-table") as HTMLElement
		await waitFor(() => expect(positions.textContent).toContain("0.0001 BTC (0.01 contracts)"))
		await openTab(/^Recent fills/)
		expect(await screen.findByText("2.5 BTC (250 contracts)")).toBeTruthy()
		await openTab(/^Runtime activity/)
		expect(await screen.findByText(/Filled: Buy 2.5 BTC \(250 contracts\) BTCUSDT Perp @ 60,000/)).toBeTruthy()
	})

	it("shows each strategy by name with its P&L, positions, balances and recent activity", async () => {
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [{ seq: 2, type: "fill.recorded", ts: "2026-09-28T00:30:00Z",
				payload: { side: "BUY", quantity: "0.010", instrument_id: "BTCUSDT-PERP.BINANCE", price: "60000" } }] }),
			"diagnostics.failure.list": () => ({ failures: [
				{ reference: "si_1", source: "trading_instance", kind: "instance.demo", headline: "Could not reach the exchange", occurred_at: "2026-09-28T00:00:00Z" },
				{ reference: "job_1", source: "product_job", kind: "backtest.start", code: "backtest_execution_failed", occurred_at: "2026-09-28T00:00:00Z" }] }) })
		await renderPage()
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getByText(/Trend Alpha/)).toBeTruthy()
		expect(within(instance).getByText(/BTCUSDT Perp/)).toBeTruthy()
		await waitFor(() => expect(within(instance).getByTestId("instance-money").textContent).toContain("-2.5 USDT"))
		expect(within(instance).getByTestId("instance-money").textContent).toContain("+10 USDT")
		expect(screen.getByText("1 running")).toBeTruthy()
		const positions = screen.getByRole("heading", { name: "Open positions" }).closest(".runtime-table") as HTMLElement
		expect(positions.textContent).toContain("Long")
		expect(positions.textContent).toContain("60,000")
		expect(positions.textContent).toContain("61,000")
		await openTab(/^Accounts/)
		const balances = screen.getByRole("heading", { name: "Accounts" }).closest(".runtime-table") as HTMLElement
		expect(balances.textContent).toContain("1,000")
		expect(balances.textContent).toContain("900")
		await openTab(/^Runtime activity/)
		expect(await screen.findByText(/Filled: Buy 0.01 BTCUSDT Perp @ 60,000/)).toBeTruthy()
		// Past activity is asked for by type, newest first from the snapshot, so reconcile cycles cannot push it out.
		const recent = host.calls.find((call) => call.operation === "trading.events.list")?.args as Record<string, unknown>
		expect(recent).toMatchObject({ venue: "BINANCE", mode: "demo", before_seq: 4, limit: 100 })
		expect(recent.types).toEqual(expect.arrayContaining(["fill.recorded", "intent.changed", "instance.state_changed"]))
		expect(recent.types).not.toContain("exposure.changed")
		expect(recent.types).toContain("command.state_changed")  // a platform close's progress and failure
		expect(await screen.findByText(/Could not reach the exchange/)).toBeTruthy()
		expect(screen.queryByText(/backtest calculation/i)).toBeNull()  // not a trading failure
		// A ready engine needs no attention: its state is not shown.
		expect(screen.queryByText("Ready")).toBeNull()
	})

	it("does not present an expired mark or its P&L as the current price", async () => {
		const expired = { ...market(), positions: [{ ...market().positions[0], mark_price: "76272.3", unrealized_pnl: "1.39",
			mark_stale: true, mark_updated_at: "2026-09-28T00:40:00Z" }] }
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => expired, "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }), "diagnostics.failure.list": () => ({ failures: [] }) })
		await renderPage()
		const positions = (await screen.findByRole("heading", { name: "Open positions" })).closest(".runtime-table") as HTMLElement
		expect(positions.textContent).toContain("Quote expired")
		expect(positions.textContent).not.toContain("76,272.3")
		expect(positions.textContent).not.toContain("1.39")
		const money = (await screen.findByTestId("instance-money")).textContent
		expect(money).toContain("Quote expired")
		expect(money).not.toContain("1.39")
	})

	it("says the owner is unverified instead of calling an unattributed position the platform's", async () => {
		const unattributed = { ...market(), positions: [
			{ ...market().positions[0], instance_id: null, owner_unverified: true, ts_opened: "2026-09-28T00:30:00Z" }] }
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => unattributed, "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }), "diagnostics.failure.list": () => ({ failures: [] }) })
		await renderPage()
		const positions = (await screen.findByRole("heading", { name: "Open positions" })).closest(".runtime-table") as HTMLElement
		expect(positions.textContent).toContain("Owner unverified")
		expect(positions.textContent).not.toContain("Platform")
		// The strategy's own card does not count a position it cannot prove is its own.
		expect((await screen.findByTestId("instance-si_1")).textContent).not.toContain("Owner unverified")
	})

	it("names the strategy that owns a position once the runtime has resolved it", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }), "diagnostics.failure.list": () => ({ failures: [] }) })
		await renderPage()
		const positions = (await screen.findByRole("heading", { name: "Open positions" })).closest(".runtime-table") as HTMLElement
		expect(positions.textContent).not.toContain("Owner unverified")
		expect(positions.textContent).not.toContain("Platform")
	})

	it("marks a running strategy's numbers stale while no node reports them", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(false) })
		await renderPage()
		const instance = await screen.findByTestId("instance-si_1")
		await waitFor(() => expect(within(instance).getByText(/Stale/)).toBeTruthy())
		expect(instance.className).toContain("stale")
	})

	it("subscribes to the loaded accounts' events and refreshes an account right after an action", async () => {
		setConfirmationHandler(async () => true)
		let stopped = false
		const host = stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => stopped ? { ...snapshot(4), instances: [{ ...snapshot().instances[0], actual: object("stopped") }] } : snapshot(),
			"trading.instance.stop": needsConfirmation(() => { stopped = true; return { command: { command_id: "cmd_1", state: "applied" } } }) })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		// The gateway relays only the accounts in the cursor the stream opened with.
		await waitFor(() => expect(FakeEventSource.last!.url).toContain(encodeURIComponent(`${KEY}:3`)))
		fireEvent.click(within(screen.getByTestId("instance-si_1")).getByRole("button", { name: "Stop (keep positions)" }))
		await waitFor(() => expect(within(screen.getByTestId("instance-si_1")).getAllByText("Stopped").length).toBeGreaterThan(0))
		expect(host.operations().filter((operation) => operation === "trading.state.get").length).toBe(2)
	})

	it("shows every coin the account holds, settlement currencies first and the rest by name", async () => {
		const rows = ["SOL", "ETH", "USDT", "BTC", "BNB", "USDC", "USD"].map((currency) => ({ currency, total: "1", free: "1", margin_used: "0", unrealized_pnl: "0" }))
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const balances = await screen.findByRole("heading", { name: "Accounts" })
		await waitFor(() => expect(balances.closest(".runtime-table")!.textContent).toContain("USDT"))
		const cells = [...balances.closest(".runtime-table")!.querySelectorAll("tbody tr td:first-child")].map((cell) => cell.textContent)
		expect(cells).toEqual(["USDT", "USDC", "BTC", "ETH", "BNB", "SOL", "USD"])
	})

	it("shows a Hyperliquid account's lone USDC row, and marks a stale read as outdated instead of empty", async () => {
		// The ticket: the read returned one USDC row, yet the table said there were no balances.
		const rows = [{ currency: "USDC", total: "999.5", free: "950.25", margin_used: "49.25", unrealized_pnl: "0", account_scope: "account" }]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: true } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("999.5"))
		expect([...table.querySelectorAll("tbody tr")].map((row) => [...row.querySelectorAll("td")].map((cell) => cell.textContent)))
			.toEqual([["USDC", "—", "999.5", "950.25", "49.25", "0"]])  // no equity reported: blank, not the balance
		expect(table.textContent).not.toContain("No account balances reported")
		expect(table.textContent).toContain("may be out of date")
	})

	it("shows Aster reported zero margin even when available exceeds equity", async () => {
		// Unified margin is shown from the backend's authoritative field; it must not be recomputed as equity minus available, and the row must not be hidden.
		const rows = [{ currency: "USDT", total: "4.540514114448239", free: "4.54235400", margin_used: "0",
			unrealized_pnl: "0", equity: "4.540514114448239", balance_kind: "equity", account_scope: "account" }]
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [engineOf(["ASTER", "live"])] }),
			"trading.state.get": () => ({ ...snapshot(), trading_account_key: "tak_ASTER_live", venue: "ASTER", mode: "live",
				instances: [], exposures: [] }),
			"trading.market.get": () => ({ ...market(), positions: [],
				account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("4.542354"))
		const cells = [...table.querySelectorAll("tbody tr td")].map((cell) => cell.textContent)
		expect(cells[0]).toBe("USDT")
		expect(cells[1]).toBe("4.54051411")
		expect(cells[2]).toBe("4.54051411")
		expect(cells[3]).toBe("4.542354")
		expect(cells[4]).toBe("0")
	})

	it("hides the zero rows an exchange lists for every asset it knows, but keeps a coin with only margin or P&L", async () => {
		const rows = [
			{ currency: "USDT", total: "0", free: "0", margin_used: "0", unrealized_pnl: "0" },
			{ currency: "BNB", total: null, free: null, margin_used: null, unrealized_pnl: null },
			{ currency: "ETH", total: "0", free: "0", margin_used: "0.2", unrealized_pnl: "0" },
			{ currency: "BTC", total: "0", free: "0", margin_used: "0", unrealized_pnl: "-0.01" },
			{ currency: "", total: "5", free: "5", margin_used: "0", unrealized_pnl: "0" },
		]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("0.2"))
		expect([...table.querySelectorAll("tbody tr td:first-child")].map((cell) => cell.textContent)).toEqual(["BTC", "ETH"])
	})

	it("says there are no balances only when the read returned nothing to show", async () => {
		const rows = [{ currency: "USDT", total: "0", free: "0", margin_used: "0", unrealized_pnl: "0" }]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("No account balances reported"))
	})

	it("shows the unified account's USD estimate as a labelled first row, not as a coin", async () => {
		const rows = [
			{ currency: "USD", total: "23.6248", free: "12.5533", margin_used: "11.0715", unrealized_pnl: "-0.075", equity: "25.31", account_scope: "unified", balance_kind: "usd_estimate" },
			{ currency: "USDT", total: "23.69984613", free: "23.69984613", margin_used: "0", unrealized_pnl: "0", equity: "23.62484613", account_scope: "coin" },
			{ currency: "BTC", total: "1", free: "0.5", margin_used: "0", unrealized_pnl: "0", equity: null, account_scope: "coin" },
		]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("12.5533"))
		const body = [...table.querySelectorAll("tbody tr")].map((row) => [...row.querySelectorAll("td")].map((cell) => cell.textContent))
		expect(body).toEqual([
			["Unified account total (USD estimate)", "25.31", "23.6248", "12.5533", "11.0715", "-0.075"],
			["USDT", "23.62484613", "23.69984613", "23.69984613", "0", "0"],
			["BTC", "—", "1", "0.5", "0", "0"],
		])
		expect(table.textContent).toContain("Do not add it to the coin rows")
	})

	it.each(["en", "zh-CN"] as const)("shows Deribit cross margin once in USD with coin equity (%s)", async (locale) => {
		const rows = [
			{ currency: "USD", total: "1000", free: "847", margin_used: "153", unrealized_pnl: null, equity: "1000", account_scope: "cross_margin" },
			{ currency: "BTC", total: "2", free: null, margin_used: null, unrealized_pnl: "0", equity: "2", account_scope: "coin" },
		]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await act(async () => { await initializeI18n(locale) })
		const list = await screen.findByRole("tablist", { name: locale === "en" ? "Account data" : "账户数据" })
		fireEvent.mouseDown(within(list).getByRole("tab", { name: locale === "en" ? /^Accounts/ : /^账户/ }), { button: 0, ctrlKey: false })
		const title = locale === "en" ? "Accounts" : "账户"
		const table = (await screen.findByRole("heading", { name: title })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("847"))
		const body = [...table.querySelectorAll("tbody tr")].map((row) => [...row.querySelectorAll("td")].map((cell) => cell.textContent))
		expect(body).toEqual([
			[locale === "en" ? "Cross-collateral account total (USD)" : "跨币保证金账户合计（USD）", "1,000", "1,000", "847", "153", "—"],
			["BTC", "2", "2", "—", "—", "0"],
		])
		expect(table.textContent).toContain(locale === "en" ? "collateral haircuts" : "抵押品折扣")
	})

	it("shows a coin's own zero margin and leaves a missing available balance blank", async () => {
		const rows = [
			{ currency: "USDT", total: "23.69984613", free: "12.55", margin_used: "0", unrealized_pnl: "0", account_scope: "coin" },
			{ currency: "USDC", total: "1.5", free: null, margin_used: "0.3", unrealized_pnl: "0.25", equity: "1.75", account_scope: "coin" },
			{ currency: "SOL", total: "9", free: "9", margin_used: "0", unrealized_pnl: "0", account_scope: "coin" },
		]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), account: { rows, read_at: "2026-09-28T00:59:00Z", stale: false } }) })
		await renderPage()
		await openTab(/^Accounts/)
		const table = (await screen.findByRole("heading", { name: "Accounts" })).closest(".runtime-table")!
		await waitFor(() => expect(table.textContent).toContain("23.69984613"))
		const cellsOf = (currency: string) => {
			const row = [...table.querySelectorAll("tbody tr")].find((item) => item.querySelector("td")?.textContent === currency)!
			return [...row.querySelectorAll("td")].map((cell) => cell.textContent)
		}
		expect([...table.querySelectorAll("tbody tr td:first-child")].map((cell) => cell.textContent)).toEqual(["USDT", "USDC", "SOL"])
		expect(cellsOf("USDT")).toEqual(["USDT", "—", "23.69984613", "12.55", "0", "0"])
		expect(cellsOf("USDC")).toEqual(["USDC", "1.75", "1.5", "—", "0.3", "0.25"])
		expect(cellsOf("SOL")).toEqual(["SOL", "—", "9", "9", "0", "0"])
	})

	it("opens a strategy's run log and can widen it to the whole account", async () => {
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.logs.get": (args) => ({ lines: [{ ts: "2026-09-28T00:00:01Z", level: "INFO", source: "node",
				text: args.instance_id ? "EntryStrategy-ab12cd: RUNNING" : "TradingNode: Building system kernel" }] }) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Run log" }))
		const log = await screen.findByRole("log")
		await waitFor(() => expect(log.textContent).toContain("EntryStrategy-ab12cd: RUNNING"))
		fireEvent.click(screen.getByRole("button", { name: "Whole account" }))
		await waitFor(() => expect(screen.getByRole("log").textContent).toContain("Building system kernel"))
		expect(host.calls.filter((call) => call.operation === "trading.logs.get").map((call) => call.args.instance_id)).toEqual(["si_1", undefined])
	})

	it("explains each log scope and where account lines are when the strategy has none", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.logs.get": (args) => ({ lines: args.instance_id ? [] : [{ ts: "2026-09-28T00:00:01Z", level: "WARNING",
				source: "engine", text: "account read failed: network_unreachable · diagnostic_ref=0a1b2c3d" }] }) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Run log" }))
		expect(await screen.findByText(/Only the lines this strategy writes itself/)).toBeTruthy()
		expect(await screen.findByText(/Account-level lines \(account sync, exchange connection\) are under Whole account/)).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Whole account" }))
		expect(await screen.findByText(/Everything for this trading account/)).toBeTruthy()
		await waitFor(() => expect(screen.getByRole("log").textContent).toContain("diagnostic_ref=0a1b2c3d"))
	})

	it("loads before judging the service, and says it is down only for that failure", async () => {
		let answer: () => unknown = () => new Promise(() => undefined)
		stubOperations({ "trading.service.status": () => answer() })
		await renderPage()
		expect(screen.getByText("Loading…")).toBeTruthy()
		expect(screen.queryByText("The trading service is not running, so strategies cannot trade.")).toBeNull()
		expect(screen.queryByRole("button", { name: "Start trading service" })).toBeNull()
		cleanup()
		answer = () => { throw new Error("session_expired_elsewhere") }
		stubOperations({ "trading.service.status": () => answer() })
		await renderPage()
		await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull())
		expect(screen.queryByRole("button", { name: "Start trading service" })).toBeNull()
	})

	it("keeps the whole service status when an event carries only engines or power", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot() })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		await waitFor(() => expect(FakeEventSource.last!.url).toContain(KEY))
		act(() => FakeEventSource.last!.emit("trading.service", { type: "service_event", event_type: "service.engine_changed", ts: "",
			payload: { engines: service.engines } }))
		act(() => FakeEventSource.last!.emit("trading.service", { type: "service_event", event_type: "service.power_changed", ts: "",
			payload: { inhibit: "partial", reason: "sleep_block_refused" } }))
		const footer = screen.getByText(/Trading service:/)
		expect(footer.textContent).toContain("Running")
		expect(footer.textContent).toContain("Partly on")
		expect(screen.getByRole("button", { name: "Allow sleep" })).toBeTruthy()
	})

	it("says in the footer why the service is degraded and leads to the engine alert", async () => {
		const scrolled = vi.fn()
		Element.prototype.scrollIntoView = scrolled
		const actions = [{ action: "view_diagnostics", operation: "diagnostics.failure.list", arguments: {}, requires_confirmation: false, blocked: null }]
		stubOperations({ "trading.service.status": () => ({ ...service, state: "degraded", power: { inhibit: "unavailable", reason: "inhibit_refused" },
			degraded_reasons: [{ code: "sleep_prevention_unavailable" }, { code: "engine_crash_loop", trading_account_key: KEY }],
			engines: [{ ...service.engines[0], process: "crash_loop", actions }, service.engines[1]] }), "trading.state.get": () => snapshot() })
		await renderPage()
		const reasons = await screen.findByTestId("degraded-reasons")
		expect(screen.getByText(/Trading service:/).textContent).toContain("Degraded")
		expect(reasons.textContent).toContain("sleep prevention could not be turned on")
		fireEvent.click(within(reasons).getByRole("button", { name: "the BINANCE Demo trading engine keeps crashing" }))
		expect(scrolled.mock.instances[0]).toBe(screen.getByRole("region", { name: "Trading engines needing attention" }))
		// The reasons follow the state: a running service names none, and an older Runtime sends none.
		act(() => FakeEventSource.last!.emit("trading.service", { type: "service_event", event_type: "service.state_changed", ts: "",
			payload: { ...service, degraded_reasons: [] } }))
		expect(screen.queryByTestId("degraded-reasons")).toBeNull()
	})

	it("reopens the event stream when an account appears after a refresh", async () => {
		let engines: typeof service.engines = []
		stubOperations({ "trading.service.status": () => ({ ...service, engines }), "trading.state.get": () => snapshot() })
		await renderPage()
		await waitFor(() => expect(FakeEventSource.last).not.toBeNull())
		expect(FakeEventSource.last!.url).toBe("/app/api/events?csrf=csrf-test&cursor=")  // the page token: no cookie
		engines = service.engines
		fireEvent.click(screen.getByRole("button", { name: "Refresh" }))
		await waitFor(() => expect(FakeEventSource.last!.url).toContain(encodeURIComponent(`${KEY}:3`)))
	})

	it("does not let a slow snapshot undo a newer event, removes a deleted instance and names it afterwards", async () => {
		let state = applySnapshot(emptyTradingState, snapshot(5))
		const stopping = { ...snapshot().instances[0], actual: object("stopping") }
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 6, event_type: "instance.state_changed", ts: "", payload: stopping })
		expect(applySnapshot(state, snapshot(5)).accounts[KEY].instances.si_1.actual.state).toBe("stopping")
		expect(applySnapshot(state, snapshot(1), true).accounts[KEY].seq).toBe(1)  // a resync after the journal restarted
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 7, event_type: "instance.state_changed", ts: "",
			payload: { ...stopping, deleted: true } })
		expect(state.accounts[KEY].instances).toEqual({})
	})

	it("keeps an account whose state cannot be read, with the failure and a retry, instead of saying nothing is deployed", async () => {
		// 300 stopped instances made trading.state.get time out (trading_service_unavailable); the card vanished
		// while a strategy still ran there.
		let reads = 0
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => (++reads === 1 ? failed("trading_service_unavailable") : snapshot()) })
		await renderPage()
		const account = await screen.findByRole("region", { name: "BINANCE demo" })
		expect(within(account).getByText("State unavailable")).toBeTruthy()
		expect(within(account).getByText("The trading service did not return this account's state in time.")).toBeTruthy()
		expect(screen.queryByText(/No strategy deployed/)).toBeNull()
		expect(screen.queryByText("The trading service is not running, so strategies cannot trade.")).toBeNull()
		fireEvent.click(within(account).getByRole("button", { name: "Retry" }))
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getByRole("button", { name: "Stop (keep positions)" })).toBeTruthy()
		expect(screen.queryByText("State unavailable")).toBeNull()
	})

	it("keeps what was read when a later refresh fails, and says so", async () => {
		let reads = 0
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => (++reads === 1 ? snapshot() : failed("trading_service_unavailable")) })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		fireEvent.click(screen.getByRole("button", { name: "Refresh" }))
		expect(await screen.findByText("The last refresh failed; what follows is the state read before.")).toBeTruthy()
		expect(screen.getByTestId("instance-si_1")).toBeTruthy()
	})

	it("applies one admission event to the resume buttons of every listed stopped instance", () => {
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: {}, requires_confirmation: true, danger: "normal",
			blocked: { code: "instance_limit_reached", parameters: { limit: 1, instance_ids: ["si_1"] } } }
		const stopped = (id: string) => ({ ...snapshot().instances[0], instance_id: id, desired: { state: "stopped" as const }, actual: object("stopped", [resume]) })
		let state = applySnapshot(emptyTradingState, { ...snapshot(5), instances: [snapshot().instances[0], stopped("si_2"), stopped("si_3")] })
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 6, event_type: "instance.admission_changed", ts: "",
			payload: { resume_blocked: null, instance_ids: ["si_2", "si_3", "si_gone"] } })
		const blockedOf = (id: string) => state.accounts[KEY].instances[id].actual.actions.find((item) => item.action === "resume")?.blocked
		expect([blockedOf("si_2"), blockedOf("si_3")]).toEqual([null, null])
		expect(state.accounts[KEY].instances.si_1.actual.actions).toEqual([stop])
		expect(state.accounts[KEY].activity).toEqual([])  // not an activity line
	})

	it("says a failed strategy holds the slot, not that it is still running", async () => {
		const holders = [{ instance_id: "si_1", strategy: "trend-alpha", state: "failed" }]
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_2" }, requires_confirmation: true, danger: "normal",
			blocked: { code: "instance_limit_reached", parameters: { limit: 1, instance_ids: ["si_1"], holders } } }
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, instances: [current.instances[0], { ...current.instances[0], instance_id: "si_2",
				desired: { state: "stopped", stop_policy: "keep" }, actual: object("stopped", [resume], { code: "closed", parameters: {} }) }] }) })
		await renderPage()
		fireEvent.click(await screen.findByRole("button", { name: /^Stopped/ }))
		const hint = within(await screen.findByTestId("instance-si_2")).getByTestId("blocked-hint").textContent
		expect(hint).toBe("A trading account can run only 1 strategy at a time, and \"Trend Alpha\" has failed but still holds the slot. Stop it before resuming this strategy.")
	})

	it("tells two instances of one strategy version apart by their short code and deploy time", async () => {
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_2" }, requires_confirmation: true, danger: "normal",
			blocked: { code: "instance_limit_reached", parameters: { limit: 1, instance_ids: ["si_1"] } } }
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(),
			"trading.state.get": () => ({ ...current, instances: [
				{ ...current.instances[0], short_code: "dyftga", created_at: "2026-09-27T10:00:00Z" },
				{ ...current.instances[0], instance_id: "si_2", short_code: "ua0q2s", created_at: "2026-09-26T10:00:00Z",
					desired: { state: "stopped", stop_policy: "flatten" }, actual: object("stopped", [resume], { code: "flattened", parameters: {} }) }] }) })
		await renderPage()
		const running = await screen.findByTestId("instance-si_1")
		expect(running.querySelector("h2")?.textContent).toContain("Trend Alpha #dyftga")
		expect(within(running).getByTestId("instance-deployed").textContent).toContain("deployed")
		// The owner column names the same instance the card does.
		const positions = (await screen.findByRole("heading", { name: "Open positions" })).closest(".runtime-table") as HTMLElement
		await waitFor(() => expect(positions.textContent).toContain("Trend Alpha #dyftga"))
		fireEvent.click(await screen.findByRole("button", { name: /^Stopped/ }))
		const stopped = await screen.findByTestId("instance-si_2")
		expect(stopped.querySelector("h2")?.textContent).toContain("Trend Alpha #ua0q2s")
		// The slot hint names the other instance, not one that reads like this card.
		expect(within(stopped).getByTestId("blocked-hint").textContent).toContain("\"Trend Alpha #dyftga\" is still running")
	})

	it("keeps the plain strategy name while only one instance of it is listed", async () => {
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, instances: [{ ...current.instances[0], short_code: "dyftga" }] }) })
		await renderPage()
		const card = await screen.findByTestId("instance-si_1")
		expect(card.querySelector("h2")?.textContent).not.toContain("#")
		expect(within(card).queryByTestId("instance-deployed")).toBeNull()  // an older Runtime sends no created_at
	})

	it("runs an offered action for its account after the Host's confirmation", async () => {
		setConfirmationHandler(async () => true)
		const stopped = vi.fn((_args: Record<string, unknown>) => ({ command_id: "cmd_1" }))
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(), "trading.instance.stop": needsConfirmation(stopped) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Stop (keep positions)" }))
		await waitFor(() => expect(stopped).toHaveBeenCalledOnce())
		const args = stopped.mock.calls[0][0]
		expect(args).toMatchObject({ instance_id: "si_1", stop_policy: "keep", venue: "BINANCE", mode: "demo" })
		expect(args).not.toHaveProperty("trading_account_key")
		expect(String(args.idempotency_key)).toMatch(/^stop-/)
	})

	it("applies live events from the cursor and reloads the snapshot on resync", async () => {
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot() })
		await renderPage()
		await screen.findByTestId("instance-si_1")
		const source = FakeEventSource.last!
		const stopping = { ...snapshot().instances[0], actual: object("stopping") }
		act(() => source.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 4, event_type: "instance.state_changed", ts: "", payload: stopping }))
		expect(within(screen.getByTestId("instance-si_1")).getByText("Stopping")).toBeTruthy()
		act(() => source.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 4, event_type: "instance.state_changed", ts: "",
			payload: { ...stopping, actual: object("failed") } }))
		expect(within(screen.getByTestId("instance-si_1")).queryByText("Failed")).toBeNull()
		const before = host.operations().filter((operation) => operation === "trading.state.get").length
		act(() => source.emit("trading.resync", { trading_account_key: KEY, reason: "overflow" }))
		await waitFor(() => expect(host.operations().filter((operation) => operation === "trading.state.get").length).toBe(before + 1))
	})

	const asOrder = (fill: { commission?: string | null } & Record<string, unknown>) =>
		({ ...fill, client_order_id: null, commissions: fill.commission ? [fill.commission] : null, fills: [fill] })

	it("pages orders newest first and reloads the first page when a fill is recorded", async () => {
		const fill = (id: number) => ({ trade_id: `t${id}`, instrument_id: "BTCUSDT-PERP.BINANCE", side: "BUY", quantity: "0.001",
			price: String(60000 + id), commission: "0.01", ts_event: "2026-09-28T00:00:00Z", instance_id: "si_1" })
		let newest = 25
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.fills.list": (args) => {
				const offset = Number(args.offset)
				const items = Array.from({ length: newest }, (_, index) => asOrder(fill(newest - index))).slice(offset, offset + Number(args.limit))
				return { items, has_more: offset + Number(args.limit) < newest, offset }
			} })
		await renderPage()
		await openTab(/^Recent fills/)
		const fills = await screen.findByRole("region", { name: "Recent fills" })
		await waitFor(() => expect(within(fills).getByText("60,025")).toBeTruthy())
		fireEvent.click(within(fills).getByRole("button", { name: "Next" }))
		await waitFor(() => expect(within(fills).getByText("60,015")).toBeTruthy())
		expect(within(fills).queryByText("60,005")).toBeNull()  // ten orders per page
		expect(host.calls.filter((call) => call.operation === "trading.fills.list")
			.map((call) => [call.args.offset, call.args.limit, call.args.group])).toEqual([[0, 10, "order"], [10, 10, "order"]])
		fireEvent.click(within(fills).getByRole("button", { name: "Previous" }))
		await waitFor(() => expect(within(fills).getByText("60,025")).toBeTruthy())
		newest = 26
		act(() => FakeEventSource.last!.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 4, event_type: "fill.recorded",
			ts: "", payload: fill(26) }))
		await waitFor(() => expect(within(fills).getByText("60,026")).toBeTruthy())
		const listed = () => host.calls.filter((call) => call.operation === "trading.fills.list").length
		const beforeCorrection = listed()
		act(() => FakeEventSource.last!.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 5,
			event_type: "fill.commission_corrected", ts: "", payload: { venue: "BINANCE" } }))
		await waitFor(() => expect(listed()).toBe(beforeCorrection + 1))
	})

	it("names a fill's order type and says unknown when it cannot be recovered", async () => {
		const fill = (id: string, orderType: string | null) => ({ trade_id: id, instrument_id: "BTCUSDT-PERP.BINANCE", side: "BUY",
			quantity: "0.001", price: "60000", commission: "0.01", ts_event: "2026-09-28T00:00:00Z", instance_id: "si_1",
			order_type: orderType, liquidity_side: "TAKER" })
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.fills.list": () => ({ items: [fill("t1", "MARKET"), fill("t2", "LIMIT"), fill("t3", null)].map(asOrder), has_more: false, offset: 0 }) })
		await renderPage()
		await openTab(/^Recent fills/)
		const fills = await screen.findByRole("region", { name: "Recent fills" })
		const types = within(fills).getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell")[3].textContent)
		expect(types).toEqual(["Market", "Limit", "Unknown"])
	})

	it("shows the closed position's P&L on the order that closed it once the position is closed", async () => {
		const open = { trade_id: "t1", instrument_id: "ETHUSDT-PERP.BINANCE", side: "BUY", quantity: "0.019", price: "2530.71",
			commission: "0.0192334 USDT", ts_event: "2026-10-08T13:08:01Z", instance_id: "si_1" }
		const close = { ...open, trade_id: "t2", side: "SELL", price: "2530.96", commission: "0.00961764 USDT", ts_event: "2026-10-08T13:08:03Z" }
		let closed = false
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.fills.list": () => ({ items: [closed ? asOrder({ ...close, realized_pnl: "-0.02410104", realized_currency: "USDT" }) : asOrder(close),
				asOrder(open)], has_more: false, offset: 0 }) })
		await renderPage()
		await openTab(/^Recent fills/)
		const fills = await screen.findByRole("region", { name: "Recent fills" })
		expect(within(fills).getByRole("columnheader", { name: "Closed P&L" })).toBeTruthy()
		await waitFor(() => expect(within(fills).getByText("2,530.96")).toBeTruthy())
		expect(within(fills).getAllByText("—").length).toBeGreaterThanOrEqual(2)  // no P&L on either fill yet
		closed = true  // Nautilus reports the close after its fill
		act(() => FakeEventSource.last!.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 4, event_type: "position.closed",
			ts: "", payload: { position_id: "P-1", instrument_id: "ETHUSDT-PERP.BINANCE", realized_pnl: "-0.02410104", currency: "USDT",
				closing_trade_id: "t2" } }))
		await waitFor(() => expect(within(fills).getByText("-0.0241 USDT")).toBeTruthy())
		expect(screen.queryByText(/position\.closed/)).toBeNull()  // not an activity line
	})

	it("lists an order filled in several fills as one row that opens to its fills (EP-516)", async () => {
		const parts = Array.from({ length: 10 }, (_, index) => ({ trade_id: `c${9 - index}`, instrument_id: "BTC_USDT-PERP.GATEIO",
			side: "BUY", quantity: "13.6", price: String(89909 - index), commission: "0.1 USDT", ts_event: "2026-11-16T03:10:00Z",
			instance_id: "si_1", order_type: "MARKET", liquidity_side: "TAKER",
			realized_pnl: index === 0 ? "9.3" : null, realized_currency: index === 0 ? "USDT" : null }))
		const order = { ...parts[0], client_order_id: "O-CLOSE", quantity: "136.0", price: "89904.5", commissions: ["1.0 USDT"], fills: parts }
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.fills.list": () => ({ items: [order], has_more: false, offset: 0 }) })
		await renderPage()
		await openTab(/^Recent fills/)
		const fills = await screen.findByRole("region", { name: "Recent fills" })
		await waitFor(() => expect(within(fills).getByText("89,904.5")).toBeTruthy())
		const [, row] = within(fills).getAllByRole("row")
		expect(within(row).getAllByRole("cell").slice(4, 9).map((cell) => cell.textContent))
			.toEqual(["136", "89,904.5", "Taker", "1 USDT", "+9.3 USDT"])
		expect(within(fills).getAllByRole("row")).toHaveLength(2)  // the header and the order
		const toggle = within(fills).getByRole("button", { name: "10 fills" })
		expect(toggle.getAttribute("aria-expanded")).toBe("false")
		fireEvent.click(toggle)
		expect(toggle.getAttribute("aria-expanded")).toBe("true")
		const details = within(fills).getAllByRole("row").slice(2)
		expect(details.map((detail) => within(detail).getAllByRole("cell")[5].textContent))
			.toEqual(["89,909", "89,908", "89,907", "89,906", "89,905", "89,904", "89,903", "89,902", "89,901", "89,900"])
		expect(within(fills).getAllByText("+9.3 USDT")).toHaveLength(1)  // the P&L is the order's, not added again below it
		fireEvent.click(toggle)
		expect(within(fills).getAllByRole("row")).toHaveLength(2)
	})

	it("reports a stopped trading service", async () => {
		stubOperations({ "trading.service.status": () => { throw new Error("trading_service_unavailable") } })
		await renderPage()
		expect(await screen.findByText("The trading service is not running, so strategies cannot trade.")).toBeTruthy()
	})

	it("says the trading service is busy instead of offering to start it", async () => {
		stubOperations({ "trading.service.status": () => { throw new Error("trading_service_busy") } })
		await renderPage()
		expect(await screen.findByText("The trading service is busy. Try again in a moment.")).toBeTruthy()
		expect(screen.queryByText("The trading service is not running, so strategies cannot trade.")).toBeNull()
		expect(screen.queryByRole("button", { name: "Start trading service" })).toBeNull()
	})

	it("starts a stopped trading service after the Host's confirmation", async () => {
		setConfirmationHandler(async () => true)
		let running = false
		const started = vi.fn((_args: Record<string, unknown>) => { running = true; return { service: { tradingd: "running" } } })
		stubOperations({ "trading.service.status": () => { if (!running) throw new Error("trading_service_unavailable"); return { ...service, engines: [] } },
			"trading.service.start": needsConfirmation(started) })
		await renderPage()
		fireEvent.click(await screen.findByRole("button", { name: "Start trading service" }))
		await waitFor(() => expect(started).toHaveBeenCalledWith({}))
		await waitFor(() => expect(screen.queryByRole("button", { name: "Start trading service" })).toBeNull())
	})

	it("offers the supervisor's restart for an engine that does not respond", async () => {
		setConfirmationHandler(async () => true)
		const restart = { action: "restart_trading_service", operation: "trading.service.restart", arguments: {}, requires_confirmation: true, danger: "normal" }
		const restarted = vi.fn((_args: Record<string, unknown>) => ({ service: {} }))
		const frozen = { ...service, engines: [{ ...service.engines[0], process: "unresponsive", actions: [restart] }] }
		stubOperations({ "trading.service.status": () => frozen, "trading.state.get": () => { throw new Error("engine_unavailable") },
			"trading.service.restart": needsConfirmation(restarted) })
		await renderPage()
		const alerts = await screen.findByRole("region", { name: "Trading engines needing attention" })
		expect(within(alerts).getByText("Not responding")).toBeTruthy()
		fireEvent.click(within(alerts).getByRole("button", { name: "Restart trading service" }))
		await waitFor(() => expect(restarted).toHaveBeenCalledWith({}))
	})

	it("sends the user to credentials when the engine asks for them", async () => {
		const restore = { action: "restore_credentials", operation: "credentials.list", arguments: {}, requires_confirmation: false, danger: "normal" }
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...snapshot(), engine: object("failed", [restore], { code: "venue_account_mismatch", parameters: {} }) }) })
		const onNavigate = await renderPage()
		expect(await screen.findByText("The credentials belong to a different exchange account.")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Fix credentials" }))
		expect(onNavigate).toHaveBeenCalledWith("credentials", { venue: "BINANCE", mode: "demo" })
	})

	it("explains a frozen dYdX account mismatch without offering an account rebind", async () => {
		const restart = { action: "restart_engine", operation: "trading.engine.restart", arguments: {}, requires_confirmation: true, danger: "normal" }
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...snapshot(), engine: object("failed", [restart], { code: "dydx_account_identity_mismatch", parameters: {} }) }) })
		await renderPage()
		expect(await screen.findByText(/account wallet, signing wallet or subaccount differs from the confirmed identity/)).toBeTruthy()
		expect(await screen.findByText(/Restore the original credentials, restart the engine, then retry the instance/)).toBeTruthy()
		expect(screen.queryByRole("button", { name: /rebind/i })).toBeNull()
	})

	it("shows when the account was last reconciled and whether the exchange state was confirmed", async () => {
		// The three states share a fixed clock, so async rendering that crosses a second boundary does not make the relative-time assertions flaky.
		const clock = vi.spyOn(Date, "now").mockReturnValue(Date.now())
		onTestFinished(() => clock.mockRestore())
		const at = new Date(Date.now() - 32_000).toISOString()
		const cases = [[{ healthy: true, stale: false }, "OK"], [{ healthy: false, stale: false }, "could not confirm the exchange state"],
			[{ healthy: true, stale: true }, "overdue"]] as const
		for (const [status, result] of cases) {
			stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
				"trading.market.get": () => ({ ...market(), reconcile: { at, ...status } }), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
				"trading.events.list": () => ({ events: [{ seq: 2, type: "reconcile.completed", ts: "2026-09-28T00:30:00Z", payload: { healthy: false } }] }) })
			await renderPage()
			if (result === "OK") {
				expect(await screen.findByText("Last reconciled 32 seconds ago · OK")).toBeTruthy()
			} else {
				expect(await screen.findByText("Last checked 32 seconds ago")).toBeTruthy()
				expect(screen.getByRole("button", { name: "View account logs" })).toBeTruthy()
			}
			await openTab(/^Runtime activity/)
			expect(await screen.findByText(/Reconciliation could not confirm the exchange state/)).toBeTruthy()
			cleanup()
		}
	})

	it("treats an unverified dYdX demo snapshot as unknown instead of an empty position", async () => {
		const at = new Date().toISOString()
		const current = snapshot()
		let verified = false
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...current, venue: "DYDX" }),
			"trading.market.get": () => verified ? { ...market(), reconcile: { at, healthy: true, stale: false } } :
				({ ...market(), positions: [], account: { rows: [], stale: true, read_at: null },
				reconcile: { at, healthy: false, stale: true, problem: { step: "account_snapshot", code: "snapshot_unavailable", detail: "dYdX 单笔模拟账户和持仓尚未核验" } } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		const message = "The dYdX demo account balance and positions have not been verified. The current holdings are unknown."
		await waitFor(() => expect(screen.getAllByText(message).length).toBeGreaterThan(0))
		const instance = screen.getByTestId("instance-si_1")
		expect(within(instance).getByTestId("instance-money").textContent).toContain("Open positions—")
		expect(screen.getByRole("tab", { name: /^Open positions/ }).textContent).toContain("—")
		expect(screen.queryByText("No open positions.")).toBeNull()
		await openTab(/^Accounts/)
		expect(screen.getAllByText(message).length).toBeGreaterThan(0)
		expect(screen.queryByText("No account balances reported.")).toBeNull()
		// The verification result can only come from market.get; real data is shown again only after the next foreground poll.
		verified = true
		await waitFor(() => expect(screen.queryByText(message)).toBeNull(), { timeout: 5000 })
		await openTab(/^Open positions/)
		expect(screen.getByRole("tab", { name: /^Open positions/ }).textContent).toContain("1")
	})

	it("shows the last successful dYdX demo query without displaying old balances", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => ({ ...market(false), positions: [],
				account: { rows: [], read_at: null, stale: true, last_success_at: at },
				reconcile: { at, healthy: false, stale: true,
					problem: { step: "account_snapshot", code: "readonly_timeout", diagnostic_ref: "1234abcd" } } }),
			"trading.intents.list": () => ({ items: [] }), "trading.fills.list": () => ({ items: [] }) })
		await renderPage()
		await openTab(/^Accounts/)
		expect(await screen.findByText(/Last successful account query:/)).toBeTruthy()
		expect(screen.getAllByText(/current positions remain unverified/).length).toBeGreaterThan(0)
		expect(screen.queryByText("1000 USDT")).toBeNull()
	})

	it("keeps the normal empty position display for another exchange", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), positions: [], account: { rows: [], stale: true, read_at: null },
				reconcile: { at, healthy: false, stale: true, problem: { step: "account_snapshot", code: "snapshot_unavailable" } } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText("No open positions.")).toBeTruthy()
		expect(screen.queryByText(/dYdX demo account balance and positions have not been verified/)).toBeNull()
	})

	it("does not treat a disconnected dYdX execution stream as an empty position", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => ({ ...market(), positions: [], account: { rows: [], stale: true, read_at: null },
				reconcile: { at, healthy: false, stale: true, problem: { step: "connection", code: "execution_disconnected" } } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		await screen.findAllByText(/The dYdX demo account balance and positions have not been verified/)
		expect(screen.getByRole("tab", { name: /^Open positions/ }).textContent).toContain("—")
		expect(screen.queryByText("No open positions.")).toBeNull()
	})

	it("shows unknown holdings before the dYdX market view can be read", async () => {
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => { throw new Error("offline") },
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		await screen.findAllByText(/The dYdX demo account balance and positions have not been verified/)
		expect(screen.getByRole("tab", { name: /^Open positions/ }).textContent).toContain("—")
		expect(within(screen.getByTestId("instance-si_1")).getByTestId("instance-money").textContent).toContain("Open positions—")
		expect(screen.queryByText("No open positions.")).toBeNull()
	})

	it("labels the dYdX idle account response as read-only and ownership unverified", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => ({ ...market(), reconcile: null,
				readonly: { source: "dydx_testnet_indexer", response_age_seconds: null, indexer_height: 123 },
				account: { rows: [{ currency: "USDC", total: "100", free: "90", margin_used: null, unrealized_pnl: null }], read_at: at, stale: true } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText(/Single read-only dYdX testnet Indexer response/)).toBeTruthy()
		expect(screen.getByText(/Exchange response cache age is unknown/)).toBeTruthy()
		expect(screen.getByText("Ownership unverified")).toBeTruthy()
	})

	it("shows a degraded dYdX account snapshot without assigning it to the strategy", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => ({ ...market(),
				positions: [{ instrument_id: "BTC-USD-PERP.DYDX", instance_id: null, side: "LONG", quantity: "0.0221",
					avg_px_open: "45216", mark_price: null, unrealized_pnl: null, currency: "USDC", ts_opened: null }],
				reconcile: { at, healthy: false, stale: true, problem: { step: "account_snapshot", code: "snapshot_unavailable" } },
				readonly: { source: "dydx_testnet_indexer", response_age_seconds: 1, indexer_height: 123 },
				account: { rows: [{ currency: "USDC", total: "100", free: "90", margin_used: null, unrealized_pnl: null }], read_at: at, stale: false } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText(/Single read-only dYdX testnet Indexer response/)).toBeTruthy()
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getByTestId("instance-money").textContent).toContain("Open positions—")
		expect(screen.getByRole("tab", { name: /^Open positions/ }).textContent).toContain("1")
		expect(screen.getByText("0.0221")).toBeTruthy()
		expect(screen.getByText("Ownership unverified")).toBeTruthy()
		await openTab(/^Accounts/)
		expect(screen.getByText("100")).toBeTruthy()
		expect(screen.getByText("90")).toBeTruthy()
	})

	it("does not claim that an idle read-only dYdX account has no exchange orders", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX", engine: object("standby"), instances: [], exposures: [], open_intents: [] }),
			"trading.market.get": () => ({ ...market(false), positions: [], reconcile: null,
				readonly_snapshot: { state: "available" },
				readonly: { source: "dydx_testnet_indexer", response_age_seconds: 1, indexer_height: 123 },
				account: { rows: [{ currency: "USDC", total: "100", free: "90", margin_used: null, unrealized_pnl: null }], read_at: at, stale: false } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText("Idle · Read-only snapshot")).toBeTruthy()
		expect(screen.queryByText("Reconcile retrying")).toBeNull()
		expect(await screen.findByText(/has no deployed strategy; exchange orders have not been verified/)).toBeTruthy()
		expect(screen.queryByText(/has no deployed strategy, position or order/)).toBeNull()
		expect(screen.getByRole("tab", { name: /^Open orders/ }).textContent).toContain("—")
		await openTab(/^Open orders/)
		expect(screen.getByText("Exchange orders have not been verified; only local order records are shown here.")).toBeTruthy()
		expect(screen.queryByText("No open orders.")).toBeNull()
	})

	it("reports an idle dYdX read-only timeout without an execution reconciliation alarm", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX", engine: object("standby"), instances: [], exposures: [], open_intents: [] }),
			"trading.market.get": () => ({ ...market(false), positions: [], reconcile: null,
				account: { rows: [], stale: true, read_at: null, last_success_at: at },
				readonly_snapshot: { state: "failed",
					problem: { step: "account_snapshot", code: "readonly_timeout", diagnostic_ref: "1234abcd" } } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText("Read-only account query failed")).toBeTruthy()
		expect(screen.getByText("readonly_timeout")).toBeTruthy()
		expect(screen.getByText(/1234abcd/)).toBeTruthy()
		expect(screen.queryByText("Reconcile retrying")).toBeNull()
		expect(screen.queryByText("No open positions.")).toBeNull()
		await openTab(/^Accounts/)
		expect(await screen.findByText(/Last successful account query:/)).toBeTruthy()
	})

	it("keeps the actual dYdX reconciliation alarm alongside a successful read-only snapshot", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX" }),
			"trading.market.get": () => ({ ...market(), positions: [],
				reconcile: { at, healthy: false, stale: true, problem: { step: "connection", code: "execution_disconnected",
					diagnostic_ref: "1234abcd", detail: "private stream disconnected" } },
				readonly_snapshot: { state: "available" },
				readonly: { source: "dydx_testnet_indexer", response_age_seconds: 1, indexer_height: 123 } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText(/Single read-only dYdX testnet Indexer response/)).toBeTruthy()
		expect(screen.getByText(/Order connection is lost/)).toBeTruthy()
		expect(screen.getByText("Reconcile retrying")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Show diagnostic details" }))
		expect(screen.getByText("execution_disconnected")).toBeTruthy()
		expect(screen.getByText("1234abcd")).toBeTruthy()
		expect(screen.getByText("private stream disconnected")).toBeTruthy()
	})

	it("shows pending dYdX trade reconciliation while the first snapshot is loading", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX", engine: object("syncing") }),
			"trading.market.get": () => ({ ...market(false), positions: [], account: { rows: [], stale: true, read_at: null },
				readonly_snapshot: { state: "loading" }, reconcile: { at, healthy: false, stale: true, pending: true,
					problem: { step: "account_snapshot", code: "snapshot_unavailable", detail: "Recovery evidence is pending" } } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect(await screen.findByText("Waiting for trade reconciliation")).toBeTruthy()
		expect(screen.getByText("Reading account snapshot")).toBeTruthy()
		expect(screen.queryByText("Reconcile retrying")).toBeNull()
		fireEvent.click(screen.getByRole("button", { name: "Show diagnostic details" }))
		expect(screen.getByText("Recovery evidence is pending")).toBeTruthy()
		expect(screen.queryByText("snapshot_unavailable")).toBeNull()
	})

	it("keeps local orders visible without treating them as the exchange total", async () => {
		const at = new Date().toISOString()
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX", instances: [], exposures: [],
				open_intents: [{ intent_id: "local-1", instrument_id: "BTC-USD-PERP.DYDX", side: "BUY", state: "accepted", quantity: "0.25" }] }),
			"trading.market.get": () => ({ ...market(false), positions: [], reconcile: null,
				readonly: { source: "dydx_testnet_indexer", response_age_seconds: 1, indexer_height: 123 },
				account: { rows: [], read_at: at, stale: false } }),
			"trading.events.list": () => ({ events: [] }) })
		await renderPage()
		expect((await screen.findByRole("tab", { name: /^Open orders/ })).textContent).toContain("—")
		await openTab(/^Open orders/)
		expect(await screen.findByText("Exchange orders have not been verified; only local order records are shown here.")).toBeTruthy()
		expect(screen.getByText("0.25")).toBeTruthy()
	})

	it("says why a reconciliation was unhealthy, with the reference of its log line", async () => {
		const at = new Date(Date.now() - 32_000).toISOString()
		const problem = { step: "account_read", stage: "running", code: "network_unreachable", venue_code: null,
			detail: "HttpError: error sending request for url (https://www.okx.com/api/v5/account/balance)", diagnostic_ref: "0a1b2c3d" }
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => ({ ...market(), reconcile: { at, healthy: false, stale: false, problem } }),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [{ seq: 2, type: "reconcile.completed", ts: "2026-09-28T00:30:00Z",
				payload: { healthy: false, problem: { ...problem, diagnostic_ref: "99999999" } } }] }) })
		await renderPage()
		expect(await screen.findByText(/Account balance read failed; the exchange state cannot currently be confirmed/)).toBeTruthy()
		expect(screen.queryByText(problem.detail)).toBeNull()
		fireEvent.click(screen.getByRole("button", { name: "Show diagnostic details" }))
		expect(screen.getByText(problem.detail)).toBeTruthy()
		expect(screen.getByText("0a1b2c3d")).toBeTruthy()
		expect(screen.getByText("Check your network, VPN or system proxy.")).toBeTruthy()
		await openTab(/^Runtime activity/)
		expect(await screen.findByText(/Reconciliation could not confirm the exchange state · Account balance read failed: .*99999999/)).toBeTruthy()
	})

	it("groups activity by day, folds an update's connection changes into one line and loads earlier pages", async () => {
		const noon = (days: number, seconds = 0) => {
			const date = new Date()
			date.setDate(date.getDate() + days)
			date.setHours(12, 0, seconds, 0)
			return date.toISOString()
		}
		const engine = (seq: number, seconds: number, state: string, reason: string | null = null) => ({ seq, type: "engine.state_changed",
			ts: noon(0, seconds), payload: object(state, [], reason ? { code: reason, parameters: {} } : null) })
		const latest = [
			{ seq: 5, type: "intent.changed", ts: noon(-1), payload: { state: "rejected", side: "SELL", quantity: "0.02", instrument_id: "BTCUSDT-PERP.BINANCE" } },
			engine(6, 0, "draining"), engine(7, 1, "standby"), engine(8, 1, "standby", "upgrade_pending"), engine(9, 3, "standby")]
		const earlier = [{ seq: 2, type: "fill.recorded", ts: noon(-3),
			payload: { side: "BUY", quantity: "0.010", instrument_id: "BTCUSDT-PERP.BINANCE", price: "60000" } }]
		const host = stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(9),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": ({ before_seq }) => before_seq === 10 ? { events: latest, has_more: true } : { events: earlier, has_more: false } })
		await renderPage()
		await openTab(/^Runtime activity/)
		const list = await screen.findByRole("generic", { name: "Runtime activity" }) as HTMLElement
		const update = await within(list).findByText(/AlgoRover update · Exchange connection: Finishing → Standby$/)
		expect(update.className).toContain("text-muted-foreground")
		expect(within(list).getAllByText(/Exchange connection/)).toHaveLength(1)
		expect(within(list).getByText(/Order Rejected: Sell 0.02 BTCUSDT Perp/).className).toContain("text-negative")
		expect(within(list).getAllByRole("heading", { level: 4 }).map((item) => item.textContent)).toEqual(["Today", "Yesterday"])
		fireEvent.click(within(list).getByRole("button", { name: "Load earlier activity" }))
		expect(await within(list).findByText(/Filled: Buy 0.01 BTCUSDT Perp @ 60,000/)).toBeTruthy()
		expect(host.calls.filter((call) => call.operation === "trading.events.list").map((call) => call.args.before_seq)).toEqual([10, 5])
		await waitFor(() => expect(within(list).queryByRole("button", { name: "Load earlier activity" })).toBeNull())
	})

	it("shows an order the exchange no longer has as being checked, and its conclusion with the reason", async () => {
		// EP-601: the engine counts healthy cycles the exchange says it has no such order, then cancels it.
		const order = { intent_id: "oi_stop", instrument_id: "BTCUSDT-PERP.BINANCE", side: "SELL", order_type: "STOP_MARKET",
			quantity: "0.02", state: "accepted", absent_cycles: 2 }
		const events = [
			{ seq: 4, type: "intent.changed", ts: new Date().toISOString(), payload: { ...order, absent_cycles: 1, absence_check: true } },
			{ seq: 5, type: "intent.changed", ts: new Date().toISOString(),
				payload: { ...order, state: "cancelled", absent_cycles: 0, reason: "not_found_at_venue" } }]
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => ({ ...snapshot(5), open_intents: [order] }),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events, has_more: false }) })
		await renderPage()
		await openTab(/^Open orders/)
		expect(await screen.findByText("Not found at the exchange, checking (2/3)")).toBeTruthy()
		await openTab(/^Runtime activity/)
		const list = await screen.findByRole("generic", { name: "Runtime activity" }) as HTMLElement
		expect(await within(list).findByText(
			"Order Cancelled: Sell 0.02 BTCUSDT Perp · The exchange had no such order on repeated checks.", { exact: false })).toBeTruthy()
		expect(within(list).queryByText(/Order Open: Sell 0.02/)).toBeNull()  // a check is not an order outcome
	})

	it.each([
		{ venue: "DYDX", mode: "demo", reason: "client_inferred_gtb_expired_no_fills", locale: "en" as const,
			label: "Order Locally determined expired (no fills found)", local: true },
		{ venue: "DYDX", mode: "demo", reason: "client_inferred_gtb_expired_no_fills", locale: "zh-CN" as const,
			label: "订单本地判定已过期（未发现成交）", local: true },
		{ venue: "DYDX", mode: "demo", reason: "ordinary_rejection", locale: "en" as const,
			label: "Order Rejected", local: false },
		{ venue: "DYDX", mode: "demo", reason: "", locale: "en" as const,
			label: "Order Rejected", local: false },
		{ venue: "BINANCE", mode: "demo", reason: "client_inferred_gtb_expired_no_fills", locale: "en" as const,
			label: "Order Rejected", local: false },
		{ venue: "DYDX", mode: "live", reason: "client_inferred_gtb_expired_no_fills", locale: "en" as const,
			label: "Order Rejected", local: false },
	])("labels only dYdX demo local expiry: $venue/$mode/$locale/$reason", async ({ venue, mode, reason, locale, label, local }) => {
		const event = { seq: 3, type: "intent.changed", ts: new Date().toISOString(),
			payload: { state: "rejected", reason, side: "BUY", quantity: "0.01", instrument_id: "BTC-USD-PERP.DYDX" } }
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue, mode }] }),
			"trading.state.get": () => ({ ...snapshot(), venue, mode }), "trading.market.get": () => market(),
			"trading.events.list": () => ({ events: [event], has_more: false }) })
		await initializeI18n(locale)
		render(<LocaleProvider initialLocale={locale}><ToastProvider><ConfirmProvider>
			<TradingPage accountRef={MINE} onNavigate={vi.fn()} strategies={strategies} />
		</ConfirmProvider></ToastProvider></LocaleProvider>)
		const list = await screen.findByRole("tablist", { name: locale === "en" ? "Account data" : "账户数据" })
		fireEvent.mouseDown(within(list).getByRole("tab", { name: locale === "en" ? /^Runtime activity/ : /^运行活动/ }), { button: 0, ctrlKey: false })
		const line = await screen.findByText((content) => content.startsWith(label))
		if (local) expect(line.className.includes("text-destructive")).toBe(false)
		if (local) {
			expect(line.textContent).not.toContain("Rejected")
			expect(line.textContent).not.toContain("拒绝")
			expect(line.textContent).not.toContain(reason)
		} else if (reason) expect(line.textContent).toContain(reason)
	})

	it("removes a locally expired order from open orders and retains its provenance in activity", async () => {
		const intent = { intent_id: "oi_expiring", instrument_id: "BTC-USD-PERP.DYDX", side: "BUY", quantity: "0.01", state: "accepted" }
		stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...snapshot(), venue: "DYDX", open_intents: [intent] }),
			"trading.market.get": () => market(), "trading.events.list": () => ({ events: [], has_more: false }) })
		await renderPage()
		await openTab(/^Open orders/)
		expect(await screen.findByText("0.01")).toBeTruthy()
		// A terminal event stays only in the activity log; the open-orders table must not treat a local inference as an order still on the exchange.
		act(() => FakeEventSource.last!.emit("trading.event", { type: "event", trading_account_key: KEY, seq: 4,
			event_type: "intent.changed", ts: new Date().toISOString(),
			payload: { ...intent, state: "rejected", reason: "client_inferred_gtb_expired_no_fills" } }))
		expect(await screen.findByText("No open orders.")).toBeTruthy()
		await openTab(/^Runtime activity/)
		expect(await screen.findByText(/Order Locally determined expired \(no fills found\)/)).toBeTruthy()
		expect(screen.queryByText(/Order Rejected/)).toBeNull()
	})

	it("says when past activity could not be loaded instead of showing none", async () => {
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => { throw new Error("trading_service_unavailable") } })
		await renderPage()
		await openTab(/^Runtime activity/)
		expect(await screen.findByText("Could not load earlier activity. Refresh the page to try again.")).toBeTruthy()
		expect(screen.queryByText("No recent activity.")).toBeNull()
	})

	it("shows one account at a time: live first, each mode's accounts as cards whichever answers first", async () => {
		const accounts = [["OKX", "demo", 0], ["BINANCE", "demo", 10], ["BINANCE", "live", 30]] as const
		const engines = accounts.map(([venue, mode]) => ({ trading_account_key: `tak_${venue}_${mode}`, account_ref: MINE, venue, mode,
			process: "running", engine: object("ready"), actions: [] }))
		stubOperations({ "trading.service.status": () => ({ ...service, engines }),
			"trading.market.get": () => ({ ...market(false), positions: [] }), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }),
			"trading.state.get": async ({ venue, mode }) => {
				const delay = accounts.find(([v, m]) => v === venue && m === mode)?.[2] ?? 0
				await new Promise((resolve) => setTimeout(resolve, delay))
				return { ...snapshot(), trading_account_key: `tak_${String(venue)}_${String(mode)}`, venue, mode, instances: [], exposures: [] }
			} })
		const onNavigate = await renderPage()
		const sections = () => screen.queryAllByRole("region", { name: /^(BINANCE|OKX) (live|demo)$/ })
		const tiles = () => screen.getAllByTestId(/^account-tile-/).map((tile) => tile.dataset.testid)
		// Nothing runs anywhere: live is shown first, with only its one account.
		await waitFor(() => expect(sections().map((item) => item.getAttribute("aria-label"))).toEqual(["BINANCE live"]))
		expect(tiles()).toEqual(["account-tile-tak_BINANCE_live"])
		expect(await screen.findByTestId("idle-account")).toBeTruthy()
		fireEvent.click(within(screen.getByTestId("idle-account")).getByRole("button", { name: "Test credentials" }))
		expect(onNavigate).toHaveBeenCalledWith("credentials", { venue: "BINANCE", mode: "live" })
		fireEvent.click(screen.getByRole("button", { name: /^Demo/ }))
		await waitFor(() => expect(tiles()).toEqual(["account-tile-tak_BINANCE_demo", "account-tile-tak_OKX_demo"]))
		expect(sections().map((item) => item.getAttribute("aria-label"))).toEqual(["BINANCE demo"])
		fireEvent.click(screen.getByTestId("account-tile-tak_OKX_demo"))
		await waitFor(() => expect(sections().map((item) => item.getAttribute("aria-label"))).toEqual(["OKX demo"]))
		expect(window.localStorage.getItem("algorover.live.selectedAccount")).toBe("tak_OKX_demo")
	})

	it("keeps the remembered account on an ordinary visit, even with a problem elsewhere", async () => {
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [["BITGET", "live"], ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode, venue === "GATEIO" ? object("failed") : undefined) })
		await renderPage()
		expect(await screen.findByText("GATEIO Live needs attention")).toBeTruthy()
		expect(selectedTile()).toBe("account-tile-tak_BITGET_live")
		expect(screen.queryByTestId("instance-si_new")).toBeNull()
	})

	it("tells a stopped account with orders left apart from a running one, and from an idle one", async () => {
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
		const intent = (id: string) => ({ intent_id: id, instance_id: "si_old_GATEIO_live", instrument_id: "HYPE_USDT-PERP.GATEIO", side: "BUY", state: "accepted" })
		stubOperations({ ...stubAccountReads(), "trading.market.get": () => ({ ...market(), positions: [] }),
			"trading.service.status": () => ({ ...service, engines: [["OKX", "live"], ["GATEIO", "live"], ["BITGET", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => venue === "BITGET" ? accountSnapshot(venue, mode, object("running"))
				: venue === "GATEIO" ? { ...accountSnapshot(venue, mode), open_intents: [intent("i1"), intent("i2")] } : accountSnapshot(venue, mode) })
		await renderPage()
		await screen.findByTestId("account-tile-tak_OKX_live")
		const tile = (key: string) => screen.getByTestId(`account-tile-${key}`)
		// Running first, then money left behind, then nothing; the stopped account says what remains instead of looking like it runs.
		expect(screen.getAllByTestId(/^account-tile-/).map((item) => item.dataset.testid))
			.toEqual(["account-tile-tak_BITGET_live", "account-tile-tak_GATEIO_live", "account-tile-tak_OKX_live"])
		expect(tile("tak_BITGET_live").className).toContain("active")
		expect(tile("tak_BITGET_live").textContent).toContain("Running 1")
		expect(tile("tak_GATEIO_live").className).toContain("holding")
		expect(tile("tak_GATEIO_live").className).not.toContain("active")
		expect(tile("tak_GATEIO_live").textContent).toContain("Stopped · 2 orders unverified")
		expect(tile("tak_OKX_live").className).toContain("idle")
		expect(tile("tak_OKX_live").textContent).toContain("Idle")
	})

	it("tells what the platform is still doing apart from what only the user can move", async () => {
		const exposure = (ownership?: string) => ({ ...object("unattributed"), instrument_id: "HYPE_USDT-PERP.GATEIO", instance_id: null,
			position_qty: "1", open_orders: 0, detail: ownership ? { ownership } : {} })
		stubOperations({ ...stubAccountReads(), "trading.market.get": () => ({ ...market(), positions: [] }),
			"trading.service.status": () => ({ ...service, engines: [["OKX", "live"], ["GATEIO", "live"], ["BITGET", "live"], ["BYBIT", "live"], ["BINANCE", "live"], ["HYPERLIQUID", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => {
				// A flatten under way, a flatten the engine gave up on, an engine reconnecting on its own, a position the
				// venue has yet to confirm, a position settled as nobody's, and a strategy simply running.
				if (venue === "OKX") return accountSnapshot(venue, mode, object("flattening"))
				if (venue === "GATEIO") return accountSnapshot(venue, mode, object("flattening", [], { code: "flatten_retry_exhausted", parameters: {} }))
				if (venue === "BITGET") return { ...accountSnapshot(venue, mode, object("pending")), engine: object("connecting", [], { code: "network_unreachable", parameters: {} }) }
				if (venue === "BYBIT") return { ...accountSnapshot(venue, mode), exposures: [exposure("unproven")] }
				if (venue === "BINANCE") return { ...accountSnapshot(venue, mode), exposures: [exposure()] }
				return accountSnapshot(venue, mode, object("running"))
			} })
		await renderPage()
		await screen.findByTestId("account-tile-tak_OKX_live")
		const tile = (key: string) => screen.getByTestId(`account-tile-${key}`)
		// Only the user can move GATEIO and BINANCE: they come first and raise the red count. The platform is busy
		// with BITGET, BYBIT and OKX: amber, named by what it does, never "needs attention".
		expect(screen.getAllByTestId(/^account-tile-/).map((item) => item.dataset.testid)).toEqual([
			"account-tile-tak_BINANCE_live", "account-tile-tak_GATEIO_live", "account-tile-tak_BITGET_live", "account-tile-tak_BYBIT_live",
			"account-tile-tak_OKX_live", "account-tile-tak_HYPERLIQUID_live"])
		expect(screen.getByText("Needs attention 2")).toBeTruthy()
		expect(screen.getByText("In progress 3")).toBeTruthy()
		expect(tile("tak_GATEIO_live").className).toContain("attention")
		expect(tile("tak_GATEIO_live").textContent).toContain("Needs attention")
		expect(tile("tak_BINANCE_live").className).toContain("attention")
		for (const key of ["tak_OKX_live", "tak_BITGET_live", "tak_BYBIT_live"]) {
			expect(tile(key).className).toContain("working")
			expect(tile(key).className).not.toContain("attention")
			expect(tile(key).textContent).not.toContain("Needs attention")
		}
		expect(tile("tak_OKX_live").textContent).toContain("Closing positions")
		expect(tile("tak_BITGET_live").textContent).toContain("Connecting")
		expect(tile("tak_BYBIT_live").textContent).toContain("Confirming position with the exchange")
		expect(tile("tak_HYPERLIQUID_live").className).toContain("active")
		// The alerts above the switcher name only the accounts that need the user.
		expect(screen.getByText("GATEIO Live needs attention")).toBeTruthy()
		expect(screen.queryByText("OKX Live needs attention")).toBeNull()
		expect(screen.queryByText("BITGET Live needs attention")).toBeNull()
	})

	it("counts a failed reconcile cycle as the platform's to redo, not the user's", async () => {
		stubOperations({ ...stubAccountReads(),
			"trading.market.get": () => ({ ...market(), reconcile: { at: "2026-09-28T01:00:00Z", healthy: false, stale: false, problem: { step: "account_read", code: "network_unreachable" } } }),
			"trading.service.status": () => ({ ...service, engines: [["OKX", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode, object("running")) })
		await renderPage()
		const tile = await screen.findByTestId("account-tile-tak_OKX_live")
		expect(tile.className).toContain("working")
		expect(tile.textContent).toContain("Reconcile retrying")
		expect(screen.getByText("In progress 1")).toBeTruthy()
		expect(screen.queryByText(/Needs attention/)).toBeNull()
	})

	it.each([
		["another exchange", "tak_BITGET_live", ["BITGET", "live"], { venue: "GATEIO", mode: "live" }, "tak_GATEIO_live"],
		["the other mode of the exchange", "tak_GATEIO_demo", ["GATEIO", "demo"], { venue: "GATEIO", mode: "live" }, "tak_GATEIO_live"],
		["an exchange named in another case", "tak_BITGET_live", ["BITGET", "live"], { venue: "gateio", mode: "live" }, "tak_GATEIO_live"],
	])("opens a deployment on %s instead of the remembered account", async (_label, remembered, other, target, targetKey) => {
		window.localStorage.setItem(STORED_ACCOUNT, remembered)
		const handled = vi.fn()
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [other, ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode, venue === "GATEIO" && mode === "live"
				? object("failed", [], { code: "connection_failed", parameters: {} }) : undefined) })
		await renderPage(vi.fn(), { focus: { ...target, instanceId: "si_new" }, onFocusHandled: handled })
		// The deployment and why it failed are in view, marked; nothing says the problem is elsewhere.
		const card = await screen.findByTestId("instance-si_new")
		expect(card.getAttribute("aria-current")).toBe("true")
		expect(selectedTile()).toBe(`account-tile-${targetKey}`)
		expect(screen.queryByText(/needs attention$/)).toBeNull()
		// It is now the remembered account, and App's request is answered once.
		expect(window.localStorage.getItem(STORED_ACCOUNT)).toBe(targetKey)
		expect(handled).toHaveBeenCalledOnce()
	})

	it("does not show the remembered account while the deployed one is still loading", async () => {
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
		let finishRead = () => undefined as void
		const gateRead = new Promise<void>((resolve) => { finishRead = resolve })
		const otherRead = vi.fn()
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [["BITGET", "live"], ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": async ({ venue, mode }) => {
				if (venue === "GATEIO") await gateRead
				else otherRead()
				return accountSnapshot(venue, mode, venue === "GATEIO" ? object("pending") : undefined)
			} })
		await renderPage(vi.fn(), { focus: { venue: "GATEIO", mode: "live", instanceId: "si_new" } })
		await waitFor(() => expect(otherRead).toHaveBeenCalled())
		await new Promise((resolve) => setTimeout(resolve, 20))  // the other account's snapshot is applied
		expect(screen.queryByRole("region", { name: "BITGET live" })).toBeNull()
		expect(screen.queryByText(/^No strategy deployed yet/)).toBeNull()
		expect(screen.getByText("Loading…")).toBeTruthy()
		finishRead()
		expect(await screen.findByTestId("instance-si_new")).toBeTruthy()
		expect(screen.queryByRole("region", { name: "BITGET live" })).toBeNull()
	})

	it("shows the deployed account's read failure there instead of waiting for it", async () => {
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [["BITGET", "live"], ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => {
				return venue === "GATEIO" ? failed("engine_unresponsive") : accountSnapshot(venue, mode)
			} })
		await renderPage(vi.fn(), { focus: { venue: "GATEIO", mode: "live", instanceId: "si_new" } })
		await waitFor(() => expect(selectedTile()).toBe("account-tile-tak_GATEIO_live"))
		expect(screen.queryByRole("region", { name: "BITGET live" })).toBeNull()
	})

	it("leaves the deployed account when the user picks another, and remembers that choice", async () => {
		window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [["BITGET", "live"], ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode, venue === "GATEIO" ? object("running") : undefined) })
		await renderPage(vi.fn(), { focus: { venue: "GATEIO", mode: "live", instanceId: "si_new" } })
		await screen.findByTestId("instance-si_new")
		fireEvent.click(screen.getByTestId("account-tile-tak_BITGET_live"))
		await waitFor(() => expect(selectedTile()).toBe("account-tile-tak_BITGET_live"))
		expect(window.localStorage.getItem(STORED_ACCOUNT)).toBe("tak_BITGET_live")
		// Going back to it no longer marks the deployment as the thing to look at.
		fireEvent.click(screen.getByTestId("account-tile-tak_GATEIO_live"))
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBeNull()
	})

	it("moves to the deployed account when it is listed only later, unless the user chose one meanwhile", async () => {
		const engines = [engineOf(["BITGET", "live"]), engineOf(["OKX", "live"])]
		const listed = [...engines, engineOf(["GATEIO", "live"])]
		for (const choose of [false, true]) {
			window.localStorage.setItem(STORED_ACCOUNT, "tak_BITGET_live")
			stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines }),
				"trading.state.get": ({ venue, mode }) => accountSnapshot(venue, mode, venue === "GATEIO" ? object("pending") : undefined) })
			await renderPage(vi.fn(), { focus: { venue: "GATEIO", mode: "live", instanceId: "si_new" } })
			// Nothing to wait for yet: the page stays usable on the remembered account.
			await screen.findByRole("region", { name: "BITGET live" })
			await waitFor(() => expect(FakeEventSource.last).not.toBeNull())
			if (choose) fireEvent.click(screen.getByTestId("account-tile-tak_OKX_live"))
			act(() => FakeEventSource.last!.emit("trading.service", { type: "service_event", event_type: "service.engine_changed", ts: "",
				payload: { engines: listed } }))
			await screen.findByTestId("account-tile-tak_GATEIO_live")
			await waitFor(() => expect(selectedTile()).toBe(choose ? "account-tile-tak_OKX_live" : "account-tile-tak_GATEIO_live"))
			cleanup()
		}
	})

	it("moves to an account a conversation link asks for while the page is open", async () => {
		const reads = { ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [["BITGET", "live"], ["GATEIO", "live"]].map(engineOf) }),
			"trading.state.get": ({ venue, mode }: Record<string, unknown>) => {
				const base = accountSnapshot(venue, mode, object("stopped"))
				return venue !== "GATEIO" ? accountSnapshot(venue, mode)
					: { ...base, instances: [...base.instances, { ...base.instances[0], instance_id: "si_running", actual: object("running") }] }
			} }
		window.localStorage.setItem(STORED_ACCOUNT, "tak_GATEIO_live")
		stubOperations(reads)
		await initializeI18n("en")
		const handled = vi.fn()
		const page = (focus: LiveTarget | null) => <LocaleProvider initialLocale="en"><ToastProvider>
			<TradingPage accountRef={MINE} onNavigate={vi.fn()} strategies={strategies} focus={focus} onFocusHandled={handled} /></ToastProvider></LocaleProvider>
		const view = render(page(null))
		await screen.findByTestId("instance-si_running")
		expect(handled).not.toHaveBeenCalled()
		// The same account already shown, at a stopped instance the current group hides.
		view.rerender(page({ venue: "GATEIO", mode: "live", instanceId: "si_new" }))
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBe("true")
		expect(handled).toHaveBeenCalledOnce()
		// Then another account.
		view.rerender(page({ venue: "BITGET", mode: "live", instanceId: null }))
		await waitFor(() => expect(selectedTile()).toBe("account-tile-tak_BITGET_live"))
		expect(window.localStorage.getItem(STORED_ACCOUNT)).toBe("tak_BITGET_live")
	})

	it("opens the stopped group when the instance asked for has stopped", async () => {
		stubOperations({ ...stubAccountReads(), "trading.service.status": () => ({ ...service, engines: [engineOf(["GATEIO", "live"])] }),
			"trading.state.get": ({ venue, mode }) => {
				const base = accountSnapshot(venue, mode, object("stopped"))
				return { ...base, instances: [...base.instances, { ...base.instances[0], instance_id: "si_running", actual: object("running") }] }
			} })
		await renderPage(vi.fn(), { focus: { venue: "GATEIO", mode: "live", instanceId: "si_new" } })
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBe("true")
		expect(screen.queryByTestId("instance-si_running")).toBeNull()
	})

	it("opens on the account that needs the user and keeps a problem elsewhere in sight", async () => {
		const engines = [["BINANCE", "live"], ["OKX", "live"]].map(([venue, mode]) => ({ trading_account_key: `tak_${venue}_${mode}`, account_ref: MINE,
			venue, mode, process: "running", engine: object("ready"), actions: [] }))
		stubOperations({ "trading.service.status": () => ({ ...service, engines }),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [] }),
			"trading.state.get": ({ venue, mode }) => {
				const base = { ...snapshot(), trading_account_key: `tak_${String(venue)}_${String(mode)}`, venue, mode }
				return venue === "OKX"
					? { ...base, instances: [{ ...base.instances[0], instance_id: "si_9", actual: object("failed", [], { code: "connection_failed", parameters: {} }) }], exposures: [] }
					: base
			} })
		await renderPage()
		await screen.findByTestId("instance-si_9")  // the failed account is shown first
		expect(screen.getByText("Needs attention 1")).toBeTruthy()
		expect(screen.getByTestId("account-tile-tak_OKX_live").getAttribute("aria-selected")).toBe("true")
		fireEvent.click(screen.getByTestId("account-tile-tak_BINANCE_live"))
		const alert = await screen.findByText("OKX Live needs attention")
		expect(screen.queryByTestId("instance-si_9")).toBeNull()
		fireEvent.click(within(alert.closest("[role=alert]") as HTMLElement).getByRole("button", { name: "View" }))
		expect(await screen.findByTestId("instance-si_9")).toBeTruthy()
	})

	it("tests the account's API key from a connection failure and shows the exchange's answer", async () => {
		const testKey = { action: "test_credentials", operation: "credentials.test", arguments: {}, requires_confirmation: false, danger: "normal" }
		const host = stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(false),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => ({ ...snapshot(), engine: object("connecting", [testKey], { code: "connection_failed", parameters: {} }) }),
			"credentials.test": () => ({ result: "authentication_failed", balances: [], steps: [
				{ step: "fields", status: "passed" }, { step: "rest", status: "failed", code: "authentication_failed", venue_code: "-2015" }] }) })
		await renderPage()
		fireEvent.click(await screen.findByRole("button", { name: "Test API key" }))
		expect(await screen.findByText("The exchange rejected the key (BINANCE -2015)")).toBeTruthy()
		expect(host.calls.find((call) => call.operation === "credentials.test")?.args).toEqual({ venue: "BINANCE", mode: "demo" })
	})

	it("shows a partial credential check as unverified instead of a failed account", async () => {
		const testKey = { action: "test_credentials", operation: "credentials.test", arguments: {}, requires_confirmation: false, danger: "normal" }
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(false),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => ({ ...snapshot(), engine: object("connecting", [testKey], { code: "connection_failed", parameters: {} }) }),
			"credentials.test": () => ({ result: "partial", balances: [], steps: [
				{ step: "fields", status: "passed" }, { step: "rest", status: "passed" },
				{ step: "permissions", status: "skipped" }, { step: "websocket", status: "skipped" }] }) })
		await renderPage()
		fireEvent.click(await screen.findByRole("button", { name: "Test API key" }))
		expect(await screen.findByText("Partial check: public account read succeeded")).toBeTruthy()
		expect(screen.getByText(/Signing authorization, trading permissions, and the private stream have not been verified/)).toBeTruthy()
	})

	describe.each(["LIGHTER", "KALSHI"])("%s 交易页凭证检查范围", (venue) => {
		it.each([
			{ locale: "en" as const, button: "Test API key", title: "Test passed", scope: "This test does not verify actual order placement." },
			{ locale: "zh-CN" as const, button: "测试 API Key", title: "本次测试通过", scope: "本次测试不验证实际下单能力。" },
			{ locale: "zh-TW" as const, button: "測試 API Key", title: "本次測試通過", scope: "本次測試不驗證實際下單能力。" },
			{ locale: "ko" as const, button: "API 키 테스트", title: "이번 테스트 통과", scope: "이 테스트는 실제 주문 가능 여부를 검증하지 않습니다." },
		].flatMap((language) => ["demo", "live"].map((mode) => ({ ...language, mode }))))
		("$mode/$locale 测试成功时保留一次中性范围说明", async ({ locale, button, title, scope, mode }) => {
			const testKey = { action: "test_credentials", operation: "credentials.test", arguments: {}, requires_confirmation: false, danger: "normal" }
			const host = stubOperations({
				"trading.service.status": () => ({ ...service, engines: [engineOf([venue, mode])] }),
				...stubAccountReads(),
				"trading.state.get": () => ({ ...accountSnapshot(venue, mode), engine: object("connecting", [testKey], { code: "connection_failed", parameters: {} }) }),
				"credentials.test": () => ({ result: "ok", warnings: [{ code: "permissions_unverified" }], steps: [
					{ step: "rest", status: "passed" },
					{ step: "permissions", status: "skipped", code: venue === "LIGHTER" ? "check_not_implemented" : "permission_info_unavailable" },
					{ step: "websocket", status: "passed" }] }),
			})
			await initializeI18n(locale)
			render(<LocaleProvider initialLocale={locale}><ToastProvider><ConfirmProvider>
				<TradingPage accountRef={MINE} onNavigate={vi.fn()} strategies={strategies} />
			</ConfirmProvider></ToastProvider></LocaleProvider>)
			fireEvent.click(await screen.findByRole("button", { name: button }))
			const toast = (await screen.findByText(title)).closest('[role="status"]')!
			expect(within(toast as HTMLElement).getAllByText(scope)).toHaveLength(1)
			expect(toast.getAttribute("aria-live")).toBe("polite")
			expect(host.calls.find((call) => call.operation === "credentials.test")?.args).toEqual({ venue, mode })
		})
	})

	it("shows a stop that ran out of attempts, how far it got, and offers to retry or close instead", async () => {
		const action = (name: string, policy: string, danger = "normal") => ({ action: name, operation: "trading.instance.stop",
			arguments: { instance_id: "si_1", stop_policy: policy }, requires_confirmation: true, danger })
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(false),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => ({ ...current, instances: [{ ...current.instances[0], desired: { state: "stopped", stop_policy: "keep" },
				actual: object("stopping", [action("retry_stop", "keep"), action("stop_flatten", "flatten", "danger")],
					{ code: "stop_retry_exhausted", parameters: { step: "cancel_opening", attempts: 3, detail: "TimeoutError" } }) }] }) })
		await renderPage()
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getByText(
			"Stopping failed after several attempts. · step: cancelling entry orders · failed attempts: 3 (TimeoutError)")).toBeTruthy()
		expect(within(instance).getByRole("button", { name: "Retry stopping" })).toBeTruthy()
		expect(within(instance).getByRole("button", { name: "Stop and close positions" }).className).toContain("bg-[var(--danger)]")
	})

	it("resumes dYdX demo through the normal attended confirmation", async () => {
		const confirmation = vi.fn(async () => true)
		setConfirmationHandler(confirmation)
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "normal" }
		const current = snapshot()
		const host = stubOperations({ "trading.service.status": () => ({ ...service, engines: [{ ...service.engines[0], venue: "DYDX" }] }),
			"trading.state.get": () => ({ ...current, venue: "DYDX", instances: [{ ...current.instances[0], actual: object("stopped", [resume]) }] }),
			"trading.instance.resume": needsConfirmation(() => ({})) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Resume" }))
		await waitFor(() => expect(host.calls.some((call) => call.operation === "trading.instance.resume")).toBe(true))
		const args = host.calls.find((call) => call.operation === "trading.instance.resume")?.args
		expect(args).toMatchObject({ venue: "DYDX", mode: "demo", instance_id: "si_1" })
		expect(args).not.toHaveProperty("dydx_exclusive_operator_confirmed")
		expect(args).not.toHaveProperty("dydx_demo_single_order_confirmed")
		expect(confirmation).toHaveBeenCalledTimes(1)
	})

	it("says a stopping strategy must finish stopping before it can resume", async () => {
		setConfirmationHandler(async () => true)
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "normal" }
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, instances: [{ ...current.instances[0], actual: object("stopped", [resume], { code: "kept", parameters: {} }) }] }),
			"trading.instance.resume": needsConfirmation(() => failed("instance_state_conflict", { parameters: { actual: "stopping" } })) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Resume" }))
		expect(await screen.findByText("The strategy is still stopping. Resume it after it has stopped.")).toBeTruthy()
	})

	it("says a stopped instance's strategy was deleted and offers no resume, after reading the installed list again", async () => {
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "normal" }
		const remove = { action: "delete", operation: "trading.instance.delete", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "danger" }
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, exposures: [], instances: [{ ...current.instances[0], strategy: { slug: "custom-2qb9x3-r2", version: "0.0.2" },
				desired: { state: "stopped" }, actual: object("stopped", [resume, remove]) }] }) })
		await initializeI18n("en")
		const refresh = vi.fn()
		const page = (loaded: boolean) => <LocaleProvider initialLocale="en"><ToastProvider><ConfirmProvider>
			<TradingPage accountRef={MINE} onNavigate={vi.fn()} strategies={strategies} strategiesLoaded={loaded} onRefreshStrategies={refresh} />
		</ConfirmProvider></ToastProvider></LocaleProvider>
		// While the installed list is not read, nothing is said about the strategy and resume stays.
		const view = render(page(false))
		const card = await screen.findByTestId("instance-si_1")
		expect(within(card).getByRole("button", { name: "Resume" })).toBeTruthy()
		expect(within(card).queryByTestId("package-missing")).toBeNull()
		view.rerender(page(true))
		await waitFor(() => expect(within(card).getByTestId("package-missing").textContent).toBe("Strategy deleted"))
		expect(refresh).toHaveBeenCalledTimes(1)
		expect(within(card).queryByRole("button", { name: "Resume" })).toBeNull()
		expect(within(card).getByRole("button", { name: "Delete" })).toBeTruthy()
		expect(within(card).getByText(/was deleted from this device and cannot run again\. Once/)).toBeTruthy()
	})

	it("says the strategy was deleted when the Host refuses a resume because its package is gone", async () => {
		setConfirmationHandler(async () => true)
		const resume = { action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "normal" }
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, instances: [{ ...current.instances[0], actual: object("stopped", [resume]) }] }),
			"trading.instance.resume": needsConfirmation(() => failed("strategy_not_installed")) })
		await renderPage()
		fireEvent.click(within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Resume" }))
		expect(await screen.findByText("This strategy was deleted from this device and cannot run again.")).toBeTruthy()
	})

	it("shows resume disabled with the strategy holding the account's slot, and says so when the engine refuses it", async () => {
		setConfirmationHandler(async () => true)
		const limit = { code: "instance_limit_reached", parameters: { limit: 1, instance_ids: ["si_1"] } }
		const resume = (instanceId: string, blocked: typeof limit | null) => ({ action: "resume", operation: "trading.instance.resume",
			arguments: { instance_id: instanceId }, requires_confirmation: true, danger: "normal", blocked })
		const current = snapshot()
		const stopped = (instanceId: string, blocked: typeof limit | null) => ({ ...current.instances[0], instance_id: instanceId,
			desired: { state: "stopped", stop_policy: "keep" }, actual: object("stopped", [resume(instanceId, blocked)], { code: "closed", parameters: {} }) })
		const resumed = vi.fn(() => failed("instance_limit_reached", { parameters: limit.parameters }))
		stubOperations({ "trading.service.status": () => service,
			"trading.state.get": () => ({ ...current, instances: [current.instances[0], stopped("si_2", limit), stopped("si_3", null)] }),
			"trading.instance.resume": needsConfirmation(resumed) })
		await renderPage()
		const message = "A trading account can run only 1 strategy at a time, and \"Trend Alpha\" is still running or not yet stopped. Stop it before resuming this strategy."
		fireEvent.click(await screen.findByRole("button", { name: /^Stopped/ }))  // stopped strategies are their own group
		const blocked = await screen.findByTestId("instance-si_2")
		expect((within(blocked).getByRole("button", { name: "Resume" }) as HTMLButtonElement).disabled).toBe(true)
		expect(within(blocked).getByTestId("blocked-hint").textContent).toBe(message)
		// A button not refreshed yet still meets the engine's refusal, worded the same way.
		const stale = screen.getByTestId("instance-si_3")
		expect(within(stale).queryByTestId("blocked-hint")).toBeNull()
		fireEvent.click(within(stale).getByRole("button", { name: "Resume" }))
		await waitFor(() => expect(resumed).toHaveBeenCalled())
		expect((await screen.findAllByText(message)).length).toBe(2)
	})

	it("shows a strategy stopped while its close orders wait at the exchange: resume disabled, cancelling them offered", async () => {
		setConfirmationHandler(async () => true)
		const current = snapshot()
		const pending = { code: "close_pending", parameters: {} }
		const actions = [
			{ action: "resume", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true,
				danger: "normal", blocked: pending },
			{ action: "cancel_close", operation: "trading.instance.stop", arguments: { instance_id: "si_1", stop_policy: "keep" },
				requires_confirmation: true, danger: "normal", blocked: null }]
		const stopped = { ...current.instances[0], desired: { state: "stopped", stop_policy: "flatten" },
			actual: object("stopped", actions, { code: "close_pending", parameters: { detail: "BTCUSDT-PERP.BINANCE" } }) }
		const stopCalled = vi.fn((_: Record<string, unknown>) => ({ instance_id: "si_1" }))
		const close = { intent_id: "i1", instance_id: "si_1", instrument_id: "BTCUSDT-PERP.BINANCE", side: "SELL", state: "accepted" }
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(),
			"trading.state.get": () => ({ ...current, instances: [stopped], open_intents: [close] }),
			"trading.instance.stop": needsConfirmation(stopCalled) })
		await renderPage()
		const card = await screen.findByTestId("instance-si_1")
		expect(card.textContent).toContain("The exchange accepted the close orders and is holding them until trading resumes")
		expect(card.textContent).toContain("(BTCUSDT-PERP.BINANCE)")
		expect((within(card).getByRole("button", { name: "Resume" }) as HTMLButtonElement).disabled).toBe(true)
		expect(within(card).getByTestId("blocked-hint").textContent).toContain("Close orders are still waiting at the exchange")
		expect(within(card).queryByRole("button", { name: "Delete" })).toBeNull()
		// The account tile says what the orders left are: close orders the exchange holds, not unverified ones.
		const tile = screen.getAllByTestId(/^account-tile-/)[0]
		expect(tile.textContent).toContain("Stopped · 1 positions · close orders waiting for the open")
		expect(tile.textContent).not.toContain("unverified")
		fireEvent.click(within(card).getByRole("button", { name: "Cancel closing, keep positions" }))
		await waitFor(() => expect(stopCalled).toHaveBeenCalled())
		expect(stopCalled.mock.calls[0][0]).toMatchObject({ instance_id: "si_1", stop_policy: "keep" })
	})

	it("lists a platform close's progress and failure in the activity, not routine commands", async () => {
		const command = (seq: number, name: string, state: string, reason: string | null = null) => ({ seq, type: "command.state_changed",
			ts: "2026-09-28T00:30:00Z", payload: { command_id: `cmd_${seq}`, name, state, reason,
				progress: name === "exposure.flatten" ? { instrument_id: "BTCUSDT-PERP.BINANCE" } : null, updated_at: "2026-09-28T00:30:00Z" } })
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [command(4, "exposure.flatten", "failed", "flatten_wait_timeout"),
				command(3, "exposure.flatten", "failed", "flatten_retry_exhausted"),
				command(2, "exposure.flatten", "executing"), command(1, "instance.set_desired", "applied")] }) })
		await renderPage()
		await openTab(/^Runtime activity/)
		const list = await screen.findByRole("generic", { name: "Runtime activity" }) as HTMLElement
		const failure = await within(list).findByText(/Close the BTCUSDT Perp position: failed · Closing positions failed after several attempts./)
		expect(failure.className).toContain("text-negative")
		// A timeout is a finished request; the copy also says the account is awaiting reconciliation and does not show the failure as a successful close.
		expect(within(list).getByText(/failed · The close request timed out/)).toBeTruthy()
		expect(within(list).getByText(/The account remains reserved until reconciliation/)).toBeTruthy()
		expect(within(list).getByText(/Close the BTCUSDT Perp position: in progress/)).toBeTruthy()
		expect(within(list).queryByText(/Start or stop strategy/)).toBeNull()
	})

	it("shows a close waiting for its second look, then only the confirmed result; unexplained views by what happened", async () => {
		const BTC = "BTCUSDT-PERP.BINANCE", ETH = "ETHUSDT-PERP.BINANCE"
		const facts = (instrument: string, venue: string, expected: string) => ({ instrument_id: instrument, instance_id: "si_1",
			venue_qty: venue, recorded_qty: "0.019", expected_qty: expected })
		const event = (seq: number, type: string, payload: Record<string, unknown>) => ({ seq, type, ts: "2026-10-08T07:30:00Z", payload })
		stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
			"trading.market.get": () => market(), "trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.events.list": () => ({ events: [
				event(6, "reconcile.check", { ...facts(ETH, "0", "0"), result: "pending", explained: true }),
				event(5, "reconcile.discrepancy", { ...facts(BTC, "0", "0.019"), kind: "position_closed_outside_platform" }),
				event(4, "reconcile.check", { ...facts(BTC, "0", "0.019"), result: "pending", explained: false }),
				event(3, "reconcile.check", { ...facts(ETH, "0", "0"), result: "confirmed" }),
				event(2, "reconcile.check", { ...facts(ETH, "0", "0"), result: "pending", explained: true })] }) })
		await renderPage()
		await openTab(/^Runtime activity/)
		const list = await screen.findByRole("generic", { name: "Runtime activity" }) as HTMLElement
		// The latest close is still waiting: a routine line, not a warning.
		const waiting = await within(list).findByText(/ETHUSDT Perp: close sent, waiting for the exchange to confirm it again/)
		expect(waiting.className).toContain("text-muted-foreground")
		// The earlier close was confirmed: its pending line gives way to the result.
		expect(within(list).getAllByText(/ETHUSDT Perp/)).toHaveLength(2)
		expect(within(list).getByText(/ETHUSDT Perp position closed, confirmed by the exchange/)).toBeTruthy()
		const outside = within(list).getByText(/BTCUSDT Perp position was closed outside AlgoRover/)
		expect(outside.className).toContain("text-warning")
		expect(within(list).queryByText(/The exchange reports no BTCUSDT Perp position/)).toBeNull()
		expect(within(list).queryByText(/Reconciliation found a difference/)).toBeNull()
	})

	describe("idempotency keys of repeated actions", () => {
		const stopKeys = async (outcomes: Array<() => unknown>, between: () => void = () => undefined) => {
			setConfirmationHandler(async () => true)
			const keys: string[] = []
			stubOperations({ "trading.service.status": () => service, "trading.state.get": () => snapshot(),
				"trading.instance.stop": needsConfirmation((args) => { keys.push(String(args.idempotency_key)); return outcomes[keys.length - 1]() }) })
			await renderPage()
			for (const [index] of outcomes.entries()) {
				if (index) between()
				const button = within(await screen.findByTestId("instance-si_1")).getByRole("button", { name: "Stop (keep positions)" })
				await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false))
				fireEvent.click(button)
				await waitFor(() => expect(keys).toHaveLength(index + 1))
				await waitFor(() => expect(within(screen.getByTestId("instance-si_1")).getByRole("button", { name: "Stop (keep positions)" })
					.textContent).toBe("Stop (keep positions)"))
			}
			return keys
		}
		const unknown = () => failed("trading_command_outcome_unknown", { effect: "unknown" })
		const applied = () => ({ command: { command_id: "cmd_1", state: "applied" } })

		afterEach(() => vi.restoreAllMocks())

		it("repeats the same key after an unknown outcome", async () => {
			const keys = await stopKeys([unknown, applied])
			expect(keys[1]).toBe(keys[0])
			expect(await screen.findByText("The outcome of the trading command is unknown. Check the Trading page before retrying.")).toBeTruthy()
		})

		it("uses a new key once the command succeeded", async () => {
			const keys = await stopKeys([applied, applied])
			expect(keys[1]).not.toBe(keys[0])
		})

		it("uses a new key when the unknown outcome is older than the reuse window", async () => {
			const start = Date.now()
			const keys = await stopKeys([unknown, applied],
				() => vi.spyOn(Date, "now").mockReturnValue(start + PENDING_KEY_TTL_MS + 1000))
			expect(keys[1]).not.toBe(keys[0])
		})
	})

	it("shows why a connection failed on the engine and on the instance", async () => {
		const retry = { action: "retry", operation: "trading.instance.resume", arguments: { instance_id: "si_1" }, requires_confirmation: true, danger: "normal" }
		const detail = "execution client OKX: no answer within 30 s at `self._ws_client.wait_until_active(timeout_secs=30.0)`"
		const current = snapshot()
		stubOperations({ "trading.service.status": () => service, "trading.market.get": () => market(false),
			"trading.fills.list": () => ({ items: [], has_more: false, offset: 0 }),
			"trading.state.get": () => ({ ...current,
				engine: object("connecting", [], { code: "connection_failed", parameters: {} }),
				instances: [{ ...current.instances[0], actual: object("failed", [retry], { code: "connection_failed", parameters: { detail } }) }] }) })
		await renderPage()
		const instance = await screen.findByTestId("instance-si_1")
		expect(within(instance).getByText(`Could not connect to the exchange. (${detail})`)).toBeTruthy()
		expect(within(instance).getByRole("button", { name: "Retry" })).toBeTruthy()
	})
})

describe("trading store", () => {
	it("ignores events at or before the snapshot and drops finished intents", () => {
		let state = applySnapshot(emptyTradingState, snapshot(5))
		const intent = { intent_id: "in_1", instrument_id: "BTCUSDT-PERP.BINANCE", side: "BUY", state: "accepted" }
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 5, event_type: "intent.changed", ts: "", payload: intent })
		expect(state.accounts[KEY].intents).toEqual({})
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 6, event_type: "intent.changed", ts: "", payload: intent })
		expect(Object.keys(state.accounts[KEY].intents)).toEqual(["in_1"])
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 7, event_type: "intent.changed", ts: "", payload: { ...intent, state: "filled" } })
		expect(state.accounts[KEY].intents).toEqual({})
		state = applyEvent(state, { type: "event", trading_account_key: KEY, seq: 8, event_type: "instance.risk_changed", ts: "",
			payload: { instance_id: "si_1", mode: "halted", reasons: [{ code: "manual_halt", scope: "*" }] } })
		expect(state.accounts[KEY].instances.si_1.risk.mode).toBe("halted")
		expect(cursorOf(state)).toEqual({ [KEY]: 8 })
		expect(applyEvent(state, { type: "event", trading_account_key: "unknown", seq: 1, event_type: "engine.state_changed", ts: "", payload: {} })).toBe(state)
	})
})
