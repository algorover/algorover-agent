// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { stubOperations } from "../../test/operations"
import { OperationError } from "../../api/operations"
import { NetworkProxySetting, unreachableMessage, type NetworkProxyState } from "./NetworkProxySetting"

const OFF: NetworkProxyState = { enabled: false, allowed: true, active: false, proxy_host: "proxy.algorover.ai:443", exit_ips: [], checked_at: null }
const ON: NetworkProxyState = { ...OFF, enabled: true, active: true }

describe("NetworkProxySetting", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("is off by default and turns on through the Server-checked operation", async () => {
		const host = stubOperations({ "network.proxy.get": () => OFF, "network.proxy.set": () => ON })
		await initializeI18n("en")
		render(<NetworkProxySetting />)

		const toggle = await screen.findByRole("switch", { name: "Developer Mode" })
		expect(toggle.getAttribute("aria-checked")).toBe("false")
		fireEvent.click(toggle)

		await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("true"))
		const status = screen.getByText("On, connected through the test proxy")
		expect(status.getAttribute("title")).toBe("proxy.algorover.ai:443")
		expect(screen.getByText("If your API key has an IP whitelist, the proxy may stop working and the exchange may refuse the connection.")).toBeTruthy()
		expect(host.calls[1]).toEqual({ operation: "network.proxy.set", args: { enabled: true } })
	})

	it("is not offered to an account the Server withholds it from", async () => {
		stubOperations({ "network.proxy.get": () => ({ ...OFF, allowed: false }) })
		await initializeI18n("en")
		const { container } = render(<NetworkProxySetting />)

		await waitFor(() => expect(container.innerHTML).toBe(""))
		expect(screen.queryByRole("switch")).toBeNull()
	})

	it("explains a refusal and stays off", async () => {
		stubOperations({ "network.proxy.get": () => OFF, "network.proxy.set": () => { throw new Error("network_proxy_not_allowed") } })
		await initializeI18n("en")
		render(<NetworkProxySetting />)

		const toggle = await screen.findByRole("switch")
		fireEvent.click(toggle)

		expect((await screen.findByRole("alert")).textContent).toBe("Developer Mode is not available for this account.")
		expect(toggle.getAttribute("aria-checked")).toBe("false")
	})

	it("does not turn on a proxy that does not answer", async () => {
		stubOperations({ "network.proxy.get": () => OFF, "network.proxy.set": () => { throw new Error("network_proxy_unreachable") } })
		await initializeI18n("en")
		render(<NetworkProxySetting />)

		const toggle = await screen.findByRole("switch")
		fireEvent.click(toggle)

		expect((await screen.findByRole("alert")).textContent).toBe("Developer Mode could not be turned on because the test proxy is currently unreachable. Try again later.")
		expect(toggle.getAttribute("aria-checked")).toBe("false")
	})

	it("names the hop of the probe that failed", async () => {
		const failed = Object.assign(new Error("network_proxy_unreachable"),
			{ parameters: { stage: "tls_handshake", error: "SSLEOFError", attempts: 3, elapsed_ms: 2027 } })
		stubOperations({ "network.proxy.get": () => OFF, "network.proxy.set": () => { throw failed } })
		await initializeI18n("en")
		render(<NetworkProxySetting />)

		fireEvent.click(await screen.findByRole("switch"))
		expect((await screen.findByRole("alert")).textContent).toBe(
			"The test proxy closed the connection during the TLS handshake, so it was not turned on. Several attempts failed; try again later, and contact AlgoRover if it keeps happening.")

		const refused = Object.assign(new Error("network_proxy_unreachable"), { parameters: { stage: "connect_refused", status: 407, attempts: 3, elapsed_ms: 40 } })
		expect(unreachableMessage(new OperationError(refused.message, { code: refused.message, parameters: refused.parameters }))).toBe(
			"The test proxy refused the tunnel request (HTTP 407), so it was not turned on. Contact AlgoRover.")
		// A stage this page does not know falls back to the general text.
		expect(unreachableMessage(new OperationError("network_proxy_unreachable", { code: "network_proxy_unreachable", parameters: { stage: "dns" } }))).toBe(
			"Developer Mode could not be turned on because the test proxy is currently unreachable. Try again later.")
	})

	it("warns about an API key IP whitelist without showing the exit addresses", async () => {
		stubOperations({ "network.proxy.get": () => ({ ...ON, exit_ips: ["203.0.113.7", "203.0.113.8"] }) })
		await initializeI18n("en")
		const { container } = render(<NetworkProxySetting />)

		expect(await screen.findByText("If your API key has an IP whitelist, the proxy may stop working and the exchange may refuse the connection.")).toBeTruthy()
		expect(container.textContent).not.toContain("203.0.113")
	})

	it("keeps showing a switch the Server withdrew so it can be turned off", async () => {
		stubOperations({ "network.proxy.get": () => ({ ...ON, allowed: false, active: false }) })
		await initializeI18n("zh-CN")
		render(<NetworkProxySetting />)

		expect((await screen.findByRole("switch", { name: "开发模式" })).getAttribute("aria-checked")).toBe("true")
		expect(screen.getByText("该账户暂不可用开发模式，当前已改为直连。")).toBeTruthy()
	})
})
