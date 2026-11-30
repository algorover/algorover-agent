// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import type { ReactNode } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { useLeaveGuard } from "../../app/routes"
import { initializeI18n } from "@/i18n"
import { LocaleProvider, useLocale } from "../../i18n/LocaleProvider"
import { ConfirmProvider } from "../../components/confirm/ConfirmProvider"
import { ToastProvider } from "../../components/ui/toast"
import { TooltipProvider } from "../../components/ui/tooltip"
import type { CustomBasketPlan, CustomSingleMarket, CustomStrategyDetail, CustomStrategySummary } from "../../api/customStrategies"
import type { Run, Strategy } from "../../model/types"
import { failed, stubOperations } from "../../test/operations"
import { CustomStrategiesPage } from "./CustomStrategiesPage"

const summary = (changes: Partial<CustomStrategySummary> = {}): CustomStrategySummary => ({
	custom_id: "k7m2q9",
	label: { kind: "user", text: "ATR scaling" },
	label_text: "ATR scaling",
	base_name: "Netting DCA",
	display_name: "Netting DCA · ATR scaling",
	source: { kind: "marketplace", slug: "netting-dca", version: "1.2.0" },
	root: { slug: "netting-dca", version: "1.2.0" },
	current_revision: 2,
	current: { revision: 2, slug: "custom-k7m2q9-r2", version: "0.0.2", created_at: "2026-10-12T08:00:00Z",
		change_summary: "stop_loss_pct 5→3", strategy: "custom_k7m2q9_r2" },
	revision_count: 2,
	draft: { state: "clean", path: "/home/me/.algorover/accounts/a/custom-strategies/k7m2q9/draft", matches_revision: 2,
		changed_files: [], ignored_files: [] },
	latest_backtest: null,
	instances: { known: true, running: 1, items: [{ instance_id: "si_1", venue: "BINANCE", mode: "demo", actual: "running" }] },
	created_at: "2026-10-12T07:00:00Z",
	updated_at: "2026-10-12T08:00:00Z",
	...changes,
})

const detail = (changes: Partial<CustomStrategyDetail> = {}): CustomStrategyDetail => ({
	...summary(),
	revisions: [
		{ revision: 2, slug: "custom-k7m2q9-r2", version: "0.0.2", created_at: "2026-10-12T08:00:00Z", change_summary: "stop_loss_pct 5→3",
			strategy: "custom_k7m2q9_r2", changes: { parameters: [{ name: "stop_loss_pct", from: 5, to: 3 }], files: ["configs/default.json"] },
			current: true, installed: true, backtests: [], instances: [] },
		{ revision: 1, slug: "custom-k7m2q9-r1", version: "0.0.1", created_at: "2026-10-12T07:30:00Z", change_summary: "ATR scaling",
			strategy: "custom_k7m2q9_r1", changes: { parameters: [], files: ["strategy.py"] }, current: false, installed: true,
			backtests: [{ run_id: "20261012-073500-000001", status: "complete", metrics: { return_pct: 12.4 }, package_changed: false }],
			instances: [{ instance_id: "si_1", venue: "BINANCE", mode: "demo", actual: "running" }] },
	],
	parameters: { preset: "default", source: "revision", items: [
		{ name: "length", value: 14, value_type: "integer", unit: "bars", role: "strategy_private", description: null },
		{ name: "stop_loss_pct", value: 3, value_type: "number", unit: null, role: null, description: "Stop distance" },
	] },
	market: { preset: "default", retargetable: false, reason: "markets_complex" },
	...changes,
})

const venueMarket = (venue: string, instrument: string, timeframe = "1-HOUR") =>
	({ venue, instrument_id: instrument, bar_type: `${instrument}-${timeframe}-LAST-EXTERNAL` })

type ChoosableMarket = CustomSingleMarket
const choosableMarket: ChoosableMarket = {
	preset: "default", retargetable: true, reason: null, symbol: "BTC", quote: "USDT", timeframe: "1-HOUR",
	venues: [venueMarket("BINANCE", "BTCUSDT-PERP.BINANCE"), venueMarket("OKX", "BTC-USDT-SWAP.OKX"),
		venueMarket("GATEIO", "BTC_USDT-PERP.GATEIO")],
	symbols: [{ symbol: "BTC", venues: ["BINANCE", "OKX", "GATEIO"] }, { symbol: "ETH", venues: ["BINANCE", "OKX", "GATEIO"] },
		{ symbol: "SOL", venues: ["BINANCE", "OKX"] }],
	timeframes: ["15-MINUTE", "1-HOUR", "4-HOUR", "1-DAY"],
}

const installed = (name: string): Strategy => ({
	name, display_name: `Netting DCA · ATR scaling ${name.slice(-2)}`, content_locale: "en", presets: ["default"], source: "custom",
	marketplace: { source: "custom", slug: name.replaceAll("_", "-"), version: "0.0.2" },
	custom: { id: "k7m2q9", revision: 2, label: "ATR scaling", current: true }, venue_model: "single_venue", venue_model_supported: true,
})

function LanguageSwitch() {
	const { applyLocale } = useLocale()
	return (
		<>
			<button type="button" onClick={() => void applyLocale("zh-CN", "manual")}>switch to zh-CN</button>
			<button type="button" onClick={() => void applyLocale("en", "manual")}>switch to en</button>
		</>
	)
}

async function renderPage(options: { focus?: { customId: string; revision: number | null }; renderWorkspace?: (strategy: Strategy) => ReactNode } = {}) {
	await initializeI18n("en")
	const onChanged = vi.fn(async () => undefined)
	const onOpenLive = vi.fn()
	const onError = vi.fn()
	const page = (runs: Run[]) => (
		<LocaleProvider initialLocale="en">
			<LanguageSwitch />
			<TooltipProvider>
				<ToastProvider>
					<ConfirmProvider>
						<CustomStrategiesPage strategies={[installed("custom_k7m2q9_r2")]} runs={runs} focus={options.focus ?? null}
							renderWorkspace={options.renderWorkspace ?? ((strategy) => <div data-testid="workspace">{strategy.name}</div>)}
							onFocusHandled={() => undefined} onOpenLive={onOpenLive} onChanged={onChanged} onError={onError} />
					</ConfirmProvider>
				</ToastProvider>
			</TooltipProvider>
		</LocaleProvider>
	)
	const { rerender } = render(page([]))
	const showRuns = (runs: Run[]) => rerender(page(runs))
	return { onChanged, onOpenLive, onError, showRuns }
}

