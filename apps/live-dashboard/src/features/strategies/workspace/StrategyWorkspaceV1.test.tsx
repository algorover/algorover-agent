// @vitest-environment jsdom
import { dirname, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { compile } from "sass"
import { afterEach, describe, expect, it, vi } from "vitest"
import { useDashboardRoute } from "../../../app/routes"
import { initializeI18n } from "../../../i18n"
import { LocaleProvider } from "../../../i18n/LocaleProvider"
import type { BacktestRequest, WorkspaceProjection } from "../../../model/types"
import { failed, stubOperations } from "../../../test/operations"
import { StrategyWorkspaceV1 } from "./StrategyWorkspaceV1"

const workspaceStyles = compile(resolve(dirname(fileURLToPath(import.meta.url)), "../strategy.scss")).css

function projection(revision = 0, startingBalance = 10_000, managedSizing = false): WorkspaceProjection {
	const leg = {
		id: "BINANCE",
		venue: "BINANCE",
		markets: [{ instrument_id: "BTCUSDT-PERP.BINANCE", bar_type: "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", venue: "BINANCE", data_type: "bars" }],
		base_currency: "USDT",
		account_type: "USDT_FUTURES",
		oms_type: "NETTING",
		defaults: { starting_balance: 10_000, leverage: 5, maker_fee_bps: 2, taker_fee_bps: 5 },
		constraints: { starting_balance: { minimum: 1, maximum: 1_000_000 }, leverage_options: [1, 2, 3, 5, 20, 50, 100], fee_bps: { minimum: 0, maximum: 10_000 } },
	}
	const value: WorkspaceProjection = {
		schema_version: 1,
		strategy: { name: "sample", display_name: "Sample strategy", venue_model: "single_venue", venue_model_supported: true },
		configurations: [{ name: "default", source: revision ? "user_override" : "package" }],
		active_configuration: {
			name: "default",
			source: revision ? "user_override" : "package",
			revision,
			stale: false,
			base_preset: "default",
			base_config_sha256: "a".repeat(64),
			selected_target_id: "BINANCE",
			targets: [{ id: "BINANCE", label: "BINANCE", venue_model: "single_venue", legs: [leg] }],
			settings: { starting_balances: { BINANCE: startingBalance }, leverages: { BINANCE: 5 }, maker_fee_bps: { BINANCE: 2 }, taker_fee_bps: { BINANCE: 5 } },
			constraints: { BINANCE: leg.constraints },
			locked: { legs: [leg] },
		},
		capabilities: { period_days: [30, 90, 365], multi_venue_execution: false },
	}
	if (managedSizing) {
		value.schema_version = 2
		value.active_configuration.settings.order_fraction = 0.3
		value.active_configuration.settings.max_total_exposure_fraction = 1
		value.active_configuration.settings.max_equivalent_leverage = 5
		value.active_configuration.sizing = {
			method: "capital_fraction",
			scope: "single_position",
			defaults: { order_fraction: 0.3, max_total_exposure_fraction: 1, max_equivalent_leverage: 5 },
			constraints: {
				order_fraction: { minimum_exclusive: 0, maximum: 1 },
				max_total_exposure_fraction: { minimum_exclusive: 0, maximum: 100 },
				max_equivalent_leverage: { minimum_exclusive: 0, maximum: 125 },
			},
		}
	}
	return value
}

const projected = (workspace: WorkspaceProjection) => ({ workspace, resolved_plan: {}, workspace_revision: 0, workspace_digest: "d".repeat(64) })
const sample = { name: "sample", display_name: "Sample strategy", content_locale: "en", presets: ["default"], venue_model: "single_venue" as const }
const noop = async () => true
const installedSample = { ...sample, marketplace: { slug: "sample", version: "1.0.0" } }

const addTarget = (value: WorkspaceProjection, id: string) => {
	const first = value.active_configuration.targets[0]
	const leg = { ...first.legs[0], id, venue: id, defaults: { ...first.legs[0].defaults }, markets: [{ ...first.legs[0].markets[0], instrument_id: `BTC-USDT-SWAP.${id}`, venue: id }] }
	value.active_configuration.targets.push({ id, label: id, venue_model: "single_venue", legs: [leg] })
}
const open = (reasons: object[] = []) => ({ ok: true, reasons })
const closed = (code: string, parameters: object = {}) => ({ ok: false, reasons: [{ code, parameters }] })
const availability = (venues: object[], listings: object[] = []) =>
	({ strategy: "sample", version: "1.0.0", preset: "default", venues, listings })
const venueRow = (venue: string, parts: { source?: string; backtest?: object; run_demo?: object; run_live?: object } = {}) =>
	({ venue, source: "derived", backtest: open(), run_demo: open(), run_live: open(), ...parts })
const trigger = async (name: string) => {
	const button = await screen.findByRole("button", { name })
	fireEvent.pointerDown(button, { button: 0, ctrlKey: false })
}

describe("StrategyWorkspaceV1", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
		window.localStorage.clear()
	})

	it("keeps workspace actions below the summary and aligned at the start", async () => {
		stubOperations({ "workspace.configuration.open": () => projected(projection()) })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		const actions = (await screen.findByRole("button", { name: "Run backtest" })).parentElement
		const header = actions?.parentElement
		if (!actions || !header) throw new Error("Workspace header actions are missing")

		const style = document.createElement("style")
		style.textContent = workspaceStyles
		document.head.appendChild(style)
		try {
			expect(header.firstElementChild?.contains(screen.getByRole("heading", { name: "Sample strategy" }))).toBe(true)
			expect(header.lastElementChild).toBe(actions)
			expect(getComputedStyle(header).display).toBe("flex")
			expect(getComputedStyle(header).flexDirection).toBe("column")
			expect(getComputedStyle(actions).justifyContent).toBe("flex-start")
			expect(getComputedStyle(actions).flexWrap).toBe("wrap")
		} finally {
			style.remove()
		}
	})

	it("opens only the selected configuration and executes its recovered values", async () => {
		const startBacktest = vi.fn(async () => true)
		const host = stubOperations({
			"workspace.configuration.open": (args) => {
				const recovered = args.configuration === "conservative"
				const value = projection(recovered ? 2 : 1, recovered ? 100_000 : 12_000)
				value.active_configuration.name = String(args.configuration)
				value.configuration_recovered = recovered
				value.configurations = ["default", "conservative", "aggressive"].map((name) => ({ name, source: "user_override" }))
				return projected(value)
			},
		})
		await initializeI18n("zh-CN")
		render(<LocaleProvider initialLocale="zh-CN"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={startBacktest} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "conservative" }))
		expect((await screen.findByRole("status")).textContent).toBe("此配置已自动恢复为当前版本默认值。")
		expect(host.calls.map((call) => call.args.configuration)).toEqual(["default", "conservative"])
		expect(screen.getByDisplayValue("100000")).toBeTruthy()
		// Use translated action names from the active locale, just as the component does.
		const { tr } = await import("../../../api/client")
		fireEvent.click(screen.getByRole("button", { name: tr("strategies.runBacktest") }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getByRole("button", { name: tr("strategies.startBacktest") }))
		await waitFor(() => expect(startBacktest).toHaveBeenCalledWith(expect.objectContaining({
			configuration: "conservative", configuration_revision: 2, base_config_sha256: "a".repeat(64),
		})))
	})

	it("keeps strategy information visible when defaults cannot be restored", async () => {
		stubOperations({ "workspace.configuration.open": () => failed("workspace_defaults_invalid") })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={{ ...sample, description: "Strategy information" }} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		expect(await screen.findByText("The installed strategy’s default configuration is invalid. Update or reinstall the strategy.")).toBeTruthy()
		expect(screen.getByRole("heading", { name: "Sample strategy" })).toBeTruthy()
		expect(screen.getByText("Strategy information")).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Run backtest" })).toBeNull()
	})

	it("does not leave the previous configuration executable after a failed switch", async () => {
		stubOperations({ "workspace.configuration.open": (args) => {
			if (args.configuration === "broken") return failed("workspace_storage_error")
			const value = projection(1)
			value.configurations.push({ name: "broken", source: "user_created" })
			return projected(value)
		} })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "broken" }))
		expect(await screen.findByText("The configuration could not be restored on disk. Check local file access and try again.")).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Run backtest" })).toBeNull()
		expect(screen.getByRole("heading", { name: "Sample strategy" })).toBeTruthy()
	})

	it("ignores a recovery response after navigating to another strategy", async () => {
		let resolveFirst!: (value: unknown) => void
		const first = new Promise((resolve) => { resolveFirst = resolve })
		const host = stubOperations({ "workspace.configuration.open": (args) =>
			args.strategy === "sample" ? first : projected(projection(3, 9999)),
		})
		await initializeI18n("en")
		const props = { runs: [], startBacktest: noop, deploy: noop, job: null, onBack: () => undefined }
		const view = render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 {...props} strategy={sample} /></LocaleProvider>)
		await waitFor(() => expect(host.calls).toHaveLength(1))
		view.rerender(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 {...props} strategy={{ ...sample, name: "second", display_name: "Second strategy" }} /></LocaleProvider>)
		expect(await screen.findByDisplayValue("9999")).toBeTruthy()
		const recovered = projection(2, 100_000)
		recovered.configuration_recovered = true
		await act(async () => resolveFirst(projected(recovered)))
		expect(screen.getByDisplayValue("9999")).toBeTruthy()
		expect(screen.getByRole("heading", { name: "Second strategy" })).toBeTruthy()
		expect(screen.queryByRole("status")).toBeNull()
	})

	it("asks before unsaved edits are lost to another page, a different configuration or the strategy list", async () => {
		const host = stubOperations({ "workspace.configuration.open": (args) => {
			const value = projection(1, args.configuration === "second" ? 20_000 : 10_000)
			value.configurations.push({ name: "second", source: "user_created" })
			value.active_configuration.name = String(args.configuration)
			return projected(value)
		} })
		const onBack = vi.fn()
		function Shell() {
			const { route, navigate } = useDashboardRoute()
			return <>
				<button onClick={() => navigate("credentials")}>Credentials</button>
				{route === "strategies"
					? <StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={onBack} />
					: <p>Credentials page</p>}
			</>
		}
		window.history.replaceState({}, "", "/#/strategies")
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><Shell /></LocaleProvider>)
		const balance = () => screen.getByLabelText("Backtest starting balance") as HTMLInputElement
		const edit = async () => {
			await screen.findByLabelText("Backtest starting balance")
			fireEvent.change(balance(), { target: { value: "98765" } })
			expect(screen.getAllByText("Unsaved changes").length).toBeGreaterThan(0)
		}
		const answer = async (name: string) => {
			const dialog = (await screen.findByText("Discard your changes?")).closest<HTMLElement>('[role="dialog"]')!
			expect(within(dialog).getByText("Your edits to “default” have not been saved.")).toBeTruthy()
			fireEvent.click(within(dialog).getByRole("button", { name }))
			await waitFor(() => expect(screen.queryByText("Discard your changes?")).toBeNull())
		}

		// Nothing edited: the page changes at once.
		await screen.findByLabelText("Backtest starting balance")
		fireEvent.click(screen.getByRole("button", { name: "Credentials" }))
		await waitFor(() => expect(window.location.hash).toBe("#/credentials"))
		act(() => { window.location.hash = "#/strategies"; window.dispatchEvent(new HashChangeEvent("hashchange")) })

		await edit()
		fireEvent.click(screen.getByRole("button", { name: "Credentials" }))
		await answer("Cancel")
		expect(window.location.hash).toBe("#/strategies")
		expect(balance().value).toBe("98765")

		// Browser Back: the address has already changed when the page hears of it.
		act(() => { window.location.hash = "#/marketplace"; window.dispatchEvent(new HashChangeEvent("hashchange")) })
		expect(window.location.hash).toBe("#/strategies")
		await answer("Cancel")
		expect(balance().value).toBe("98765")

		fireEvent.click(screen.getByRole("button", { name: "second" }))
		await answer("Cancel")
		expect(host.calls.filter((call) => call.args.configuration === "second")).toHaveLength(0)
		fireEvent.click(screen.getByRole("button", { name: "All strategies" }))
		await answer("Cancel")
		expect(onBack).not.toHaveBeenCalled()
		fireEvent.click(screen.getByRole("button", { name: "All strategies" }))
		await answer("Discard changes")
		expect(onBack).toHaveBeenCalledTimes(1)

		fireEvent.click(screen.getByRole("button", { name: "Credentials" }))
		await answer("Discard changes")
		await waitFor(() => expect(window.location.hash).toBe("#/credentials"))
		act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")) })
		expect(await screen.findByText("Credentials page")).toBeTruthy()
		window.history.replaceState({}, "", "/")
	})

	it("saves the five-field projection before opening the time-only backtest review", async () => {
		let current = projection()
		const host = stubOperations({
			"workspace.configuration.open": () => projected(current),
			"workspace.configuration.save": (args) => {
				const settings = args.settings as { starting_balances: { BINANCE: number }; leverages: { BINANCE: number } }
				current = projection(1, settings.starting_balances.BINANCE)
				current.active_configuration.settings.leverages = settings.leverages
				return projected(current)
			},
		})
		const startBacktest = vi.fn(async () => true)
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={startBacktest} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)

		expect((await screen.findAllByText("Single venue only")).length).toBeGreaterThan(0)
		expect(screen.getByLabelText("Exchange")).toBeTruthy()
		expect(screen.getByLabelText(/Trading pair/)).toBeTruthy()
		expect(screen.getByLabelText("Backtest starting balance")).toBeTruthy()
		expect(screen.queryByLabelText("Order multiplier")).toBeNull()
		expect(screen.queryByLabelText("Maximum leverage")).toBeNull()
		expect((screen.getByLabelText("Backtest maker fee (bps)") as HTMLInputElement).value).toBe("2")
		expect((screen.getByLabelText("Backtest taker fee (bps)") as HTMLInputElement).value).toBe("5")
		expect((screen.getByDisplayValue("BTCUSDT-PERP") as HTMLInputElement).disabled).toBe(true)
		const orderedLabels = Array.from(document.querySelectorAll(".workspace-v1-settings-grid > label")).map(
			(label) => label.childNodes[0]?.textContent?.replace("🔒", "").trim(),
		)
		expect(orderedLabels).toEqual([
			"Exchange",
			"Trading pair",
			"Backtest starting balance",
			"Base currency",
			"Backtest maker fee (bps)",
			"Backtest taker fee (bps)",
			"Account type",
			"Order management type",
		])

		const startingBalance = screen.getByLabelText("Backtest starting balance") as HTMLInputElement
		fireEvent.change(startingBalance, { target: { value: "" } })
		expect(startingBalance.getAttribute("aria-invalid")).toBe("true")
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(true)
		fireEvent.change(startingBalance, { target: { value: "12000" } })
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(false)
		expect(screen.getAllByText("Unsaved changes").length).toBeGreaterThan(0)
		fireEvent.click(screen.getByRole("button", { name: "Run backtest" }))
		const saveDialog = await screen.findByRole("dialog")
		fireEvent.click(within(saveDialog).getAllByRole("button", { name: "Save current" }).at(-1)!)

		const reviewTitle = await screen.findByText("Review backtest settings")
		const backtestDialog = reviewTitle.closest<HTMLElement>('[role="dialog"]')!
		fireEvent.click(within(backtestDialog).getByRole("button", { name: "30D" }))
		fireEvent.click(within(backtestDialog).getByRole("button", { name: "Start backtest" }))
		await waitFor(() => expect(startBacktest).toHaveBeenCalledWith({
			strategy: "sample",
			configuration: "default",
			configuration_revision: 1,
			base_config_sha256: "a".repeat(64),
			period_days: 30,
		}))
		const save = host.calls.find((call) => call.operation === "workspace.configuration.save")
		expect(save?.args).toEqual({
			strategy: "sample",
			configuration: "default",
			base_configuration: "default",
			expected_revision: null,
			target_id: "BINANCE",
			settings: { starting_balances: { BINANCE: 12000 }, leverages: { BINANCE: 5 }, maker_fee_bps: { BINANCE: 2 }, taker_fee_bps: { BINANCE: 5 } },
			locale: "en",
		})
	})

	it("deploys the saved configuration to the venue of its target", async () => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection(2)),
			"credentials.list": () => ({ credentials: [{ venue: "BINANCE", modes: { demo: [], live: [] } }] }),
		})
		const deploy = vi.fn(async () => true)
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={deploy} job={null} onBack={() => undefined} /></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		const start = await within(dialog).findByRole("button", { name: "Start demo" })
		await waitFor(() => expect(start.hasAttribute("disabled")).toBe(false))
		fireEvent.click(start)
		await waitFor(() => expect(deploy).toHaveBeenCalledWith({
			mode: "demo",
			venue: "BINANCE",
			strategy: "sample",
			configuration: "default",
			configuration_revision: 2,
			base_config_sha256: "a".repeat(64),
		}))
	})

	it("submits a backtest once while pending and permits retry after a definite failure", async () => {
		stubOperations({ "workspace.configuration.open": () => projected(projection()) })
		let finish: (success: boolean) => void = () => undefined
		const startBacktest = vi.fn()
			.mockImplementationOnce(() => new Promise<boolean>((resolve) => { finish = resolve }))
			.mockResolvedValue(true)
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]}
			startBacktest={startBacktest} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
		const submit = within(await screen.findByRole("dialog")).getByRole("button", { name: "Start backtest" })
		fireEvent.click(submit)
		expect(submit.hasAttribute("disabled")).toBe(true)
		fireEvent.click(submit)
		expect(startBacktest).toHaveBeenCalledTimes(1)
		await act(async () => finish(false))
		expect(submit.hasAttribute("disabled")).toBe(false)
		fireEvent.click(submit)
		await waitFor(() => expect(startBacktest).toHaveBeenCalledTimes(2))
	})

	it.each(["demo", "live"] as const)("submits %s deployment once while pending", async (mode) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"credentials.list": () => ({ credentials: [{ venue: "BINANCE", modes: { demo: [], live: [] } }] }),
		})
		let finish: (success: boolean) => void = () => undefined
		const deploy = vi.fn().mockImplementation(() => new Promise<boolean>((resolve) => { finish = resolve }))
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]}
			startBacktest={noop} deploy={deploy} job={null} onBack={() => undefined} /></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		if (mode === "live") {
			fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
			fireEvent.click(await within(dialog).findByRole("button", { name: "Review live deployment" }))
			expect((within(dialog).getByLabelText("I understand this will submit real orders.") as HTMLInputElement).checked).toBe(true)
		}
		const submit = await within(dialog).findByRole("button", { name: mode === "live" ? "Start live" : "Start demo" })
		await waitFor(() => expect(submit.hasAttribute("disabled")).toBe(false))
		fireEvent.click(submit)
		expect(submit.hasAttribute("disabled")).toBe(true)
		fireEvent.click(submit)
		expect(deploy).toHaveBeenCalledTimes(1)
		await act(async () => finish(false))
		expect(submit.hasAttribute("disabled")).toBe(false)
	})

	it("shows but does not execute a multi-venue projection", async () => {
		const multi = projection()
		multi.strategy.venue_model = "multi_venue"
		multi.strategy.venue_model_supported = false
		multi.active_configuration.targets[0].venue_model = "multi_venue"
		multi.active_configuration.targets[0].legs.push({ ...multi.active_configuration.targets[0].legs[0], id: "OKX", venue: "OKX" })
		stubOperations({ "workspace.configuration.open": () => projected(multi) })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={{ ...sample, venue_model: "multi_venue" }} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		expect(await screen.findByText("Multi-venue execution is not available in Strategy Workspace v1.")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Run backtest" }).hasAttribute("disabled")).toBe(true)
		expect(screen.getByRole("button", { name: "Deploy" }).hasAttribute("disabled")).toBe(true)
	})

	it.each([
		{ currency: "USDT", expected: "97,122.85 USDT" },
		{ currency: "USD", expected: "97,122.85 USD" },
		{ currency: undefined, expected: "97,122.85" },
	])("shows legacy total PnL in the run currency ($currency)", async ({ currency, expected }) => {
		const host = stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, metrics: { realized_pnl: 97122.85 },
				venues: currency ? [{ base_currency: currency }] : [],
			} }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		// The currency is a small unit after the number; the cell's full text is still "amount currency".
		expect(await screen.findByText((_, node) => node?.tagName === "B" && node.textContent === expected)).toBeTruthy()
		expect(screen.queryByText(/US\$/)).toBeNull()
		expect(screen.queryByText("Realized PnL")).toBeNull()
		expect(screen.queryByText("Unrealized P&L")).toBeNull()
		expect(host.calls.find((call) => call.operation === "backtest.result.view")?.args).toEqual({ run_ref: "run-1" })
	})

	it.each([
		{ name: "profit", value: 12.5, tone: "workspace-v1-positive-metric" },
		{ name: "loss", value: -12.5, tone: "workspace-v1-negative-metric" },
		{ name: "flat", value: 0, tone: "" },
	])("colors return and legacy total PnL by sign ($name)", async ({ value, tone }) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, metrics: { realized_pnl: value, annualized_return_pct: value },
			} }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		const pnl = (await screen.findByText("Total P&L")).parentElement
		expect(pnl?.className ?? "").toBe(tone)
		expect(screen.getByText(`${value.toFixed(2)}%`).parentElement?.className ?? "").toBe(tone)
	})

	it.each([
		{ total: 17, realized: 7, unrealized: 10 },
		{ total: 0, realized: 0, unrealized: 0 },
	])("shows only total PnL for current results, preserving zero ($total)", async ({ total, realized, unrealized }) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, venues: [{ base_currency: "USDT" }],
				metrics: { pnl_schema_version: 2, total_pnl: total, realized_pnl: realized, unrealized_pnl: unrealized },
			} }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		expect((await screen.findByText("Total P&L")).parentElement?.textContent).toContain(`${total.toFixed(2)} USDT`)
		expect(screen.queryByText("Realized PnL")).toBeNull()
		expect(screen.queryByText("Unrealized P&L")).toBeNull()
	})

	it.each([
		{ name: "venue rates", run: { venues: [{ base_currency: "USDC", adapter: "DYDX", maker_fee_bps: 2, taker_fee_bps: 5 }] }, cell: "Maker 2 bps · Taker 5 bps", list: null },
		{ name: "old record", run: { venues: [{ base_currency: "USDC" }] }, cell: null, list: null },
		{
			name: "per-instrument record",
			run: {
				venues: [{ base_currency: "USDC", adapter: "DYDX", maker_fee_bps: 2, taker_fee_bps: 5 }],
				instrument_fees: [{ instrument_id: "BTC-USD-PERP.DYDX", maker_fee_bps: 1, taker_fee_bps: 4, maker_source: "user_override", taker_source: "user_override" }],
			},
			cell: null, list: /BTC-USD-PERP\.DYDX · Maker: 1 bps/,
		},
	])("shows the run fee rates in the facts row ($name)", async ({ run, cell, list }) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, metrics: { realized_pnl: 1 }, ...run,
			} }),
		})
		await initializeI18n("en")
		const { container } = render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		await screen.findByText("Total P&L")
		const facts = container.querySelector(".backtest-period")
		expect(facts?.children.length).toBe(cell ? 4 : 3)
		if (cell) expect(facts?.lastElementChild?.textContent).toBe(`Fees${cell}`)
		// Fee rates shown in the info bar are not repeated in the notes area; with no notes at all the notes area is empty (hidden by the styles).
		const notes = container.querySelector(".workspace-v1-assumptions")
		if (list) expect(notes?.textContent).toMatch(list)
		else expect(notes?.childElementCount).toBe(0)
	})

	it.each([
		{ runId: "old-run", assumptions: [{ venue: "DYDX", from_currency: "USD", to_currency: "USDC", rate: 1 }], expected: true },
		{ runId: "new-run", assumptions: [{ venue: "DYDX", from_currency: "USD", to_currency: "USDC", rate: 1 }], expected: true },
		{ runId: "other-venue", assumptions: [{ venue: "HYPERLIQUID", from_currency: "USD", to_currency: "USDC", rate: 1 }], expected: false },
		{ runId: "missing-assumptions", assumptions: undefined, expected: false },
	])("shows dYdX assumptions only when saved in the result ($runId)", async ({ runId, assumptions, expected }) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: runId, mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, metrics: { realized_pnl: 1 },
				markets: [{ instrument_id: "BTC-USD-PERP.DYDX" }],
				settlement_exchange_rate_assumptions: assumptions,
			} }),
		})
		await initializeI18n("zh-CN")
		render(<LocaleProvider initialLocale="zh-CN"><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: runId, mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		await screen.findByText("DYDX")
		expect(Boolean(screen.queryByText(/此回测未计入资金费率/))).toBe(expected)
	})

	it.each([
		{ locale: "zh-CN", text: "此回测未计入资金费率。成交手续费和持仓盈亏按回测引擎对应币种的精度舍入，USD 与 USDC 按 1:1 换算。图表曲线独立计算，可能产生少量舍入差异。" },
		{ locale: "zh-TW", text: "此回測未計入資金費率。成交手續費和持倉損益按回測引擎對應幣種的精度捨入，USD 與 USDC 按 1:1 換算。圖表曲線獨立計算，可能產生少量捨入差異。" },
		{ locale: "en", text: "This backtest excludes funding rates. Fill fees and position PnL are rounded to the respective currency precision used by the backtest engine. USD and USDC are converted at 1:1. Chart curves are calculated separately and may differ slightly due to rounding." },
		{ locale: "ko", text: "이 백테스트에는 펀딩비가 반영되지 않습니다. 체결 수수료와 포지션 손익은 백테스트 엔진이 사용하는 각 통화의 정밀도에 맞춰 반올림되며, USD와 USDC는 1:1로 환산됩니다. 차트 곡선은 별도로 계산되므로 반올림에 따른 작은 차이가 발생할 수 있습니다." },
	] as const)("renders the complete dYdX assumptions in $locale", async ({ locale, text }) => {
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: {
				run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" },
				configuration: { name: "default" }, metrics: { realized_pnl: 1 },
				settlement_exchange_rate_assumptions: [{ venue: "DYDX", from_currency: "USD", to_currency: "USDC", rate: 1 }],
			} }),
		})
		await initializeI18n(locale)
		render(<LocaleProvider initialLocale={locale}><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		expect(await screen.findByText(text)).toBeTruthy()
	})

	it("opens the selected run's fills from the result card", async () => {
		const host = stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": () => ({ run: { run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } } }),
			"backtest.result.fills": () => ({ items: [], total: 0, has_more: false, instruments: [] }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1
			strategy={sample}
			runs={[{ run_id: "run-1", mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } }]}
			startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Fills" }))
		expect(await screen.findByText("This backtest has no fills.")).toBeTruthy()
		expect(host.calls.find((call) => call.operation === "backtest.result.fills")?.args).toEqual({ run_ref: "run-1", limit: 50, offset: 0 })
	})

	it("keeps one fills dialog when a finished backtest replaces the shown run", async () => {
		const run = (id: string) => ({ run_id: id, mode: "backtest", strategy: { name: "sample", preset: "default" }, configuration: { name: "default" } })
		const host = stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"backtest.result.view": (args) => ({ run: { ...run(String(args.run_ref)), timeseries: [{ ts: "2026-01-01T00:00:00Z", equity: 10_000 }, { ts: "2026-01-02T00:00:00Z", equity: 10_100 }] } }),
			"backtest.result.fills": () => ({ items: [], total: 0, has_more: false, instruments: [] }),
		})
		await initializeI18n("en")
		const tree = (runs: ReturnType<typeof run>[]) => <LocaleProvider initialLocale="en"><StrategyWorkspaceV1
			strategy={sample} runs={runs} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined}
		/></LocaleProvider>
		const view = render(tree([run("run-1")]))
		fireEvent.click(await screen.findByRole("button", { name: "Fills" }))
		expect(await screen.findByRole("dialog")).toBeTruthy()
		view.rerender(tree([run("run-2"), run("run-1")]))
		await waitFor(() => expect(host.calls.some((call) => call.operation === "backtest.result.fills" && call.args.run_ref === "run-2")).toBe(true))
		await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)) })
		expect(screen.getAllByRole("dialog")).toHaveLength(1)
		fireEvent.click(screen.getByRole("button", { name: "Close" }))
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
	})

	it("locks managed capital fraction while saving editable leverage fields", async () => {
		let current = projection(0, 10_000, true)
		current.active_configuration.settings.order_fraction = 0.4
		current.active_configuration.sizing!.defaults.order_fraction = 0.4
		const savedSettings: WorkspaceProjection["active_configuration"]["settings"][] = []
		stubOperations({
			"workspace.configuration.open": () => projected(current),
			"workspace.configuration.save": (args) => {
				const settings = args.settings as WorkspaceProjection["active_configuration"]["settings"]
				savedSettings.push(settings)
				current = projection(1, settings.starting_balances.BINANCE, true)
				current.active_configuration.settings = settings
				return projected(current)
			},
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)

		const orderFraction = await screen.findByLabelText(/Capital per order/)
		const maxLeverage = await screen.findByLabelText(/Maximum leverage/)
		expect((orderFraction as HTMLInputElement).disabled).toBe(true)
		expect((orderFraction as HTMLInputElement).value).toBe("0.4")
		fireEvent.pointerDown(await screen.findByLabelText("Order multiplier"), { button: 0, ctrlKey: false })
		const leverageOption = await screen.findByRole("menuitemradio", { name: "3×" })
		fireEvent.pointerDown(leverageOption, { button: 0, ctrlKey: false })
		fireEvent.click(leverageOption)
		fireEvent.keyDown(document, { key: "Escape" })
		await waitFor(() => expect(screen.queryByRole("menuitemradio", { name: "3×" })).toBeNull())
		fireEvent.change(maxLeverage, { target: { value: "2" } })
		fireEvent.click(screen.getByRole("button", { name: "Save config" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)

		await waitFor(() => expect(savedSettings).toHaveLength(1))
		expect(savedSettings[0]?.leverages).toEqual({ BINANCE: 3 })
		expect(savedSettings[0]?.max_equivalent_leverage).toBe(2)
		expect(savedSettings[0]?.order_fraction).toBe(0.4)
	})

	function withOkx(value: WorkspaceProjection) {
		const leg = {
			...value.active_configuration.targets[0].legs[0],
			id: "OKX",
			venue: "OKX",
			markets: [{ instrument_id: "BTC-USDT-SWAP.OKX", bar_type: "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", venue: "OKX", data_type: "bars" }],
			defaults: { starting_balance: 5_000, leverage: 2, maker_fee_bps: 2, taker_fee_bps: 5 },
			constraints: { starting_balance: { minimum: 1, maximum: 1_000_000 }, leverage_options: [1, 2, 3, 5, 10], fee_bps: { minimum: 0, maximum: 10_000 } },
		}
		value.active_configuration.targets.push({ id: "OKX", label: "OKX", venue_model: "single_venue", legs: [leg] })
		value.active_configuration.constraints.OKX = leg.constraints
		return value
	}

	async function choose(label: string, option: string) {
		fireEvent.pointerDown(await screen.findByLabelText(label), { button: 0, ctrlKey: false })
		const item = await screen.findByRole("menuitemradio", { name: option })
		fireEvent.pointerDown(item, { button: 0, ctrlKey: false })
		fireEvent.click(item)
		fireEvent.keyDown(document, { key: "Escape" })
		await waitFor(() => expect(screen.queryByRole("menuitemradio", { name: option })).toBeNull())
	}

	function renderSizedVenues(current: WorkspaceProjection, saved: { target_id: unknown; settings: WorkspaceProjection["active_configuration"]["settings"] }[] = []) {
		stubOperations({
			"workspace.configuration.open": () => projected(current),
			"workspace.configuration.save": (args) => {
				saved.push({ target_id: args.target_id, settings: args.settings as WorkspaceProjection["active_configuration"]["settings"] })
				return projected(current)
			},
		})
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
	}

	it("keeps sizing and a supported order multiplier when switching venues", async () => {
		const saved: { target_id: unknown; settings: WorkspaceProjection["active_configuration"]["settings"] }[] = []
		await initializeI18n("en")
		renderSizedVenues(withOkx(projection(0, 10_000, true)), saved)

		fireEvent.change(await screen.findByLabelText(/Maximum leverage/), { target: { value: "4" } })
		await choose("Order multiplier", "3×")
		await choose("Exchange", "OKX")

		expect((screen.getByLabelText(/Maximum leverage/) as HTMLInputElement).value).toBe("4")
		expect((screen.getByLabelText(/Capital per order/) as HTMLInputElement).value).toBe("0.3")
		expect(screen.getByLabelText("Order multiplier").textContent).toContain("3×")
		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("5000")
		fireEvent.click(screen.getByRole("button", { name: "Save config" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)

		await waitFor(() => expect(saved).toHaveLength(1))
		expect(saved[0]?.target_id).toBe("OKX")
		expect(saved[0]?.settings.leverages).toEqual({ OKX: 3 })
		expect(saved[0]?.settings.max_equivalent_leverage).toBe(4)
		expect(saved[0]?.settings.order_fraction).toBe(0.3)
		expect(saved[0]?.settings.max_total_exposure_fraction).toBe(1)
	})

	it("restores the saved venue without leaving unsaved changes", async () => {
		await initializeI18n("en")
		renderSizedVenues(withOkx(projection(0, 10_000, true)))

		await choose("Exchange", "OKX")
		expect(await screen.findByText("Unsaved changes")).toBeTruthy()
		await choose("Exchange", "BINANCE")

		expect(await screen.findByText("All changes saved")).toBeTruthy()
		expect((screen.getByLabelText(/Maximum leverage/) as HTMLInputElement).value).toBe("5")
		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("10000")
	})

	it("keeps a balance and fees the user set when switching venues, and lets untouched ones follow the venue", async () => {
		const saved: { target_id: unknown; settings: WorkspaceProjection["active_configuration"]["settings"] }[] = []
		await initializeI18n("en")
		const workspace = withOkx(projection(0, 10_000, true))
		workspace.active_configuration.targets[1].legs[0].defaults.taker_fee_bps = 4
		renderSizedVenues(workspace, saved)

		fireEvent.change(await screen.findByLabelText(/starting balance/), { target: { value: "2000" } })
		fireEvent.change(screen.getByLabelText(/maker fee/), { target: { value: "1" } })
		await choose("Exchange", "OKX")

		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("2000")
		expect((screen.getByLabelText(/maker fee/) as HTMLInputElement).value).toBe("1")
		expect((screen.getByLabelText(/taker fee/) as HTMLInputElement).value).toBe("4")
		await choose("Exchange", "BINANCE")
		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("2000")
		expect((screen.getByLabelText(/maker fee/) as HTMLInputElement).value).toBe("1")
		expect((screen.getByLabelText(/taker fee/) as HTMLInputElement).value).toBe("5")
		await choose("Exchange", "OKX")
		fireEvent.click(screen.getByRole("button", { name: "Save config" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)

		await waitFor(() => expect(saved).toHaveLength(1))
		expect(saved[0]?.settings.starting_balances).toEqual({ OKX: 2000 })
		expect(saved[0]?.settings.maker_fee_bps).toEqual({ OKX: 1 })
		expect(saved[0]?.settings.taker_fee_bps).toEqual({ OKX: 4 })
	})

	it("keeps a saved balance that differs from the venue default when switching venues", async () => {
		await initializeI18n("en")
		renderSizedVenues(withOkx(projection(1, 2_000, true)))

		await choose("Exchange", "OKX")
		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("2000")
		await choose("Exchange", "BINANCE")
		expect((screen.getByLabelText(/starting balance/) as HTMLInputElement).value).toBe("2000")
		expect(await screen.findByText("All changes saved")).toBeTruthy()
	})

	it("explains an order multiplier the new venue does not offer", async () => {
		await initializeI18n("en")
		renderSizedVenues(withOkx(projection(0, 10_000, true)))

		await choose("Order multiplier", "100×")
		await choose("Exchange", "OKX")

		expect(screen.getByLabelText("Order multiplier").textContent).toContain("2×")
		expect(screen.getByText("OKX does not offer 100×, so the order multiplier was set to its default 2×.")).toBeTruthy()
		await choose("Order multiplier", "3×")
		expect(screen.queryByText(/does not offer/)).toBeNull()
	})

	it("blocks saving an empty or out-of-range maximum leverage", async () => {
		await initializeI18n("en")
		renderSizedVenues(withOkx(projection(0, 10_000, true)))

		const maxLeverage = await screen.findByLabelText(/Maximum leverage/)
		fireEvent.change(maxLeverage, { target: { value: "" } })
		await choose("Exchange", "OKX")
		expect((screen.getByLabelText(/Maximum leverage/) as HTMLInputElement).value).toBe("")
		expect(screen.getByLabelText(/Maximum leverage/).getAttribute("aria-invalid")).toBe("true")
		expect(screen.getByText("Required")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(true)

		fireEvent.change(screen.getByLabelText(/Maximum leverage/), { target: { value: "200" } })
		expect(screen.getByText("Must be greater than 0 and at most 125.")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(true)

		fireEvent.change(screen.getByLabelText(/Maximum leverage/), { target: { value: "3" } })
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(false)
	})

	it("marks an out-of-range starting balance or fee on the field before the save dialog can open", async () => {
		stubOperations({ "workspace.configuration.open": () => projected(projection()) })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)

		const balance = await screen.findByLabelText(/Backtest starting balance/) as HTMLInputElement
		fireEvent.change(balance, { target: { value: "0" } })
		expect(balance.getAttribute("aria-invalid")).toBe("true")
		expect(screen.getByText("Must be between 1 and 1,000,000.")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(true)

		fireEvent.change(balance, { target: { value: "12000" } })
		expect(balance.getAttribute("aria-invalid")).toBe("false")
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(false)

		const fee = screen.getByLabelText(/Backtest maker fee/) as HTMLInputElement
		fireEvent.change(fee, { target: { value: "-1" } })
		expect(fee.getAttribute("aria-invalid")).toBe("true")
		expect(screen.getByText("Must be between 0 and 10,000.")).toBeTruthy()
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(true)
		fireEvent.change(fee, { target: { value: "" } })
		expect(screen.getByRole("button", { name: "Save config" }).hasAttribute("disabled")).toBe(false)
	})

	it("shows why a save was refused inside the save dialog, naming the setting", async () => {
		let refusal = failed("invalid_product_input", {
			parameters: { field: "starting_balances", reason: "range", minimum: 1, maximum: 1_000_000_000_000, minimum_exclusive: false },
		})
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"workspace.configuration.save": () => refusal,
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)

		const balance = await screen.findByLabelText(/Backtest starting balance/)
		fireEvent.change(balance, { target: { value: "12000" } })
		fireEvent.click(screen.getByRole("button", { name: "Save config" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)
		expect((await within(dialog).findByRole("alert")).textContent).toBe(
			"“Backtest starting balance” must be between 1 and 1,000,000,000,000. Change it and save again.")

		// A refusal with nothing to say about a setting (a revision conflict, say) still shows in the dialog.
		refusal = failed("invalid_product_input")
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)
		await waitFor(() => expect(within(dialog).getByRole("alert").textContent).toBe("The submitted values are invalid."))

		// Editing the value retires the refusal.
		fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
		fireEvent.change(screen.getByLabelText(/Backtest starting balance/), { target: { value: "13000" } })
		expect(screen.queryByText("The submitted values are invalid.")).toBeNull()
	})

	it("states the configuration naming rule before the user types and keeps the error separate", async () => {
		const saved = vi.fn(() => projected(projection()))
		stubOperations({
			"workspace.configuration.open": () => projected(projection()),
			"workspace.configuration.save": saved,
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)

		fireEvent.change(await screen.findByLabelText(/Backtest starting balance/), { target: { value: "12000" } })
		fireEvent.click(screen.getByRole("button", { name: "Save config" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.click(within(dialog).getByRole("button", { name: /^Save as new/ }))

		const rule = "Lowercase letters, numbers, underscores, and hyphens. Start with a letter."
		const name = within(dialog).getByRole("textbox") as HTMLInputElement
		expect(within(dialog).getByText(rule).id).toBe(name.getAttribute("aria-describedby"))
		expect(name.maxLength).toBe(80)
		expect(within(dialog).queryByRole("alert")).toBeNull()

		fireEvent.change(name, { target: { value: "交互检查" } })
		fireEvent.click(within(dialog).getAllByRole("button", { name: "Save as new" }).at(-1)!)
		expect((await within(dialog).findByRole("alert")).textContent).toBe("Enter a configuration name that follows the rule above.")
		expect(within(dialog).getByText(rule)).toBeTruthy()
		expect(saved).not.toHaveBeenCalled()
	})

	it("keeps venue fields on unified public names and hides private parameters", async () => {
		const value = projection()
		value.parameter_definitions = [
			{ name: "initial_capital", path: "strategy.initial_capital", role: "public_runtime" },
			{ name: "stop_loss_pct", path: "strategy.stop_loss_pct", role: "strategy_private", description: "Percent stop from entry." },
		]
		value.strategy_parameters = { initial_capital: 50_000, stop_loss_pct: 8 }
		stubOperations({ "workspace.configuration.open": () => projected(value) })
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={sample} runs={[]} startBacktest={noop} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
		expect(await screen.findByLabelText("Backtest starting balance")).toBeTruthy()
		expect(screen.queryByLabelText("Strategy parameter: initial_capital")).toBeNull()
		expect(screen.queryByLabelText("Strategy parameter: stop_loss_pct")).toBeNull()
	})

	describe("exchange availability", () => {
		it("saves a backtest-only COINBASE configuration with fixed fees and keeps trading closed", async () => {
			const workspace = projection(1)
			addTarget(workspace, "COINBASE_INTL")
			const leg = workspace.active_configuration.targets[1].legs[0]
			leg.base_currency = "USDC"
			leg.account_type = "MARGIN"
			leg.defaults.maker_fee_bps = 1.5
			leg.defaults.taker_fee_bps = 3.5
			const noDemo = closed("known_gap", { venue: "COINBASE_INTL", mode: "demo", capability: "demo_environment", message: "COINBASE_INTL has no demo environment" })
			const unavailable = closed("known_gap", { venue: "COINBASE_INTL", capability: "coinbase_sdk_intel_mac" })
			const startBacktest = vi.fn(async () => true)
			const deploy = vi.fn(async () => true)
			const host = stubOperations({
				"workspace.configuration.open": () => projected(workspace),
				"strategy.venue.availability": () => availability([
					venueRow("BINANCE"), venueRow("COINBASE_INTL", { run_demo: noDemo, run_live: unavailable }),
				]),
				"workspace.configuration.save": (args) => {
					// Simulates the authoritative read-back after a save, to verify the backtest keeps the selected venue and the fixed fee rates.
					workspace.active_configuration.selected_target_id = String(args.target_id)
					workspace.active_configuration.settings = args.settings as WorkspaceProjection["active_configuration"]["settings"]
					workspace.active_configuration.revision = 2
					return projected(workspace)
				},
				"credentials.list": () => ({ credentials: [] }),
			})
			await initializeI18n("en")
			render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={installedSample} runs={[]} startBacktest={startBacktest} deploy={deploy} job={null} onBack={() => undefined} /></LocaleProvider>)
			await trigger("Exchange")
			const option = await screen.findByRole("menuitemradio", { name: /COINBASE/ })
			expect(option.getAttribute("aria-disabled")).toBeNull()
			expect(option.textContent).toBe("COINBASE")
			fireEvent.click(option)
			expect(screen.getByDisplayValue("1.5")).toBeTruthy()
			expect(screen.getByDisplayValue("3.5")).toBeTruthy()
			expect(screen.getByDisplayValue("MARGIN")).toBeTruthy()
			fireEvent.click(screen.getByRole("button", { name: "Save config" }))
			let dialog = await screen.findByRole("dialog")
			fireEvent.click(within(dialog).getAllByRole("button", { name: "Save current" }).at(-1)!)
			await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
			expect(host.calls.find((call) => call.operation === "workspace.configuration.save")?.args).toMatchObject({
				target_id: "COINBASE_INTL", settings: { maker_fee_bps: { COINBASE_INTL: 1.5 }, taker_fee_bps: { COINBASE_INTL: 3.5 } },
			})
			fireEvent.click(screen.getByRole("button", { name: "Run backtest" }))
			dialog = await screen.findByRole("dialog")
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalledWith(expect.objectContaining({ configuration_revision: 2 })))
			await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
			fireEvent.click(screen.getByRole("button", { name: "Deploy" }))
			dialog = await screen.findByRole("dialog")
			expect(within(dialog).getByRole("button", { name: "Start demo" }).hasAttribute("disabled")).toBe(true)
			fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
			expect(within(dialog).getByRole("button", { name: "Start live" }).hasAttribute("disabled")).toBe(true)
			expect(deploy).not.toHaveBeenCalled()
		})

		const rendered = async (handlers: Record<string, (args: Record<string, unknown>) => unknown>, startBacktest = vi.fn(async (_request: BacktestRequest) => true)) => {
			const workspace = projection(1)
			addTarget(workspace, "OKX")
			addTarget(workspace, "BYBIT")
			const host = stubOperations({ "workspace.configuration.open": () => projected(workspace), ...handlers })
			await initializeI18n("en")
			render(<LocaleProvider initialLocale="en"><StrategyWorkspaceV1 strategy={installedSample} runs={[]} startBacktest={startBacktest} deploy={noop} job={null} onBack={() => undefined} /></LocaleProvider>)
			return { host, startBacktest }
		}

		it("closes an exchange without backtest or trading support with the reason and does not ask before a selector opens", async () => {
			const { host } = await rendered({ "strategy.venue.availability": () => availability([
				venueRow("BINANCE"),
				venueRow("OKX"),
				venueRow("BYBIT", { backtest: closed("backtest_data_unverified"), run_demo: closed("instrument_not_listed", { mode: "demo", instrument_ids: ["BTC-USDT-SWAP.BYBIT"] }),
					run_live: closed("known_gap", { mode: "live", message: "BYBIT cannot do X" }) }),
			]) })
			await screen.findByRole("button", { name: "Run backtest" })
			expect(host.calls.some((call) => call.operation === "strategy.venue.availability")).toBe(false)
			await trigger("Exchange")
			const bybit = await screen.findByRole("menuitemradio", { name: /BYBIT/ })
			expect(bybit.getAttribute("aria-disabled")).toBe("true")
			expect(bybit.textContent).toContain("This exchange does not list BTC-USDT-SWAP.BYBIT (Demo).")
			expect(bybit.textContent).not.toContain("still available")
			expect(screen.getByRole("menuitemradio", { name: "OKX" }).getAttribute("aria-disabled")).toBeNull()
			expect(host.calls.find((call) => call.operation === "strategy.venue.availability")?.args).toEqual({
				strategy_slug: "sample", strategy_version: "1.0.0", preset: "default" })
		})

		it("keeps a one-mode closure selectable and says the other mode is still available", async () => {
			await rendered({ "strategy.venue.availability": () => availability([
				venueRow("BINANCE"),
				venueRow("OKX", {
					source: "declared",
					run_demo: { ok: null, reasons: [{ code: "instrument_not_listed", parameters: { mode: "demo", instrument_ids: ["HYPE-USDT-SWAP.OKX"] } }] },
				}),
				venueRow("BYBIT", {
					run_live: closed("instrument_not_listed", { mode: "live", instrument_ids: ["HYPE-USDT-SWAP.BYBIT"] }),
				}),
			]) })
			await trigger("Exchange")
			const okx = await screen.findByRole("menuitemradio", { name: /OKX/ })
			expect(okx.getAttribute("aria-disabled")).toBeNull()
			expect(okx.textContent).toContain("This exchange does not list HYPE-USDT-SWAP.OKX (Demo).")
			expect(okx.textContent).toContain("Live is still available.")
			const bybit = screen.getByRole("menuitemradio", { name: /BYBIT/ })
			expect(bybit.getAttribute("aria-disabled")).toBeNull()
			expect(bybit.textContent).toContain("This exchange does not list HYPE-USDT-SWAP.BYBIT (Live).")
			expect(bybit.textContent).toContain("Demo is still available.")
		})

		it("blocks only the closed deploy mode once availability is known, and not while it is still loading", async () => {
			let publish: (value: object) => void = () => undefined
			const pending = new Promise<object>((resolve) => { publish = resolve })
			await rendered({
				"credentials.list": () => ({ credentials: [{ venue: "BINANCE", modes: { demo: [], live: [] } }] }),
				"strategy.venue.availability": () => pending,
			})
			fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
			const dialog = await screen.findByRole("dialog")
			const startDemo = await within(dialog).findByRole("button", { name: "Start demo" })
			await waitFor(() => expect(startDemo.hasAttribute("disabled")).toBe(false))
			publish(availability([venueRow("BINANCE", {
				source: "declared",
				run_demo: { ok: null, reasons: [{ code: "instrument_not_listed", parameters: { mode: "demo", instrument_ids: ["HYPE-USDT-SWAP.OKX"] } }] },
			})]))
			await waitFor(() => expect(startDemo.hasAttribute("disabled")).toBe(true))
			expect(dialog.textContent).toContain("This exchange does not list HYPE-USDT-SWAP.OKX (Demo).")
			expect(dialog.textContent).toContain("Choose another exchange, or use Live.")
			fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
			fireEvent.click(await within(dialog).findByRole("button", { name: "Review live deployment" }))
			expect(within(dialog).getByRole("button", { name: "Start live" }).hasAttribute("disabled")).toBe(false)
		})

		it("offers every exchange that may backtest and sends the chosen one with the request", async () => {
			const { startBacktest } = await rendered({ "strategy.venue.availability": () => availability([
				venueRow("BINANCE"),
				venueRow("OKX"),
				venueRow("BYBIT", { backtest: closed("backtest_data_unverified") }),
			]) })
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			fireEvent.pointerDown(await within(dialog).findByRole("button", { name: "Backtest exchange" }), { button: 0, ctrlKey: false })
			const bybit = screen.getByRole("menuitemradio", { name: /BYBIT/ })
			expect(bybit.getAttribute("aria-disabled")).toBe("true")
			expect(bybit.textContent).toContain("Backtest data from this exchange has not been verified.")
			fireEvent.click(await screen.findByRole("menuitemradio", { name: "OKX" }))
			expect(within(dialog).getByDisplayValue("BTC-USDT-SWAP")).toBeTruthy()
			expect(within(dialog).getByText(/Fees use the selected exchange's defaults/)).toBeTruthy()
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalledWith(expect.objectContaining({ configuration: "default", venue: "OKX" })))
		})

		it("keeps unavailable Lighter visible with its reason and prevents selecting it for backtest", async () => {
			const workspace = projection(1)
			addTarget(workspace, "LIGHTER")
			const { startBacktest } = await rendered({
				"workspace.configuration.open": () => projected(workspace),
				"strategy.venue.availability": () => availability([
					venueRow("BINANCE"), venueRow("LIGHTER", { backtest: closed("backtest_data_unverified") }),
				]),
			})
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			const selector = await within(dialog).findByRole("button", { name: "Backtest exchange" })
			fireEvent.pointerDown(selector, { button: 0, ctrlKey: false })
			const lighter = await screen.findByRole("menuitemradio", { name: /LIGHTER/ })
			expect(lighter.getAttribute("aria-disabled")).toBe("true")
			expect(lighter.textContent).toContain("Backtest data from this exchange has not been verified.")
			// Showing a disabled option must not allow selecting it or trigger a backtest; the current effective venue stays unchanged.
			fireEvent.click(lighter)
			expect(selector.textContent).toContain("BINANCE")
			expect(startBacktest).not.toHaveBeenCalled()
		})

		it("lets backtest dialog notes grow when the exchange warning wraps", async () => {
			await rendered({ "strategy.venue.availability": () => availability([
				venueRow("BINANCE"),
				venueRow("BYBIT"),
			], [{ venue: "BYBIT", mode: "live", status: "failed", fetched_at: null, error_code: "region_restricted" }]) })
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			const grid = dialog.querySelector(".workspace-v1-dialog-grid")
			expect(grid).toBeTruthy()
			const style = document.createElement("style")
			style.textContent = workspaceStyles
			document.head.appendChild(style)
			try {
				const noteField = (text: string | RegExp) => {
					const note = within(dialog).getByText(text)
					expect(note.tagName).toBe("SMALL")
					expect(note.classList.contains("workspace-v1-dialog-note")).toBe(true)
					const field = note.parentElement
					expect(field?.parentElement).toBe(grid)
					return { note, field: field as HTMLElement }
				}
				const flexibleRows = (field: HTMLElement) => {
					const computed = getComputedStyle(field)
					expect(computed.display).toBe("grid")
					expect(computed.gridTemplateRows).toContain("minmax(14px, auto)")
					expect(computed.gridTemplateRows).not.toMatch(/(?:^|\s)14px(?:\s|$)/)
					expect(computed.gridAutoRows).toContain("minmax(14px, auto)")
				}
				const expectNoteBox = (note: Element) => {
					const computed = getComputedStyle(note)
					expect(computed.height).toBe("auto")
					expect(computed.maxHeight).toBe("none")
					expect(computed.overflow).toBe("visible")
					expect(computed.whiteSpace).toBe("normal")
					expect(computed.lineHeight).toBe("1.5")
				}
				const sameExchange = noteField(/Market data, fees and contract specifications/)
				flexibleRows(sameExchange.field)
				expectNoteBox(sameExchange.note)

				fireEvent.pointerDown(within(dialog).getByRole("button", { name: "Backtest exchange" }), { button: 0, ctrlKey: false })
				fireEvent.click(await screen.findByRole("menuitemradio", { name: "BYBIT" }))
				const differs = noteField(/Results are not directly comparable with BINANCE/)
				flexibleRows(differs.field)
				expectNoteBox(differs.note)
				const period = noteField("Applies to this run only.")
				flexibleRows(period.field)
				expectNoteBox(period.note)
				const balance = noteField("Set in Venue & account setup.")
				flexibleRows(balance.field)
				expectNoteBox(balance.note)
				const listing = within(dialog).getByRole("status")
				expect(listing.classList.contains("workspace-v1-dialog-note")).toBe(true)
				expect(listing.parentElement).toBe(differs.field)
				expect(listing.textContent).toContain("Could not read the market list of BYBIT.")
				expectNoteBox(listing)
			} finally {
				style.remove()
			}
		})

		it("keeps the saved exchange as the backtest exchange unless another is chosen", async () => {
			const { startBacktest } = await rendered({ "strategy.venue.availability": () => availability([venueRow("BINANCE"), venueRow("OKX")]) })
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			await within(dialog).findByRole("button", { name: "Backtest exchange" })
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalled())
			expect(startBacktest.mock.calls[0][0]).not.toHaveProperty("venue")
		})

		it("opens the backtest dialog on the period chosen last time", async () => {
			const first = await rendered({})
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			let dialog = await screen.findByRole("dialog")
			expect(within(dialog).getByRole("button", { name: "90D" }).className).toBe("active")
			fireEvent.click(within(dialog).getByRole("button", { name: "365D" }))
			cleanup()

			const { startBacktest } = await rendered({})
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			dialog = await screen.findByRole("dialog")
			expect(within(dialog).getByRole("button", { name: "365D" }).className).toBe("active")
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalledWith(expect.objectContaining({ period_days: 365 })))
			expect(first.startBacktest).not.toHaveBeenCalled()
		})

		it("uses 90 days when the remembered period is not offered", async () => {
			window.localStorage.setItem("algorover.backtest.period-days", "180")
			const { startBacktest } = await rendered({})
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalledWith(expect.objectContaining({ period_days: 90 })))
		})

		it("falls back to the exchanges the workspace already lists when the Host cannot answer", async () => {
			const { startBacktest } = await rendered({})
			await trigger("Exchange")
			expect(await screen.findByRole("menuitemradio", { name: "OKX" })).toBeTruthy()
			expect(screen.getByRole("menuitemradio", { name: "BYBIT" }).getAttribute("aria-disabled")).toBeNull()
			fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" })
			fireEvent.click(await screen.findByRole("button", { name: "Run backtest" }))
			const dialog = await screen.findByRole("dialog")
			expect(within(dialog).queryByRole("button", { name: "Backtest exchange" })).toBeNull()
			fireEvent.click(within(dialog).getByRole("button", { name: "Start backtest" }))
			await waitFor(() => expect(startBacktest).toHaveBeenCalled())
			expect(startBacktest.mock.calls[0][0]).not.toHaveProperty("venue")
		})

		it("shows a failed market list with a retry that asks the Host to fetch it again", async () => {
			const answers: object[] = [
				availability([venueRow("BINANCE"), venueRow("OKX")], [{ venue: "OKX", mode: "live", status: "failed", fetched_at: null, error_code: "region_restricted" }]),
				availability([venueRow("BINANCE"), venueRow("OKX")], [{ venue: "OKX", mode: "live", status: "fresh", fetched_at: "2026-10-24T12:00:00Z", error_code: null }]),
			]
			const { host } = await rendered({ "strategy.venue.availability": () => answers.shift() })
			await trigger("Exchange")
			await screen.findByRole("menuitemradio", { name: "OKX" })
			fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" })
			expect((await screen.findByRole("status")).textContent).toContain("Could not read the market list of OKX.")
			fireEvent.click(await screen.findByRole("button", { name: "Retry" }))
			await waitFor(() => expect(screen.queryByRole("button", { name: "Retry" })).toBeNull())
			const asks = host.calls.filter((call) => call.operation === "strategy.venue.availability").map((call) => call.args)
			expect(asks[1]).toMatchObject({ refresh: ["OKX"] })
		})
	})
})
