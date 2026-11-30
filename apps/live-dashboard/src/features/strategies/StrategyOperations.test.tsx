// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "@/i18n"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import type { MarketplaceStrategy, Run, Strategy, WorkspaceProjection } from "@/model/types"
import { StrategyOperations } from "./StrategyOperations"
import { stubOperations } from "../../test/operations"

const strategy = (
	name: string,
	metrics?: { annualized_return_pct: number; max_drawdown_pct: number; sharpe: number },
): Strategy => ({
	name,
	display_name: name,
	content_locale: "en",
	presets: ["default"],
	venue_model: "single_venue",
	venue_model_supported: true,
	publisher_backtest: metrics
		? {
				period: { start: "2025-01-01T00:00:00Z", end: "2026-01-01T00:00:00Z" },
				metrics,
			}
		: null,
})

const localRun = (
	name: string,
	metrics: { annualized_return_pct: number; max_drawdown_pct: number; sharpe: number },
): Run => ({
	run_id: `${name}-local`,
	mode: "backtest",
	strategy: { name, preset: "default" },
	period: { start: "2026-02-01T00:00:00Z", end: "2026-03-01T00:00:00Z" },
	metrics,
})

const workspace = (): WorkspaceProjection => {
	const leg = {
		id: "BINANCE",
		venue: "BINANCE",
		markets: [{
			instrument_id: "BTCUSDT-PERP.BINANCE",
			bar_type: "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
			venue: "BINANCE",
			data_type: "bars",
		}],
		base_currency: "USDT",
		account_type: "USDT_FUTURES",
		oms_type: "NETTING",
		defaults: { starting_balance: 10_000, leverage: 5, maker_fee_bps: 2, taker_fee_bps: 5 },
		constraints: {
			starting_balance: { minimum: 1, maximum: 1_000_000 },
			leverage_options: [1, 5],
			fee_bps: { minimum: 0, maximum: 10_000 },
		},
	}
	return {
		schema_version: 1,
		strategy: { name: "Alpha", display_name: "Alpha", venue_model: "single_venue", venue_model_supported: true },
		configurations: [{ name: "default", source: "package" }],
		active_configuration: {
			name: "default",
			source: "package",
			revision: 0,
			stale: false,
			base_preset: "default",
			base_config_sha256: "a".repeat(64),
			selected_target_id: "BINANCE",
			targets: [{ id: "BINANCE", label: "BINANCE", venue_model: "single_venue", legs: [leg] }],
			settings: {
				starting_balances: { BINANCE: 10_000 },
				leverages: { BINANCE: 5 },
				maker_fee_bps: { BINANCE: 2 },
				taker_fee_bps: { BINANCE: 5 },
			},
			constraints: { BINANCE: leg.constraints },
			locked: { legs: [leg] },
		},
		capabilities: { period_days: [30, 90, 365], multi_venue_execution: false },
	}
}

async function renderOperations(strategies: Strategy[], runs: Run[] = [], marketplaceStrategies: MarketplaceStrategy[] = [],
	onCustomized?: (customId: string, notice: string) => void) {
	await initializeI18n("en")
	return render(
		<LocaleProvider initialLocale="en">
			<StrategyOperations
				strategies={strategies}
				runs={runs}
				startBacktest={vi.fn(async () => true)}
				deploy={vi.fn(async () => true)}
				job={null}
				remove={vi.fn(async () => undefined)}
				focusName=""
				onFocusHandled={() => undefined}
				marketplaceStrategies={marketplaceStrategies}
				onCustomized={onCustomized}
			/>
		</LocaleProvider>,
	)
}

const cardOrder = () => Array.from(document.querySelectorAll("article h3"), (node) => node.textContent)