describe("CustomStrategiesPage", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("lists custom strategies as strategy cards with name, label, revision and state", async () => {
		const operations = stubOperations({
			"custom_strategy.list": () => ({ custom_strategies: [
				summary({ assets: ["BTC"], latest_backtest: { run_id: "r", metrics: { return_pct: 12.4, annualized_return_pct: 12.4, max_drawdown_pct: 3, sharpe: 1.5 },
					period: { start: "2026-07-01T00:00:00Z", end: "2026-10-01T00:00:00Z" } } }),
				summary({ custom_id: "abc234", label: { kind: "auto", seq: 1 }, label_text: "Custom 1", display_name: "Netting DCA · Custom 1",
					current_revision: 0, current: null, instances: { known: true, running: 0, items: [] },
					draft: { ...summary().draft, state: "modified", changed_files: ["strategy.py"] } }),
			], instances_known: true }),
			"custom_strategy.delete": () => ({ deleted: true }),
		})
		await renderPage()
		const localBadge = screen.getByText("Local only")
		expect(localBadge.getAttribute("data-slot")).toBe("badge")
		expect(localBadge.childElementCount).toBe(0)

		const cards = await screen.findAllByRole("article")
		expect(cards.map((card) => within(card).getByRole("heading").textContent))
			.toEqual(["Netting DCA · ATR scaling", "Netting DCA · Custom 1"])
		const [current, fresh] = cards
		for (const text of ["Custom", "r2", "stop_loss_pct 5→3", "BTC", "Based on 1.2.0", "Running 1", "Backtest · Jul 1, 2026 – Oct 1, 2026"])
			expect(within(current).getByText(text)).toBeTruthy()
		expect(within(current).getByLabelText("Return (annualized): 12.40%")).toBeTruthy()
		expect(within(fresh).getAllByText("No revision saved yet").length).toBe(2)
		expect(within(fresh).getByText("Unsaved draft changes")).toBeTruthy()

		fireEvent.click(within(fresh).getByRole("button", { name: /Netting DCA · Custom 1/ }))
		fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Delete" }))
		await waitFor(() => expect(operations.calls.find((call) => call.operation === "custom_strategy.delete")?.args)
			.toEqual({ custom_id: "abc234" }))
	})

	it("edits each parameter type in its own editor and saves only what changed", async () => {
		const rules = [{ kind: "vwma_trend", parameters: { fast_period: 24, slow_period: 96 }, role: "alpha", weight: 1 }]
		const longDescription = "Bar type the strategy subscribes to. ".repeat(6)
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({ parameters: { preset: "default", source: "revision", items: [
				{ name: "bar_type", value: "HYPEUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL", value_type: "string", description: longDescription },
				{ name: "initial_capital", value: 100000, value_type: "number", unit: "USDT" },
				{ name: "allow_short", value: true, value_type: "boolean" },
				{ name: "rules", value: rules, value_type: "array" },
			] } }) }),
			"custom_strategy.revision.commit": () => ({ committed: true, revision: { ...summary().current, revision: 3, slug: "custom-k7m2q9-r3" } }),
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))

		const barType = await screen.findByLabelText("bar_type")
		expect(barType.tagName).toBe("TEXTAREA")
		expect((barType as HTMLTextAreaElement).value).toBe("HYPEUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL")
		// A one-line value wraps on screen but Enter adds no line break to it.
		expect(fireEvent.keyDown(barType, { key: "Enter" })).toBe(false)
		expect((screen.getByLabelText("rules") as HTMLTextAreaElement).value).toBe(JSON.stringify(rules, null, 2))
		expect(fireEvent.keyDown(screen.getByLabelText("rules"), { key: "Enter" })).toBe(true)
		expect(screen.getByLabelText("initial_capital").tagName).toBe("INPUT")

		const toggle = screen.getByRole("button", { name: "Show more" })
		expect(toggle.getAttribute("aria-expanded")).toBe("false")
		fireEvent.click(toggle)
		expect(screen.getByRole("button", { name: "Show less" }).getAttribute("aria-expanded")).toBe("true")

		fireEvent.pointerDown(screen.getByRole("button", { name: "allow_short" }), { button: 0, ctrlKey: false })
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "false" }))
		// Re-entering a value as it was (and the re-laid-out JSON) is not a change.
		fireEvent.change(screen.getByLabelText("initial_capital"), { target: { value: "100000.0" } })
		fireEvent.click(screen.getByRole("button", { name: "Save as new revision" }))
		await waitFor(() => expect(operations.calls.find((call) => call.operation === "custom_strategy.revision.commit")?.args.parameters)
			.toEqual({ allow_short: false }))
	})

	it("shows the value a saved execution configuration uses instead and reports what a save synced", async () => {
		// QA1023: capital, order multiplier and maximum equivalent leverage are also in the execution configuration.
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({ parameters: { preset: "default", source: "revision", items: [
				{ name: "initial_capital", value: 3100, value_type: "number", unit: "USDT", effective: [{ configuration: "default", value: 3000 }] },
				{ name: "leverage", value: 2, value_type: "number" },
			] } }) }),
			"custom_strategy.revision.commit": () => ({ committed: true, revision: { ...summary().current, revision: 3, slug: "custom-k7m2q9-r3" },
				synced: [{ configuration: "default", field: "initial_capital", previous: 3000, current: 3100 }] }),
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		expect((await screen.findByText(/use 3000 from execution configuration “default”/)).className).toBe("custom-effective")
		expect(document.querySelectorAll(".custom-effective")).toHaveLength(1)  // leverage equals its configuration: no hint
		fireEvent.change(screen.getByLabelText("leverage"), { target: { value: "3" } })
		fireEvent.click(screen.getByRole("button", { name: "Save as new revision" }))
		await screen.findByText(/Execution configuration updated to the new values: initial_capital 3000 → 3100\./)
		expect(operations.calls.find((call) => call.operation === "custom_strategy.revision.commit")?.args.parameters).toEqual({ leverage: 3 })
	})

	it("saves edited parameters as a new revision and shows commit problems with file and line", async () => {
		let attempt = 0
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail() }),
			"custom_strategy.revision.commit": () => {
				attempt += 1
				return attempt === 1
					? { committed: false, problems: [{ kind: "load_error", exception: "NameError", message: "name 'atr' is not defined", file: "strategy.py", line: 142 }] }
					: { committed: true, revision: { ...summary().current, revision: 3, slug: "custom-k7m2q9-r3" } }
			},
		})
		const { onChanged } = await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		fireEvent.change(await screen.findByLabelText("length"), { target: { value: "20.5" } })
		expect(screen.getByText("Enter a valid integer")).toBeTruthy()
		fireEvent.change(screen.getByLabelText("length"), { target: { value: "20" } })
		fireEvent.click(screen.getByRole("button", { name: "Save as new revision" }))

		expect(await screen.findByText("strategy.py line 142 — NameError: name 'atr' is not defined")).toBeTruthy()
		const commit = operations.calls.find((call) => call.operation === "custom_strategy.revision.commit")
		expect(commit?.args).toMatchObject({ custom_id: "k7m2q9", parameters: { length: 20 }, locale: "en" })

		fireEvent.click(screen.getByRole("button", { name: "Save as new revision" }))
		await waitFor(() => expect(onChanged).toHaveBeenCalled())
		const commits = operations.calls.filter((call) => call.operation === "custom_strategy.revision.commit")
		expect(commits).toHaveLength(2)
		// Problems are a definite answer: saving again is a new request with its own idempotency key.
		expect(commits[0].args.idempotency_key).not.toBe(commits[1].args.idempotency_key)
	})

	it("chooses the market with the change per exchange shown first and removed exchanges confirmed", async () => {
		let applied = false
		const market = (): ChoosableMarket => applied ? { ...choosableMarket, symbol: "SOL", timeframe: "4-HOUR",
			venues: [venueMarket("BINANCE", "SOLUSDT-PERP.BINANCE", "4-HOUR"), venueMarket("OKX", "SOL-USDT-SWAP.OKX", "4-HOUR")] } : choosableMarket
		const plan = { preset: "default", symbol: "SOL", timeframe: "4-HOUR", remove_venues: ["GATEIO"], preset_sha256: "a".repeat(64), presets: [
			{ preset: "minimum_balance", action: "update", reason: null, symbols: ["BTC"], remove_venues: ["GATEIO"], timeframe: "4-HOUR" },
			{ preset: "tuned_eth", action: "keep", reason: "other_symbol", symbols: ["ETH"], remove_venues: [] },
			{ preset: "pairs", action: "keep", reason: "markets_complex", symbols: [], remove_venues: [] },
		], changes: [
			{ venue: "BINANCE", action: "update", instrument_id: { from: "BTCUSDT-PERP.BINANCE", to: "SOLUSDT-PERP.BINANCE" },
				bar_type: { from: "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", to: "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL" } },
			{ venue: "OKX", action: "update", instrument_id: { from: "BTC-USDT-SWAP.OKX", to: "SOL-USDT-SWAP.OKX" },
				bar_type: { from: "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", to: "SOL-USDT-SWAP.OKX-4-HOUR-LAST-EXTERNAL" } },
			{ venue: "GATEIO", action: "remove", instrument_id: { from: "BTC_USDT-PERP.GATEIO", to: null },
				bar_type: { from: "BTC_USDT-PERP.GATEIO-1-HOUR-LAST-EXTERNAL", to: null } },
		] }
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				draft: { ...summary().draft, ...(applied ? { state: "modified", changed_files: ["configs/default.json"] } : {}) },
				market: market(),
				parameters: { preset: "default", source: applied ? "draft" : "revision", items: [
					{ name: "instrument_id", value: market().venues[0].instrument_id, value_type: "string" },
					{ name: "bar_type", value: market().venues[0].bar_type, value_type: "string" },
					{ name: "period", value: 14, value_type: "integer" },
				] } }) }),
			"custom_strategy.draft.market": (args) => {
				if (args.apply) applied = true
				return args.apply ? { applied: true, plan } : { applied: false, plan: { ...plan, symbol: args.symbol, timeframe: args.timeframe } }
			},
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))

		// The strategy's own market fields are not typed by hand; the picker changes them with the backtest data.
		expect(await screen.findByText("BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", { selector: ".custom-value-chosen" })).toBeTruthy()
		expect(screen.queryByLabelText("instrument_id")).toBeNull()
		expect(screen.getByLabelText("period")).toBeTruthy()

		fireEvent.pointerDown(screen.getByRole("button", { name: "Symbol" }), { button: 0, ctrlKey: false })
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "SOL/USDT" }))
		fireEvent.pointerDown(screen.getByRole("button", { name: "Timeframe" }), { button: 0, ctrlKey: false })
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "4 h" }))
		const confirm = await screen.findByRole("checkbox", { name: "GATEIO does not list SOL/USDT; remove it from this custom strategy." })
		const table = document.querySelector(".custom-market-venues") as HTMLTableElement
		expect(within(table).getByText("SOL-USDT-SWAP.OKX-4-HOUR-LAST-EXTERNAL")).toBeTruthy()
		expect(within(table).getAllByText("removed")).toHaveLength(2)
		// The package's other configurations: the one on the same market changes with it, the others are named as staying.
		expect(screen.getByText("These configurations trade the same market and change with it: minimum_balance.")).toBeTruthy()
		expect(screen.getByText("These configurations stay as they are and keep their own market: tuned_eth (ETH/USDT), pairs.")).toBeTruthy()
		const apply = screen.getByRole("button", { name: "Apply to draft" }) as HTMLButtonElement
		expect(apply.disabled).toBe(true)
		fireEvent.click(confirm)
		expect(apply.disabled).toBe(false)
		fireEvent.click(apply)

		await waitFor(() => expect(operations.calls.filter((call) => call.operation === "custom_strategy.draft.market").at(-1)?.args).toEqual({
			custom_id: "k7m2q9", symbol: "SOL", timeframe: "4-HOUR", apply: true, remove_venues: ["GATEIO"], expected_sha256: "a".repeat(64),
		}))
		const previews = operations.calls.filter((call) => call.operation === "custom_strategy.draft.market" && !call.args.apply)
		expect(previews.map((call) => [call.args.symbol, call.args.timeframe])).toEqual([["SOL", "1-HOUR"], ["SOL", "4-HOUR"]])
		expect(await screen.findByText("The local draft has unsaved changes: configs/default.json")).toBeTruthy()
		expect(await screen.findByText("SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL", { selector: ".custom-value-chosen" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Apply to draft" })).toBeNull()
	})

	it("replaces a symbol of a strategy on several markets, never offering one symbol twice", async () => {
		let applied = false
		const ids = (coins: string[]) => coins.map((coin) => `${coin}USDT-PERP.BINANCE`)
		const basket = (coins: string[]) => ({ preset: "default", retargetable: true as const, reason: null, kind: "basket" as const,
			venue: "BINANCE", quote: "USDT", variant_venues: ["OKX"], symbols: ["BTC", "ETH", "SOL", "SUI"],
			resizable: false, resize_reason: "market_fields_single",
			slots: ids(coins).map((instrument, index) => ({ symbol: coins[index], instrument_id: instrument,
				bar_types: [`${instrument}-1-HOUR-LAST-EXTERNAL`] })) })
		const plan = { preset: "default", kind: "basket", replacements: { ETH: "SUI" }, add_symbols: [], remove_symbols: [],
			remove_venues: ["OKX"], preset_sha256: "b".repeat(64), presets: [
			{ preset: "minimum_balance", action: "update", reason: null, symbols: ["BTC", "ETH"], remove_venues: [] },
		], changes: [
			{ venue: "BINANCE", action: "unchanged", symbol: { from: "BTC", to: "BTC" }, instrument_id: { from: ids(["BTC"])[0], to: ids(["BTC"])[0] },
				bar_types: { from: [`${ids(["BTC"])[0]}-1-HOUR-LAST-EXTERNAL`], to: [`${ids(["BTC"])[0]}-1-HOUR-LAST-EXTERNAL`] } },
			{ venue: "BINANCE", action: "update", symbol: { from: "ETH", to: "SUI" }, instrument_id: { from: ids(["ETH"])[0], to: ids(["SUI"])[0] },
				bar_types: { from: [`${ids(["ETH"])[0]}-1-HOUR-LAST-EXTERNAL`], to: [`${ids(["SUI"])[0]}-1-HOUR-LAST-EXTERNAL`] } },
			{ venue: "OKX", action: "remove" },
		] }
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				market: basket(applied ? ["BTC", "SUI"] : ["BTC", "ETH"]),
				parameters: { preset: "default", source: applied ? "draft" : "revision", items: [
					{ name: "instrument_ids", value: ids(applied ? ["BTC", "SUI"] : ["BTC", "ETH"]), value_type: "array" },
					{ name: "period", value: 14, value_type: "integer" },
				] } }) }),
			"custom_strategy.draft.market": (args) => {
				if (args.apply) applied = true
				return { applied: Boolean(args.apply), plan }
			},
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		expect(await screen.findByText("Markets of this strategy")).toBeTruthy()
		expect(screen.getByText(/also names a market in a single field/)).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Add" })).toBeNull()

		fireEvent.pointerDown(screen.getByRole("button", { name: "Replace with ETH" }), { button: 0, ctrlKey: false })
		// BTC is held by the other slot: it is not offered here.
		expect(screen.queryByRole("menuitemradio", { name: "BTC/USDT" })).toBeNull()
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "SUI/USDT" }))
		const confirm = await screen.findByRole("checkbox", { name: "OKX does not offer the new symbols; remove that exchange from this custom strategy." })
		expect(within(document.querySelector(".custom-market-venues") as HTMLTableElement).getByText("SUIUSDT-PERP.BINANCE")).toBeTruthy()
		expect(screen.getByText("These configurations trade the same market and change with it: minimum_balance.")).toBeTruthy()
		const apply = screen.getByRole("button", { name: "Apply to draft" }) as HTMLButtonElement
		expect(apply.disabled).toBe(true)
		fireEvent.click(confirm)
		fireEvent.click(apply)
		await waitFor(() => expect(operations.calls.filter((call) => call.operation === "custom_strategy.draft.market").at(-1)?.args).toEqual({
			custom_id: "k7m2q9", replacements: [{ from: "ETH", to: "SUI" }], apply: true, remove_venues: ["OKX"], expected_sha256: "b".repeat(64),
		}))
		expect(operations.calls.find((call) => call.operation === "custom_strategy.draft.market" && !call.args.apply)?.args)
			.toEqual({ custom_id: "k7m2q9", replacements: [{ from: "ETH", to: "SUI" }] })
		expect(await screen.findByRole("button", { name: "Replace with SUI" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Apply to draft" })).toBeNull()
	})

	it("previews and applies basket additions and removals while keeping at least one symbol", async () => {
		const slot = (symbol: string) => {
			const { instrument_id, bar_type } = venueMarket("BINANCE", `${symbol}USDT-PERP.BINANCE`)
			return { symbol, instrument_id, bar_types: [bar_type] }
		}
		let symbols = ["BTC"]
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				market: { preset: "default", retargetable: true, reason: null, kind: "basket",
					venue: "BINANCE", quote: "USDT", variant_venues: [], symbols: ["BTC", "ETH"],
					resizable: true, resize_reason: null, slots: symbols.map(slot) },
				parameters: { preset: "default", source: "draft", items: [
					{ name: "instrument_ids", value: symbols.map((symbol) => slot(symbol).instrument_id), value_type: "array" },
				] },
			}) }),
			"custom_strategy.draft.market": (args) => {
				const add = (args.add_symbols ?? []) as string[]
				const remove = (args.remove_symbols ?? []) as string[]
				// The preview only returns the plan. The draft markets read by the detail call are updated only on apply.
				const plan: CustomBasketPlan = {
					preset: "default", kind: "basket", replacements: {}, add_symbols: add, remove_symbols: remove,
					remove_venues: [], preset_sha256: (add.length ? "a" : "b").repeat(64), presets: [],
					changes: [...remove.map((symbol) => ({
						venue: "BINANCE", action: "drop" as const, symbol: { from: symbol, to: null },
						instrument_id: { from: slot(symbol).instrument_id, to: null },
						bar_types: { from: slot(symbol).bar_types, to: [] },
					})), ...add.map((symbol) => ({
						venue: "BINANCE", action: "add" as const, symbol: { from: null, to: symbol },
						instrument_id: { from: null, to: slot(symbol).instrument_id },
						bar_types: { from: [], to: slot(symbol).bar_types },
					}))],
				}
				if (args.apply) symbols = [...symbols.filter((symbol) => !remove.includes(symbol)), ...add]
				return { applied: Boolean(args.apply), plan }
			},
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		expect(await screen.findByRole("button", { name: "Remove BTC" })).toHaveProperty("disabled", true)
		fireEvent.pointerDown(screen.getByRole("button", { name: "Add a symbol" }), { button: 0, ctrlKey: false })
		expect(screen.queryByRole("menuitemradio", { name: "BTC/USDT" })).toBeNull()
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "ETH/USDT" }))
		fireEvent.click(screen.getByRole("button", { name: "Add" }))
		const basket = screen.getByRole("region", { name: "Markets of this strategy" })
		expect(await within(basket).findByText(slot("ETH").instrument_id)).toBeTruthy()
		fireEvent.click(await screen.findByRole("button", { name: "Apply to draft" }))
		expect(await screen.findByRole("button", { name: "Replace with ETH" })).toBeTruthy()

		fireEvent.click(screen.getByRole("button", { name: "Remove BTC" }))
		expect(within(basket).getByText("To be removed")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Remove ETH" })).toHaveProperty("disabled", true)
		fireEvent.click(await screen.findByRole("button", { name: "Apply to draft" }))
		await waitFor(() => expect(within(basket).queryByRole("rowheader", { name: "BTC/USDT" })).toBeNull())
		expect(screen.getByRole("button", { name: "Remove ETH" })).toHaveProperty("disabled", true)
		expect(operations.calls.filter((call) => call.operation === "custom_strategy.draft.market").map((call) => call.args)).toEqual([
			{ custom_id: "k7m2q9", add_symbols: ["ETH"] },
			{ custom_id: "k7m2q9", add_symbols: ["ETH"], apply: true, remove_venues: [], expected_sha256: "a".repeat(64) },
			{ custom_id: "k7m2q9", remove_symbols: ["BTC"] },
			{ custom_id: "k7m2q9", remove_symbols: ["BTC"], apply: true, remove_venues: [], expected_sha256: "b".repeat(64) },
		])

		// When an original slot is marked for removal, the coin to be added is the last slot in the plan.
		fireEvent.click(screen.getByRole("button", { name: "Add" }))
		fireEvent.click(screen.getByRole("button", { name: "Remove ETH" }))
		expect(screen.getByRole("button", { name: "Remove BTC" })).toHaveProperty("disabled", true)
	})

	it("reuses symbols from a removed slot in the same basket preview and apply", async () => {
		const slot = (symbol: string) => {
			const market = venueMarket("BINANCE", `${symbol}USDT-PERP.BINANCE`)
			return { symbol, instrument_id: market.instrument_id, bar_types: [market.bar_type] }
		}
		let symbols = ["BTC", "ETH"]
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				market: { preset: "default", retargetable: true, reason: null, kind: "basket",
					venue: "BINANCE", quote: "USDT", variant_venues: ["OKX"], symbols: ["BTC", "ETH", "SOL"],
					resizable: true, resize_reason: null, slots: symbols.map(slot) },
			}) }),
			"custom_strategy.draft.market": (args) => {
				const replacements = Object.fromEntries(((args.replacements ?? []) as { from: string; to: string }[])
					.map(({ from, to }) => [from, to]))
				const remove = (args.remove_symbols ?? []) as string[]
				const add = (args.add_symbols ?? []) as string[]
				// The plan records replacements and removals by original slot; after apply, the detail returns only the slots the plan kept or added.
				const changes: CustomBasketPlan["changes"] = symbols.map((from) => {
					const to = remove.includes(from) ? null : replacements[from] ?? from
					return { venue: "BINANCE", action: !to ? "drop" : to === from ? "unchanged" : "update",
						symbol: { from, to }, instrument_id: { from: slot(from).instrument_id, to: to ? slot(to).instrument_id : null },
						bar_types: { from: slot(from).bar_types, to: to ? slot(to).bar_types : [] } }
				})
				for (const to of add) changes.push({ venue: "BINANCE", action: "add", symbol: { from: null, to },
					instrument_id: { from: null, to: slot(to).instrument_id }, bar_types: { from: [], to: slot(to).bar_types } })
				if (args.apply) symbols = changes.flatMap(({ symbol }) => symbol?.to ? [symbol.to] : [])
				const plan: CustomBasketPlan = { preset: "default", kind: "basket", replacements, add_symbols: add, remove_symbols: remove,
					presets: [], changes: [...changes, { venue: "OKX", action: "update" }], remove_venues: [], preset_sha256: "c".repeat(64) }
				return { applied: Boolean(args.apply), plan }
			},
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		const openSelect = (button: HTMLElement) => fireEvent.pointerDown(button, { button: 0, ctrlKey: false })
		openSelect(await screen.findByRole("button", { name: "Replace with ETH" }))
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "SOL/USDT" }))
		fireEvent.click(screen.getByRole("button", { name: "Remove ETH" }))
		openSelect(screen.getByRole("button", { name: "Replace with BTC" }))
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "ETH/USDT" }))
		openSelect(screen.getByRole("button", { name: "Add a symbol" }))
		fireEvent.click(await screen.findByRole("menuitemradio", { name: "SOL/USDT" }))
		fireEvent.click(screen.getByRole("button", { name: "Add" }))

		const basket = screen.getByRole("region", { name: "Markets of this strategy" })
		const replaced = within(basket).getByRole("row", { name: /BTC\/USDT/ })
		expect(await within(replaced).findByText(slot("ETH").instrument_id)).toBeTruthy()
		expect(await within(basket).findByText(slot("SOL").instrument_id)).toBeTruthy()
		expect(within(basket).getByText("To be removed")).toBeTruthy()
		expect(within(basket).getByText("OKX follows the same symbols.")).toBeTruthy()
		expect(within(basket).getByRole("button", { name: "Undo" })).toHaveProperty("disabled", true)
		const requested = { custom_id: "k7m2q9", replacements: [{ from: "BTC", to: "ETH" }], remove_symbols: ["ETH"], add_symbols: ["SOL"] }
		const marketCalls = () => operations.calls.filter((call) => call.operation === "custom_strategy.draft.market")
		expect(marketCalls().at(-1)?.args).toEqual(requested)
		fireEvent.click(await screen.findByRole("button", { name: "Apply to draft" }))
		await waitFor(() => expect(within(basket).queryByRole("rowheader", { name: "BTC/USDT" })).toBeNull())
		expect(within(basket).getAllByRole("rowheader").map((cell) => cell.textContent)).toEqual(["ETH/USDT", "SOL/USDT"])
		expect(marketCalls().at(-1)?.args).toEqual({ ...requested, apply: true, remove_venues: [], expected_sha256: "c".repeat(64) })
	})

	it("keeps a basket's market fields for the picker and says where list problems are fixed", async () => {
		const ids = ["BTC", "ETH", "SOL"].map((coin) => `${coin}USDT-PERP.BINANCE`)
		const bars = ids.map((instrument) => `${instrument}-1-MINUTE-LAST-EXTERNAL`)
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				draft: { ...summary().draft, state: "modified", changed_files: ["configs/default.json"] },
				market: { preset: "default", retargetable: true, reason: null, kind: "basket",
					venue: "BINANCE", quote: "USDT", variant_venues: ["OKX"], symbols: ["BTC", "ETH", "SOL", "HYPE"],
					resizable: true, resize_reason: null,
					slots: ids.map((instrument, index) => ({ symbol: ["BTC", "ETH", "SOL"][index], instrument_id: instrument, bar_types: [bars[index]] })) },
				parameters: { preset: "default", source: "draft", items: [
					{ name: "instrument_ids", value: ids, value_type: "array" },
					{ name: "bar_types", value: bars, value_type: "array" },
					{ name: "signal_instrument_id", value: ids[0], value_type: "string" },
					{ name: "use_bar_types", value: true, value_type: "boolean" },
					{ name: "max_entries", value: 3, value_type: "integer" },
				] },
			}) }),
			"custom_strategy.revision.commit": () => ({ committed: false, problems: [
				{ kind: "market_mismatch", preset: "default", venue: "BINANCE", path: "strategy.instrument_ids",
					values: ["HYPEUSDT-PERP.BINANCE"], provided: ids, message: "instruments [...] are not in backtest.markets" },
				{ kind: "market_unused", preset: "default", venue: "BINANCE", path: "backtest.markets",
					values: [ids[2]], provided: ids.slice(0, 2), message: "backtest.markets loads [...]" },
				{ kind: "market_duplicate", preset: "default", venue: "OKX", path: "strategy.instrument_ids",
					values: ["BTC-USDT-SWAP.OKX"], message: "instruments [...] are named more than once" },
			] }),
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		expect(await screen.findByText("Markets of this strategy")).toBeTruthy()
		// Typed here, only the strategy's copy of the market would change: the lists are shown, not edited.
		for (const name of ["instrument_ids", "bar_types", "signal_instrument_id"]) expect(screen.queryByLabelText(name)).toBeNull()
		expect(screen.getAllByText("Change it under “Markets of this strategy”.")).toHaveLength(2)
		// The picker has no timeframe: the bars are not sent there for one.
		expect(screen.getAllByText("The symbol follows “Markets of this strategy” above; the timeframe cannot be changed on this page.")).toHaveLength(1)
		expect(screen.getByText(bars[2], { selector: ".custom-value-chosen" })).toBeTruthy()
		// Parameters that only look like one, and every other parameter, stay editable.
		expect(screen.getByLabelText("use_bar_types")).toBeTruthy()
		expect(screen.getByLabelText("max_entries")).toBeTruthy()

		fireEvent.click(screen.getByRole("button", { name: "Save as new revision" }))
		expect(await screen.findByText(`default · BINANCE · strategy.instrument_ids — HYPEUSDT-PERP.BINANCE is not in the backtest markets (${ids.join(", ")}), `
			+ "so a backtest would load no data for it. Change it under “Markets of this strategy”: the strategy parameters, its backtest data "
			+ "and every exchange change together.")).toBeTruthy()
		expect(screen.getByText(`default · BINANCE · backtest.markets — ${ids[2]} is in the backtest markets but not in the strategy's instrument lists `
			+ `(${ids.slice(0, 2).join(", ")}): the strategy would not trade it, while backtests and deployments would still carry it. `
			+ "Make the two agree in the preset under “Local files”; to add or remove a symbol, choose “Discard changes” first and then use "
			+ "“Markets of this strategy”.")).toBeTruthy()
		expect(screen.getByText(/default · OKX · strategy.instrument_ids — BTC-USDT-SWAP.OKX is named more than once in the list\. Make the two agree/)).toBeTruthy()
		expect(screen.queryByText(/Market and timeframe/)).toBeNull()
		expect(operations.calls.find((call) => call.operation === "custom_strategy.revision.commit")?.args.parameters ?? {}).toEqual({})
	})

	it("says that the strategy's own code refused a symbol added to the basket, keeping its words, in the language in use", async () => {
		// EP-554: a strategy that trades one instrument refuses the second one only in its own code, in English.
		const ids = ["SUIUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"]
		stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				draft: { ...summary().draft, state: "modified", changed_files: ["configs/default.json"] },
				market: { preset: "default", retargetable: true, reason: null, kind: "basket", venue: "BINANCE", quote: "USDT",
					variant_venues: [], symbols: ["SUI", "BTC", "ETH"], resizable: true, resize_reason: null,
					slots: ids.map((instrument, index) => ({ symbol: ["SUI", "BTC"][index], instrument_id: instrument,
						bar_types: [`${instrument}-1-HOUR-LAST-EXTERNAL`] })) },
			}) }),
			"custom_strategy.revision.commit": () => ({ committed: false, problems: [
				{ kind: "parameter_value", preset: "default", venue: "BINANCE", exception: "ValueError", message: "One instrument required" },
			] }),
		})
		try {
			await renderPage({ focus: { customId: "k7m2q9", revision: null } })
			fireEvent.click(await screen.findByRole("button", { name: "Save as new revision" }))
			expect(await screen.findByText("default · BINANCE — The strategy's own code rejected these values (ValueError: One instrument required). "
				+ "How many instruments, which symbols and which timeframes it trades is up to the strategy; some trade a single instrument only. "
				+ "Remove the symbol you added or restore the previous values, or change the strategy code under “Local files”.")).toBeTruthy()

			fireEvent.click(screen.getByRole("button", { name: "switch to zh-CN" }))
			expect(await screen.findByText("default · BINANCE — 策略代码拒绝了这组参数（ValueError: One instrument required）。"
				+ "能交易几个标的、哪些币种和周期由策略自己决定，有的策略只支持一个标的。请移除新加的币种或改回原来的参数，也可以在「本地文件」中修改策略代码。")).toBeTruthy()
		} finally {
			await initializeI18n("en")
		}
	})

	it("shows a market failure in the language in use, also after the language is switched", async () => {
		const plan = { preset: "default", symbol: "BTC", timeframe: "4-HOUR", remove_venues: [], preset_sha256: "a".repeat(64), presets: [], changes: [] }
		let refuse = "custom_market_unsupported"
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({ market: choosableMarket }) }),
			"custom_strategy.draft.market": (args) => {
				if (args.apply || refuse) return failed(args.apply ? "custom_draft_changed" : refuse)
				return { applied: false, plan }
			},
		})
		const en = "This market cannot be chosen for this strategy; edit its market fields instead."
		const zh = "这个策略不能这样选择标的，请直接修改标的相关字段。"
		try {
			await renderPage({ focus: { customId: "k7m2q9", revision: null } })
			fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
			fireEvent.pointerDown(await screen.findByRole("button", { name: "Timeframe" }), { button: 0, ctrlKey: false })
			fireEvent.click(await screen.findByRole("menuitemradio", { name: "4 h" }))
			expect((await screen.findByRole("alert")).textContent).toBe(en)
			const marketCalls = () => operations.calls.filter((call) => call.operation === "custom_strategy.draft.market").length
			const before = marketCalls()

			fireEvent.click(screen.getByRole("button", { name: "switch to zh-CN" }))
			await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(zh))
			fireEvent.click(screen.getByRole("button", { name: "switch to en" }))
			await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(en))
			// Switching the language neither previews again nor writes anything.
			expect(marketCalls()).toBe(before)

			// A failed apply follows the language the same way.
			refuse = ""
			fireEvent.pointerDown(screen.getByRole("button", { name: "Timeframe" }), { button: 0, ctrlKey: false })
			fireEvent.click(await screen.findByRole("menuitemradio", { name: "1 d" }))
			fireEvent.click(await screen.findByRole("button", { name: "Apply to draft" }))
			const applyFailure = (await screen.findByRole("alert")).textContent
			fireEvent.click(screen.getByRole("button", { name: "switch to zh-CN" }))
			await waitFor(() => expect(screen.getByRole("alert").textContent).not.toBe(applyFailure))
			expect(screen.getByRole("alert").textContent).toMatch(/[\u4e00-\u9fff]/)
		} finally {
			await initializeI18n("en")
		}
	})

	it("checks a typed bar type in its field and explains market problems without raw parse errors", async () => {
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({ parameters: { preset: "default", source: "revision", items: [
				{ name: "instrument_id", value: "ETHUSDT-PERP.BINANCE", value_type: "string" },
				{ name: "bar_type", value: "ETHUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL", value_type: "string" },
				{ name: "leader_instrument_id", value: "BTCUSDT-PERP.BINANCE", value_type: "string" },
			] } }) }),
			"custom_strategy.revision.commit": () => ({ committed: false, problems: [
				{ kind: "market_mismatch", preset: "default", venue: "BINANCE", path: "strategy.bar_type",
					values: ["BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"], provided: ["ETHUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL"],
					message: "bar types [...] are not in backtest.markets" },
				{ kind: "bar_type_invalid", preset: "default", venue: "OKX", path: "strategy.bar_type", missing: ["price_type", "source"],
					invalid: [], example: "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", message: "bar type ... lacks" },
			] }),
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Strategy parameters" }))
		expect(await screen.findByText(/uses several markets or an exchange this page cannot change/)).toBeTruthy()

		fireEvent.change(screen.getByLabelText("bar_type"), { target: { value: "BTCUSDT-PERP.BINANCE" } })
		expect(screen.getByText("This bar type lacks the bar count, bar unit (MINUTE, HOUR, DAY…), price type (LAST, MID…), source (EXTERNAL or INTERNAL). "
			+ "Format: <instrument>-<count>-<unit>-<price type>-<source>, e.g. BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")).toBeTruthy()
		expect(screen.getByLabelText("bar_type").getAttribute("aria-invalid")).toBe("true")
		const save = screen.getByRole("button", { name: "Save as new revision" }) as HTMLButtonElement
		expect(save.disabled).toBe(true)

		fireEvent.change(screen.getByLabelText("bar_type"), { target: { value: "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL" } })
		expect(save.disabled).toBe(false)
		fireEvent.click(save)
		expect(await screen.findByText("default · BINANCE · strategy.bar_type — Bar type BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL is not in the backtest "
			+ "markets (ETHUSDT-PERP.BINANCE-1-DAY-LAST-EXTERNAL), so a backtest would run on other bars. "
			+ "Change backtest.markets in configs/default.json (Files) to the same market.")).toBeTruthy()
		expect(screen.getByText(/default · OKX · strategy.bar_type — This bar type lacks the price type \(LAST, MID…\), source/)).toBeTruthy()
		expect(screen.queryByText(/ValueError|lacks;/)).toBeNull()
		expect(operations.calls.find((call) => call.operation === "custom_strategy.revision.commit")?.args.parameters)
			.toEqual({ bar_type: "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL" })
	})

	it("reopens the strategy and tab the user left, and the list after its own back link", async () => {
		stubOperations({ "custom_strategy.list": () => ({ custom_strategies: [summary()] }), "custom_strategy.get": () => ({ custom_strategy: detail() }) })
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		await screen.findByTestId("workspace")
		fireEvent.mouseDown(screen.getByRole("tab", { name: "Strategy parameters" }), { button: 0, ctrlKey: false })
		expect(screen.getByRole("tab", { name: "Strategy parameters" }).getAttribute("aria-selected")).toBe("true")
		cleanup()

		// The user was in another section meanwhile: the page mounts again with no link.
		await renderPage()
		expect((await screen.findByRole("tab", { name: "Strategy parameters" })).getAttribute("aria-selected")).toBe("true")
		fireEvent.click(screen.getByRole("button", { name: "All custom strategies" }))
		cleanup()

		await renderPage()
		expect(await screen.findByRole("heading", { name: "Custom strategies" })).toBeTruthy()
		expect(screen.queryByRole("tab", { name: "Strategy parameters" })).toBeNull()
	})

	it("shows the list, not an error, when the remembered strategy no longer exists", async () => {
		let deleted = false
		stubOperations({ "custom_strategy.list": () => ({ custom_strategies: [] }),
			"custom_strategy.get": () => { if (deleted) return failed("custom_strategy_not_found"); return { custom_strategy: detail() } } })
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		await screen.findByTestId("workspace")
		cleanup()
		deleted = true
		await renderPage()
		expect(await screen.findByRole("heading", { name: "Custom strategies" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "All custom strategies" })).toBeNull()
	})

	it("asks the execution configuration about its unsaved edits before another tab or the list replaces it", async () => {
		stubOperations({ "custom_strategy.list": () => ({ custom_strategies: [summary()] }), "custom_strategy.get": () => ({ custom_strategy: detail() }) })
		let proceed: (() => void) | null = null
		const guard = (next: () => void) => { proceed = next }
		function Workspace() {
			useLeaveGuard(guard)
			return <div data-testid="workspace" />
		}
		await renderPage({ focus: { customId: "k7m2q9", revision: null }, renderWorkspace: () => <Workspace /> })

		await screen.findByTestId("workspace")
		const tab = screen.getByRole("tab", { name: "Strategy parameters" })
		fireEvent.mouseDown(tab, { button: 0, ctrlKey: false })
		expect(proceed).not.toBeNull()
		expect(screen.getByTestId("workspace")).toBeTruthy()
		proceed = null
		fireEvent.click(screen.getByRole("button", { name: "All custom strategies" }))
		expect(proceed).not.toBeNull()
		expect(screen.getByTestId("workspace")).toBeTruthy()

		fireEvent.mouseDown(tab, { button: 0, ctrlKey: false })
		proceed!()
		await waitFor(() => expect(screen.queryByTestId("workspace")).toBeNull())
		expect(tab.getAttribute("aria-selected")).toBe("true")
	})

	it("offers to save or discard local draft changes and points an older running revision to the trading page", async () => {
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({ draft: { ...summary().draft, state: "modified", changed_files: ["strategy.py"] } }) }),
			"custom_strategy.draft.reset": () => ({ custom_id: "k7m2q9" }),
		})
		const { onOpenLive } = await renderPage({ focus: { customId: "k7m2q9", revision: 1 } })

		expect(await screen.findByText("The local draft has unsaved changes: strategy.py")).toBeTruthy()
		// A conversation link to r1 opens the revision history.
		expect(screen.getByText("Older revision")).toBeTruthy()
		expect(screen.getByText("1 backtests · Return (annualized) —")).toBeTruthy()
		expect(screen.getByText(/r1 is still running \(demo BINANCE\); the current revision is r2/)).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Open trading page" }))
		expect(onOpenLive).toHaveBeenCalledWith({ venue: "BINANCE", mode: "demo", instanceId: "si_1" })
		// The account's slot is taken until the old instance stops: no deploy shortcut is offered here.
		expect(screen.queryByRole("button", { name: /redeploy/i })).toBeNull()

		fireEvent.click(screen.getByRole("button", { name: "Discard changes" }))
		fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard changes" }))
		await waitFor(() => expect(operations.operations()).toContain("custom_strategy.draft.reset"))
	})

	it("submits the saved revision with the form and then shows it as submitted", async () => {
		const answers: unknown[] = [
			{ submitted: false, rejection: { code: "package_invalid", reason: "python_syntax_error", path: "strategy.py", message: "line 3" } },
			{ submitted: true, duplicate: false, received_at: "2026-10-26T08:00:00.000Z" },
			failed("service_unavailable", { retry_safe: true }),
		]
		let submitted: CustomStrategySummary["submitted"] = null
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				draft: { ...summary().draft, state: "modified", changed_files: ["strategy.py"] }, submitted,
				revisions: detail().revisions.map((item) => ({ ...item, submitted_at: item.revision === submitted?.revision ? submitted.submitted_at : null })),
			}) }),
			"custom_strategy.submit": () => {
				const answer = answers.shift() as { submitted?: boolean }
				if (answer.submitted) submitted = { revision: 2, submitted_at: "2026-10-26T08:00:00.000Z" }
				return answer
			},
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.click(await screen.findByRole("button", { name: "Submit for review" }))
		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByText(/^Submits the saved revision r2 of this custom strategy to AlgoRover for review\. Write in the one language/)).toBeTruthy()
		// The form is assumed to be in the page language until the user says otherwise.
		expect(within(dialog).getByRole("button", { name: "Written in" }).textContent).toContain("English")
		expect(within(dialog).getByText("Unsaved draft changes are not uploaded.")).toBeTruthy()
		expect((within(dialog).getByLabelText("Title") as HTMLInputElement).value).toBe("Netting DCA · ATR scaling")
		// Title, summary, introduction and contact are all needed; the note is not.
		const send = within(dialog).getByRole("button", { name: "Submit" }) as HTMLButtonElement
		const fill = (label: string, value: string) => fireEvent.change(within(dialog).getByLabelText(label), { target: { value } })
		fill("Summary", "  ATR filtered DCA  ")
		fill("Introduction", "Line one\nLine two")
		expect(send.disabled).toBe(true)
		fill("Contact", "   ")
		expect(send.disabled).toBe(true)
		fill("Contact", "tg: @me")
		expect(send.disabled).toBe(false)
		fill("Notes (optional)", "  ATR filter added  ")
		expect(screen.queryByText("Submitted for review")).toBeNull()
		expect(within(dialog).getByText("20/120")).toBeTruthy()

		fireEvent.click(send)
		expect(await within(dialog).findByText("A Python file has a syntax error: strategy.py.")).toBeTruthy()
		fireEvent.click(send)
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
		// The toast and, once the strategy is read again, the tag beside its name.
		await waitFor(() => expect(screen.getAllByText("Submitted for review").length).toBe(2))
		const submits = operations.calls.filter((call) => call.operation === "custom_strategy.submit")
		expect(submits[0].args).toMatchObject({ custom_id: "k7m2q9", strategy_name: "Netting DCA · ATR scaling", summary: "ATR filtered DCA",
			introduction: "Line one\nLine two", contact: "tg: @me", language: "en", description: "ATR filter added" })
		expect(submits[0].args.idempotency_key).not.toBe(submits[1].args.idempotency_key)

		// The current revision is submitted: the button waits for a new revision.
		const action = screen.getByRole("button", { name: "Submit for review" }) as HTMLButtonElement
		await waitFor(() => expect(action.disabled).toBe(true))
		expect(action.title).toBe("The current revision is already submitted for review. Save a new revision to submit again")
	})

	it("says so when the service already had the package, and sends other failures to the page's error notice", async () => {
		const answers: unknown[] = [failed("service_unavailable", { retry_safe: true }), { submitted: true, duplicate: true, received_at: "2026-10-26T08:00:00.000Z" }]
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail() }),
			"custom_strategy.submit": () => answers.shift(),
		})
		const { onError } = await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		const send = async () => {
			fireEvent.click(await screen.findByRole("button", { name: "Submit for review" }))
			const dialog = await screen.findByRole("dialog")
			for (const [label, value] of [["Summary", "s"], ["Introduction", "i"], ["Contact", "c"]])
				fireEvent.change(within(dialog).getByLabelText(label), { target: { value } })
			fireEvent.click(within(dialog).getByRole("button", { name: "Submit" }))
		}
		await send()
		await waitFor(() => expect(onError).toHaveBeenCalled())
		// What was typed is kept for the next try (in memory only).
		fireEvent.click(await screen.findByRole("button", { name: "Submit for review" }))
		const reopened = await screen.findByRole("dialog")
		expect((within(reopened).getByLabelText("Contact") as HTMLInputElement).value).toBe("c")
		expect(within(reopened).getByText("What you entered last time has been kept.")).toBeTruthy()
		fireEvent.click(within(reopened).getByRole("button", { name: "Cancel" }))
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
		expect(onError.mock.calls[0][1]).toMatchObject({ code: "service_unavailable" })
		expect(screen.queryByRole("dialog")).toBeNull()
		expect(operations.calls.filter((call) => call.operation === "custom_strategy.submit")[0].args.description).toBeNull()
		await send()
		expect(await screen.findByText("This revision was already submitted; there is no need to submit it again")).toBeTruthy()
		expect(screen.queryByText("Submitted for review")).toBeNull()
	})

	it("names the submitted revision on the card when it is not the current one", async () => {
		stubOperations({ "custom_strategy.list": () => ({ instances_known: true, custom_strategies: [
			summary({ submitted: { revision: 1, submitted_at: "2026-10-26T08:00:00.000Z" } }),
			summary({ custom_id: "aaaaaa", display_name: "Other", submitted: { revision: 2, submitted_at: "2026-10-26T08:00:00.000Z" } }),
			summary({ custom_id: "bbbbbb", display_name: "Never submitted" }),
		] }) })
		await renderPage()
		expect(await screen.findByText("r1 submitted for review")).toBeTruthy()
		expect(screen.getAllByText("Submitted for review").length).toBe(1)
	})

	it("marks the submitted revision in the revision history", async () => {
		const submitted = { revision: 1, submitted_at: "2026-10-26T08:00:00.000Z" }
		stubOperations({ "custom_strategy.get": () => ({ custom_strategy: detail({
			submitted, revisions: detail().revisions.map((item) => ({ ...item, submitted_at: item.revision === 1 ? submitted.submitted_at : null })),
		}) }) })
		await renderPage({ focus: { customId: "k7m2q9", revision: 1 } })
		// r2 is current, so the tag beside the name says which revision; the history marks r1's row.
		expect(await screen.findByText("r1 submitted for review")).toBeTruthy()
		expect(screen.getAllByText("Submitted for review").length).toBe(1)
	})

	it("shows a backtest in the revision history when it ends, without reopening the page", async () => {
		let saved: CustomStrategyDetail["revisions"][number]["backtests"] = []
		const operations = stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail({
				revisions: detail().revisions.map((item) => (item.current ? { ...item, backtests: saved } : item)) }) }),
		})
		const reads = () => operations.operations().filter((name) => name === "custom_strategy.get").length
		const { showRuns } = await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		await screen.findByTestId("workspace")
		fireEvent.mouseDown(screen.getByRole("tab", { name: "Revision history" }), { button: 0, ctrlKey: false })
		expect(await screen.findByText("Not backtested")).toBeTruthy()
		expect(reads()).toBe(1)

		// The job ended: the run is saved, and the dashboard's run list has it.
		const run = { run_id: "20261117-183012-000001", status: "COMPLETE", metrics: { annualized_return_pct: 125.63 } }
		saved = [{ ...run, package_changed: false }]
		const ended: Run[] = [{ ...run, mode: "backtest", strategy: { name: "custom_k7m2q9_r2", preset: "default" } }]
		showRuns(ended)
		expect(await screen.findByText("1 backtests · Return (annualized) 125.63%")).toBeTruthy()
		expect(screen.queryByText("Not backtested")).toBeNull()
		expect(reads()).toBe(2)

		// A run of another strategy, or a list that only repeats what the history shows, reads nothing.
		showRuns([{ run_id: "20261117-190000-000001", mode: "backtest", strategy: { name: "netting_dca" } }, ...ended])
		await new Promise((resolve) => setTimeout(resolve, 50))
		expect(reads()).toBe(2)
	})

	it("needs a saved revision before submitting", async () => {
		stubOperations({ "custom_strategy.get": () => ({ custom_strategy: detail({ ...summary({ current_revision: 0, current: null }), revisions: [] }) }) })
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		expect((await screen.findByRole("button", { name: "Submit for review" }) as HTMLButtonElement).disabled).toBe(true)
	})

	it("refuses to delete while an instance runs", async () => {
		stubOperations({
			"custom_strategy.get": () => ({ custom_strategy: detail() }),
			"custom_strategy.delete": () => failed("custom_strategy_in_use"),
		})
		await renderPage({ focus: { customId: "k7m2q9", revision: null } })
		fireEvent.click(await screen.findByRole("button", { name: "Delete" }))
		const dialog = await screen.findByRole("alertdialog")
		expect(within(dialog).getByText(/Delete “Netting DCA · ATR scaling” with its 2 revisions/)).toBeTruthy()
		fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }))
		expect(await screen.findByText("Stop every running instance of this custom strategy first.")).toBeTruthy()
	})
})
