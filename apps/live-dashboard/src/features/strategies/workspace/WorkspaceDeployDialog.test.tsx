// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../../i18n"
import { LocaleProvider } from "../../../i18n/LocaleProvider"
import type { VenuePurpose } from "../../../model/types"
import { stubOperations } from "../../../test/operations"
import { WorkspaceDeployDialog } from "./WorkspaceDeployDialog"

const field = (name: string, configured: boolean) =>
	({ field: name, label: name.toUpperCase(), environment_variable: `BINANCE_${name.toUpperCase()}`, required: true, configured })

const credentials = (liveConfigured: boolean) => ({
	credentials: [{
		venue: "BINANCE",
		modes: { demo: [field("api_key", true), field("api_secret", true)], live: [field("api_key", liveConfigured), field("api_secret", true)] },
	}],
})

describe("WorkspaceDeployDialog", () => {
	const props = {
		strategyDisplayName: "Sample strategy",
		configuration: "default",
		venue: "BINANCE",
		tradingPair: "BTCUSDT-PERP",
	}

	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
		window.history.replaceState({}, "", "/")
	})

	const renderDialog = async (
		onDeploy = vi.fn(async () => undefined),
		venue = "BINANCE",
		onClose = () => undefined,
		runAvailability?: { run_demo: VenuePurpose; run_live: VenuePurpose },
	) => {
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en">
			<WorkspaceDeployDialog {...props} venue={venue} onClose={onClose} onDeploy={onDeploy} runAvailability={runAvailability} />
		</LocaleProvider>)
		return screen.findByRole("dialog")
	}

	const openPurpose: VenuePurpose = { ok: true, reasons: [] }
	const missing = (mode: "demo" | "live", instrumentId: string, ok: boolean | null = null): VenuePurpose => ({
		ok,
		reasons: [{ code: "instrument_not_listed", parameters: { mode, instrument_ids: [instrumentId] } }],
	})

	it("says when this computer is low on memory and still lets the deployment start", async () => {
		const ready = { state: "ready", reason: null, since: "", actions: [] }
		stubOperations({ "credentials.list": () => credentials(true), "trading.service.status": () => ({ state: "running",
			memory: { available_bytes: 0.9 * 1024 ** 3, low: true },
			engines: [{ trading_account_key: "tak_1", account_ref: "a", venue: "OKX", mode: "demo", process: "running", engine: ready, actions: [] },
				{ trading_account_key: "tak_2", account_ref: "a", venue: "BYBIT", mode: "demo", process: "running", engine: { ...ready, state: "standby" }, actions: [] }] }) })
		const onDeploy = vi.fn(async () => undefined)
		const dialog = await renderDialog(onDeploy)
		await waitFor(() => expect(dialog.textContent).toContain("Only 0.9 GB of memory is free on this computer and 1 trading accounts are already running."))
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: "Start demo" }))
		expect(onDeploy).toHaveBeenCalledWith("demo")
	})

	it("says nothing about memory while it is fine or the trading service cannot be asked", async () => {
		stubOperations({ "credentials.list": () => credentials(true),
			"trading.service.status": () => ({ state: "running", memory: { available_bytes: 8 * 1024 ** 3, low: false }, engines: [] }) })
		const dialog = await renderDialog()
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		expect(dialog.textContent).not.toContain("memory")
	})

	it("keeps the saved target locked while mode and live acknowledgement remain interactive", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const onDeploy = vi.fn(async () => undefined)
		const dialog = await renderDialog(onDeploy)
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		expect(within(dialog).queryByRole("radio")).toBeNull()
		expect(within(dialog).getByText("Sample strategy")).toBeTruthy()
		expect(within(dialog).getByDisplayValue("BTCUSDT-PERP")).toBeTruthy()

		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		const review = await within(dialog).findByRole("button", { name: "Review live deployment" })
		fireEvent.click(review)
		expect((await within(dialog).findByRole("checkbox") as HTMLInputElement).checked).toBe(true)
		expect(within(dialog).getByRole("button", { name: "Start live" }).hasAttribute("disabled")).toBe(false)
		fireEvent.click(within(dialog).getByLabelText("I understand this will submit real orders."))
		await waitFor(() => expect(within(dialog).getByRole("button", { name: "Start live" }).hasAttribute("disabled")).toBe(true))
		fireEvent.click(within(dialog).getByLabelText("I understand this will submit real orders."))
		fireEvent.click(within(dialog).getByRole("button", { name: "Start live" }))
		expect(onDeploy).toHaveBeenCalledWith("live")
		fireEvent.click(within(dialog).getByRole("checkbox"))
		fireEvent.click(within(dialog).getByRole("button", { name: /^Demo/ }))
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: "Review live deployment" }))
		expect((within(dialog).getByRole("checkbox") as HTMLInputElement).checked).toBe(true)
	})

	it("names the missing credentials of the selected mode and blocks the deployment", async () => {
		stubOperations({ "credentials.list": () => credentials(false) })
		let closed = false
		const dialog = await renderDialog(undefined, "BINANCE", () => { closed = true })
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		expect(within(dialog).queryByRole("link", { name: "Configure credentials" })).toBeNull()
		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		await waitFor(() => expect(dialog.textContent).toContain("API_KEY"))
		expect(within(dialog).getByRole("link", { name: "Configure credentials" }).getAttribute("href")).toBe("#/credentials/BINANCE/live")
		expect(within(dialog).getByRole("button", { name: "Review live deployment" }).hasAttribute("disabled")).toBe(true)
		fireEvent.click(within(dialog).getByRole("link", { name: "Configure credentials" }))
		expect(closed).toBe(true)
		await waitFor(() => expect(window.location.hash).toBe("#/credentials/BINANCE/live"))
	})

	it("disables Start demo when that mode is missing the instrument and leaves Start live usable", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const onDeploy = vi.fn(async () => undefined)
		const dialog = await renderDialog(onDeploy, "BINANCE", undefined, {
			run_demo: missing("demo", "HYPE-USDT-SWAP.OKX"),
			run_live: openPurpose,
		})
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		const startDemo = within(dialog).getByRole("button", { name: "Start demo" })
		expect(startDemo.hasAttribute("disabled")).toBe(true)
		expect(dialog.textContent).toContain("This exchange does not list HYPE-USDT-SWAP.OKX (Demo).")
		expect(dialog.textContent).toContain("Choose another exchange, or use Live.")

		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		fireEvent.click(await within(dialog).findByRole("button", { name: "Review live deployment" }))
		const startLive = within(dialog).getByRole("button", { name: "Start live" })
		expect(startLive.hasAttribute("disabled")).toBe(false)
		expect(dialog.textContent).not.toContain("HYPE-USDT-SWAP.OKX")
		fireEvent.click(startLive)
		expect(onDeploy).toHaveBeenCalledWith("live")
	})

	it("disables Start live when that mode is missing the instrument and leaves Start demo usable", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const onDeploy = vi.fn(async () => undefined)
		const dialog = await renderDialog(onDeploy, "BINANCE", undefined, {
			run_demo: openPurpose,
			run_live: missing("live", "HYPE-USDT-SWAP.OKX", false),
		})
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		const startDemo = within(dialog).getByRole("button", { name: "Start demo" })
		expect(startDemo.hasAttribute("disabled")).toBe(false)
		fireEvent.click(startDemo)
		expect(onDeploy).toHaveBeenCalledWith("demo")

		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		const startLive = within(dialog).getByRole("button", { name: "Start live" })
		expect(startLive.hasAttribute("disabled")).toBe(true)
		expect(dialog.textContent).toContain("This exchange does not list HYPE-USDT-SWAP.OKX (Live).")
		expect(dialog.textContent).toContain("Choose another exchange, or use Demo.")
		expect(onDeploy).toHaveBeenCalledTimes(1)
	})

	it("does not block either mode when availability is absent or only advisory", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const unloaded = await renderDialog()
		await waitFor(() => expect(within(unloaded).getByRole("button", { name: "Start demo" }).hasAttribute("disabled")).toBe(false))
		expect(unloaded.textContent).not.toContain("does not list")
		cleanup()

		stubOperations({ "credentials.list": () => credentials(true) })
		const pending: VenuePurpose = { ok: null, reasons: [{ code: "listing_pending", parameters: { mode: "demo" } }, { code: "order_lookup_unverified", parameters: {} }] }
		const dialog = await renderDialog(vi.fn(async () => undefined), "BINANCE", undefined, { run_demo: pending, run_live: openPurpose })
		await waitFor(() => expect(within(dialog).getByRole("button", { name: "Start demo" }).hasAttribute("disabled")).toBe(false))
		expect(dialog.textContent).not.toContain("Choose another exchange")
	})

	it("shows the Intel Mac dependency and the separate Coinbase demo limitation", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const onDeploy = vi.fn(async () => undefined)
		const demo: VenuePurpose = { ok: false, reasons: [{ code: "known_gap", parameters: { venue: "COINBASE_INTL", mode: "demo", capability: "demo_environment", message: "COINBASE_INTL has no demo environment" } }] }
		const live: VenuePurpose = { ok: false, reasons: [{ code: "known_gap", parameters: { venue: "COINBASE_INTL", capability: "coinbase_sdk_intel_mac" } }] }
		const dialog = await renderDialog(onDeploy, "COINBASE_INTL", undefined, { run_demo: demo, run_live: live })
		await waitFor(() => expect(dialog.textContent).toContain("COINBASE"))
		expect(dialog.textContent).toContain("COINBASE_INTL has no demo environment (Demo)")
		expect(dialog.textContent).not.toContain("or use Live")
		expect(within(dialog).getByRole("button", { name: "Start demo" }).hasAttribute("disabled")).toBe(true)
		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		expect(dialog.textContent).toContain("Intel Mac")
		expect(dialog.textContent).not.toContain("or use Demo")
		expect(within(dialog).getByRole("button", { name: "Start live" }).hasAttribute("disabled")).toBe(true)
		expect(onDeploy).not.toHaveBeenCalled()
	})

	it("blocks exchanges this installation cannot trade", async () => {
		stubOperations({ "credentials.list": () => credentials(true) })
		const dialog = await renderDialog(undefined, "KRAKEN")
		await waitFor(() => expect(dialog.textContent).toContain("AlgoRover cannot trade on KRAKEN yet."))
		expect(within(dialog).queryByRole("link", { name: "Configure credentials" })).toBeNull()
		expect(within(dialog).getByRole("button", { name: "Start demo" }).hasAttribute("disabled")).toBe(true)
	})
})