describe("StrategyOperations", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("finds installed strategies by their localized display name", async () => {
		const installed = strategy("dynamic_multi_period_ema_pullback")
		installed.display_name = "动态多周期 EMA 回调"
		await renderOperations([installed, strategy("Unrelated")])
		const localBadge = screen.getByText("Local workspace")
		expect(localBadge.getAttribute("data-slot")).toBe("badge")
		expect(localBadge.childElementCount).toBe(0)

		fireEvent.change(screen.getByPlaceholderText("Filter asset or strategy"), { target: { value: "动态" } })

		expect(cardOrder()).toEqual(["动态多周期 EMA 回调"])
		expect(screen.getByText("1 installed")).toBeTruthy()
	})

	it("finds an installed strategy by its Marketplace identifier, however the separators are typed, and by asset", async () => {
		const installed = strategy("dynamic_position_management_daily_trading_strategy")
		installed.display_name = "动态仓位管理日内交易策略"
		installed.marketplace = { slug: "dynamic-position-management-daily-trading-strategy", version: "2.2.0" }
		installed.assets = ["SOL"]
		await renderOperations([installed, strategy("Unrelated")])
		const filter = screen.getByPlaceholderText("Filter asset or strategy")

		for (const value of ["dynamic-position-manage", " Dynamic_Position_Manage ", "dynamic position manage", "sol"]) {
			fireEvent.change(filter, { target: { value } })
			expect(cardOrder()).toEqual(["动态仓位管理日内交易策略"])
		}

		fireEvent.change(filter, { target: { value: "no-such-strategy" } })
		expect(cardOrder()).toEqual([])
		fireEvent.change(filter, { target: { value: "  " } })
		expect(cardOrder()).toHaveLength(2)
	})

	it("shows publisher metrics when no local backtest exists and preserves zero and negative values", async () => {
		const remote = vi.fn(async () => {
			throw new Error("installed strategies must not search the remote Marketplace")
		})
		vi.stubGlobal("fetch", remote)
		await renderOperations([strategy("Alpha", {
			annualized_return_pct: -2.5,
			max_drawdown_pct: 0,
			sharpe: -1.25,
		})])

		expect(screen.getByText("Publisher backtest · 2025/01/01 – 2026/01/01")).toBeTruthy()
		expect(screen.getByLabelText("Return (annualized): -2.50%")).toBeTruthy()
		expect(screen.getByLabelText("Max drawdown: 0.00%")).toBeTruthy()
		expect(screen.getByLabelText("Sharpe: -1.25")).toBeTruthy()
		expect(remote).not.toHaveBeenCalled()
	})

	it("uses the latest local backtest instead of publisher metrics", async () => {
		const installed = strategy("Alpha", {
			annualized_return_pct: 99,
			max_drawdown_pct: 99,
			sharpe: 99,
		})
		installed.marketplace = { slug: "alpha", version: "1.0.0", content_sha256: "a".repeat(64) }
		await renderOperations([installed], [
			localRun("Alpha", {
				annualized_return_pct: -4,
				max_drawdown_pct: 0,
				sharpe: -2,
			}),
			{
				...localRun("Alpha", {
					annualized_return_pct: 50,
					max_drawdown_pct: 50,
					sharpe: 50,
				}),
				run_id: "Alpha-older-local",
			},
		], [{
			slug: "alpha",
			version: "1.0.0",
			content_sha256: "a".repeat(64),
			name: "Alpha",
			summary: "Current Marketplace summary",
			backtest_start: "2026-04-01T00:00:00Z",
			backtest_end: "2026-05-01T00:00:00Z",
			annualized_return_pct: 88,
			max_drawdown_pct: 88,
			sharpe: 88,
		}])

		expect(screen.getByText("Backtest · 2026/02/01 – 2026/03/01")).toBeTruthy()
		expect(screen.getByLabelText("Return (annualized): -4.00%")).toBeTruthy()
		expect(screen.getByLabelText("Max drawdown: 0.00%")).toBeTruthy()
		expect(screen.getByLabelText("Sharpe: -2.00")).toBeTruthy()
		expect(screen.queryByText(/Publisher backtest/)).toBeNull()
	})

	it("reuses an exact Marketplace card snapshot ahead of stale package metrics without another request", async () => {
		const installed = strategy("Alpha", {
			annualized_return_pct: 1,
			max_drawdown_pct: 2,
			sharpe: 3,
		})
		installed.marketplace = { slug: "alpha", version: "1.0.0", content_sha256: "a".repeat(64) }
		const remote = vi.fn(async () => {
			throw new Error("the installed page must reuse the local Dashboard snapshot")
		})
		vi.stubGlobal("fetch", remote)

		await renderOperations([installed], [], [{
			slug: "alpha",
			version: "1.0.0",
			content_sha256: "a".repeat(64),
			name: "Alpha",
			summary: "Current Marketplace summary",
			backtest_start: "2026-04-01T00:00:00Z",
			backtest_end: "2026-05-01T00:00:00Z",
			annualized_return_pct: 12,
			max_drawdown_pct: 4,
			sharpe: 5,
		}])

		expect(screen.getByText("Publisher backtest · 2026/04/01 – 2026/05/01")).toBeTruthy()
		expect(screen.getByLabelText("Return (annualized): 12.00%")).toBeTruthy()
		expect(screen.getByLabelText("Max drawdown: 4.00%")).toBeTruthy()
		expect(screen.getByLabelText("Sharpe: 5.00")).toBeTruthy()
		expect(remote).not.toHaveBeenCalled()
	})

	it("does not apply a Marketplace snapshot for different installed content", async () => {
		const installed = strategy("Alpha", {
			annualized_return_pct: 1,
			max_drawdown_pct: 2,
			sharpe: 3,
		})
		installed.marketplace = { slug: "alpha", version: "1.0.0", content_sha256: "a".repeat(64) }

		await renderOperations([installed], [], [{
			slug: "alpha",
			version: "1.0.0",
			content_sha256: "b".repeat(64),
			name: "Alpha",
			summary: "Changed package",
			annualized_return_pct: 12,
			max_drawdown_pct: 4,
			sharpe: 5,
		}])

		expect(screen.getByLabelText("Return (annualized): 1.00%")).toBeTruthy()
		expect(screen.getByLabelText("Max drawdown: 2.00%")).toBeTruthy()
		expect(screen.getByLabelText("Sharpe: 3.00")).toBeTruthy()
	})

	it("shows placeholders when publisher benchmark data is unavailable", async () => {
		await renderOperations([strategy("Alpha")])

		expect(screen.getByText("Backtest period unavailable")).toBeTruthy()
		expect(screen.getAllByText("—")).toHaveLength(3)
	})

	it("sorts return, drawdown, and Sharpe by the same resolved metrics shown on cards", async () => {
		const alpha = strategy("Alpha", { annualized_return_pct: 1, max_drawdown_pct: 3, sharpe: 3 })
		const beta = strategy("Beta", { annualized_return_pct: 3, max_drawdown_pct: 2, sharpe: 1 })
		const gamma = strategy("Gamma", { annualized_return_pct: 100, max_drawdown_pct: 100, sharpe: 100 })
		await renderOperations(
			[alpha, beta, gamma],
			[localRun("Gamma", { annualized_return_pct: 2, max_drawdown_pct: 1, sharpe: 2 })],
		)

		expect(cardOrder()).toEqual(["Alpha", "Gamma", "Beta"])
		fireEvent.pointerDown(screen.getByRole("button", { name: "Sort strategies" }), { button: 0, ctrlKey: false })
		fireEvent.click(screen.getByRole("menuitemradio", { name: "Highest annualized return" }))
		expect(cardOrder()).toEqual(["Beta", "Gamma", "Alpha"])
		fireEvent.pointerDown(screen.getByRole("button", { name: "Sort strategies" }), { button: 0, ctrlKey: false })
		fireEvent.click(screen.getByRole("menuitemradio", { name: "Lowest maximum drawdown" }))
		expect(cardOrder()).toEqual(["Gamma", "Beta", "Alpha"])
	})

	it("keeps publisher benchmarks out of the workspace local backtest list", async () => {
		const host = stubOperations({ "workspace.configuration.open": () => ({ workspace: workspace() }) })
		await renderOperations([strategy("Alpha", {
			annualized_return_pct: 5,
			max_drawdown_pct: 2,
			sharpe: 1,
		})])
		fireEvent.click(screen.getByRole("button", { name: "View details: Alpha" }))

		expect(await screen.findByText("No backtest for “default” yet.")).toBeTruthy()
		expect(host.operations()).not.toContain("backtest.result.view")
	})

	it("leaves custom strategy revisions to their own page and creates one from an installed strategy", async () => {
		const original = strategy("netting_dca")
		original.display_name = "Netting DCA"
		original.marketplace = { slug: "netting-dca", version: "1.2.0" }
		const revision = { ...strategy("custom_k7m2q9_r1"), display_name: "Netting DCA · ATR r1", source: "custom" as const,
			marketplace: { source: "custom", slug: "custom-k7m2q9-r1", version: "0.0.1" } }
		const host = stubOperations({
			"workspace.configuration.open": () => ({ workspace: workspace() }),
			"custom_strategy.create": (args) => ({ custom_strategy: { custom_id: "k7m2q9", label_text: String(args.label),
				display_name: `Netting DCA · ${String(args.label)}` }, label_adjusted: false }),
		})
		const onCustomized = vi.fn()
		await renderOperations([original, revision], [], [], onCustomized)

		expect(cardOrder()).toEqual(["Netting DCA"])
		fireEvent.click(screen.getByRole("button", { name: "Open strategy" }))
		fireEvent.click(await screen.findByRole("button", { name: "Change parameters or logic" }))
		fireEvent.change(screen.getByLabelText("Label"), { target: { value: "八个汉字八个汉字多" } })
		expect(screen.getByText("18/16 (CJK characters count 2)")).toBeTruthy()
		fireEvent.change(screen.getByLabelText("Label"), { target: { value: "ATR scaling" } })
		fireEvent.click(screen.getByRole("button", { name: "Create" }))

		await waitFor(() => expect(onCustomized).toHaveBeenCalledWith("k7m2q9", "Created Netting DCA · ATR scaling"))
		expect(host.calls.find((call) => call.operation === "custom_strategy.create")?.args).toMatchObject({
			source_slug: "netting-dca", source_version: "1.2.0", label: "ATR scaling" })
	})
})
