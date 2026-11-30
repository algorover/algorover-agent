// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { ConfirmContext } from "../../components/confirm/useConfirm"
import type { CredentialCheck, CredentialField, CredentialVenue } from "../../model/types"
import { stubOperations } from "../../test/operations"
import { Credentials } from "./Credentials"

const field = (name: string, label: string, configured = false): CredentialField => ({
	field: name,
	label,
	environment_variable: name.toUpperCase(),
	required: true,
	configured,
})

const venues: CredentialVenue[] = [
	{
		venue: "TEST",
		modes: {
			demo: [field("api_key", "API key"), field("api_secret", "API secret"), field("private_key", "Private key")],
			live: [field("api_key", "API key")],
		},
	},
]

describe("Credentials", () => {
    it("shows Aster main account and Agent hints and keeps the Agent key masked", async () => {
        window.history.replaceState(null, "", "#/credentials/ASTER/live")
        stubOperations({ "credentials.list": () => ({ credentials: [{ venue: "ASTER", modes: {
            demo: [], live: [field("account_address", "main account address"), field("private_key", "private key")],
        } }] }) })
        await initializeI18n("zh-CN")
        try {
            render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
            expect(await screen.findByText("请填写持有资金的主账户地址，请勿填写 API 钱包地址。")).toBeTruthy()
            const hint = screen.getByText("请使用已授权的 API 钱包（Agent）私钥，请勿填写主钱包私钥。")
            expect(hint.closest("label")?.querySelector("input")?.type).toBe("password")
        } finally {
            window.history.replaceState(null, "", "/")
        }
    })
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("offers only exchange demo and live credentials and masks every secret field", async () => {
		stubOperations({ "credentials.list": () => ({ credentials: venues }) })
		await initializeI18n("en")

		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)

		expect((await screen.findByRole("tab", { name: "demo" })).getAttribute("aria-selected")).toBe("true")
		expect(screen.getByRole("tab", { name: "live" })).toBeTruthy()
		expect(screen.queryByRole("tab", { name: "paper" })).toBeNull()
		expect(screen.getByPlaceholderText("Enter API key").getAttribute("type")).toBe("password")
		const apiSecret = screen.getByPlaceholderText("Enter API secret")
		expect(apiSecret.tagName).toBe("TEXTAREA")
		expect(apiSecret.className).toContain("maskedSecret")
		expect(screen.getByPlaceholderText("Enter Private key").getAttribute("type")).toBe("password")
		expect(screen.getByText(/disable withdrawals for this API key/i)).toBeTruthy()
	})

	describe("opened from a link naming an exchange and mode", () => {
		const twoVenues: CredentialVenue[] = [
			{ venue: "ALPACA", modes: { demo: [field("alpaca_key", "Alpaca key")], live: [field("alpaca_key", "Alpaca key")] } },
			{ venue: "BITGET", modes: { demo: [field("bitget_demo_key", "Bitget demo key")], live: [field("bitget_live_key", "Bitget live key")] } },
		]
		const open = async (hash: string) => {
			window.history.replaceState(null, "", hash)
			stubOperations({ "credentials.list": () => ({ credentials: twoVenues }) })
			await initializeI18n("en")
			render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		}
		afterEach(() => window.history.replaceState(null, "", "/"))

		it("selects that exchange in demo", async () => {
			await open("#/credentials/BITGET/demo")
			expect(await screen.findByPlaceholderText("Enter Bitget demo key")).toBeTruthy()
			expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("BITGET")
			expect(screen.getByRole("tab", { name: "demo" }).getAttribute("aria-selected")).toBe("true")
		})

		it("opens where the user left it when no link names an exchange, and a link still wins", async () => {
			await open("#/credentials/BITGET/live")
			expect(await screen.findByPlaceholderText("Enter Bitget live key")).toBeTruthy()
			cleanup()
			await open("#/credentials")
			expect(await screen.findByPlaceholderText("Enter Bitget live key")).toBeTruthy()
			expect(screen.getByRole("tab", { name: "live" }).getAttribute("aria-selected")).toBe("true")
			cleanup()
			await open("#/credentials/ALPACA/demo")
			expect(await screen.findByPlaceholderText("Enter Alpaca key")).toBeTruthy()
			expect(screen.getByRole("tab", { name: "demo" }).getAttribute("aria-selected")).toBe("true")
		})

		it("selects that exchange in live", async () => {
			await open("#/credentials/BITGET/live")
			expect(await screen.findByPlaceholderText("Enter Bitget live key")).toBeTruthy()
			expect(screen.getByRole("tab", { name: "live" }).getAttribute("aria-selected")).toBe("true")
		})

		it("matches the exchange name regardless of case", async () => {
			await open("#/credentials/bitget/demo")
			expect(await screen.findByPlaceholderText("Enter Bitget demo key")).toBeTruthy()
			expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("BITGET")
		})

		it("falls back to the first exchange when the link names an unknown one", async () => {
			await open("#/credentials/NOPE/live")
			expect(await screen.findByPlaceholderText("Enter Alpaca key")).toBeTruthy()
			expect((screen.getByRole("combobox") as HTMLSelectElement).value).toBe("ALPACA")
		})
	})

	it("preserves multiline API-secret content and retranslates the saved notice after switching languages", async () => {
		let saved = false
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ ...venues[0],
				modes: { ...venues[0].modes, demo: [field("api_secret", "API secret", saved)] } }] }),
			"credentials.save": () => {
				saved = true
				return { venue: "TEST", mode: "demo", saved_fields: ["api_secret"] }
			},
			"credentials.test": () => ({ result: "ok", steps: [{ step: "fields", status: "passed" }], balances: [] }),
		})
		await initializeI18n("en")
		const view = render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		const apiSecret = await screen.findByPlaceholderText("Enter API secret")
		const value = "-----BEGIN PRIVATE KEY-----\nline-two\n-----END PRIVATE KEY-----"

		fireEvent.change(apiSecret, { target: { value } })
		fireEvent.click(screen.getByRole("button", { name: "Save and test" }))

		await waitFor(() => expect(host.operations()).toContain("credentials.save"))
		expect(host.calls.find((call) => call.operation === "credentials.save")?.args).toEqual({
			venue: "TEST",
			mode: "demo",
			values: { api_secret: value },
		})
		// Save and test: the saved values are checked right after saving.
		await waitFor(() => expect(host.calls.find((call) => call.operation === "credentials.test")?.args)
			.toEqual({ venue: "TEST", mode: "demo" }))
		const notice = (await screen.findAllByRole("alert")).find((item) => item.textContent?.includes("Credentials saved"))!
		expect(notice.textContent).toContain("Credentials saved")
		expect(notice.textContent).toContain("Saved 1 field(s) locally.")
		expect(notice.className).toContain("bg-[var(--brand-faint)]")
		expect(screen.getByRole("tab", { name: "Saved credentials (1)" }).getAttribute("aria-selected")).toBe("true")
		expect(screen.getByRole("heading", { name: "Saved credentials" })).toBeTruthy()
		expect(screen.getByText("Saved · value hidden")).toBeTruthy()
		fireEvent.mouseDown(screen.getByRole("tab", { name: "Add credentials" }), { button: 0, ctrlKey: false })
		expect(screen.getByPlaceholderText("Enter API secret")).toBeTruthy()
		expect(document.body.textContent).not.toContain("••••••••")

		const operationsBeforeSwitch = [...host.operations()]
		for (const [locale, title, description] of [
			["zh-CN", "凭证保存成功", "已在本地保存 1 个字段。"],
			["en", "Credentials saved", "Saved 1 field(s) locally."],
			["ko", "자격 증명 저장 완료", "로컬에 1개 필드를 저장했습니다."],
			["zh-TW", "憑證儲存成功", "已在本機儲存 1 個欄位。"],
		] as const) {
			await act(() => initializeI18n(locale))
			view.rerender(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
			expect(notice.textContent).toContain(title)
			expect(notice.textContent).toContain(description)
		}
		expect(host.operations()).toEqual(operationsBeforeSwitch)
	})

	it("shows the Hyperliquid main account address first and in clear, masks the private key, and keeps each value on its own field", async () => {
		const hyperliquid: CredentialVenue[] = [{
			venue: "HYPERLIQUID",
			modes: { demo: [field("account_address", "main account address"), field("private_key", "private key")], live: [] },
		}]
		const host = stubOperations({
			"credentials.list": () => ({ credentials: hyperliquid }),
			"credentials.test.unsaved": () => ({ result: "ok", balances: [], steps: [{ step: "fields", status: "passed" }] }),
			"credentials.save": () => ({ venue: "HYPERLIQUID", mode: "demo", saved_fields: ["account_address", "private_key"] }),
			"credentials.test": () => ({ result: "ok", balances: [], steps: [{ step: "fields", status: "passed" }] }),
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		const address = await screen.findByPlaceholderText("Enter Main account address")
		const privateKey = screen.getByPlaceholderText("Enter Private key")
		// The two need not be one wallet: the form says which address and which key it wants.
		expect(address.closest("label")?.textContent).toContain("not the agent wallet's address")
		expect(privateKey.closest("label")?.textContent).toContain("do not have to come from the same wallet")

		expect(address.compareDocumentPosition(privateKey) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
		expect(address.getAttribute("type")).toBe("text")
		expect(privateKey.tagName).toBe("INPUT")
		expect(privateKey.getAttribute("type")).toBe("password")

		const addressValue = "0x" + "a".repeat(40)
		const keyValue = "0x" + "1".repeat(64)
		fireEvent.change(address, { target: { value: addressValue } })
		fireEvent.paste(privateKey)
		fireEvent.change(privateKey, { target: { value: keyValue } })
		expect(privateKey.getAttribute("type")).toBe("password")

		const values = { account_address: addressValue, private_key: keyValue }
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))
		await waitFor(() => expect(host.calls.find((call) => call.operation === "credentials.test.unsaved")?.args)
			.toEqual({ venue: "HYPERLIQUID", mode: "demo", values }))
		fireEvent.click(screen.getByRole("button", { name: "Save and test" }))
		await waitFor(() => expect(host.calls.find((call) => call.operation === "credentials.save")?.args)
			.toEqual({ venue: "HYPERLIQUID", mode: "demo", values }))
	})

	it("names the dYdX fields in the current language, requires the main wallet address and warns off the API key wallet", async () => {
		const dydx: CredentialVenue[] = [{
			venue: "DYDX",
			modes: { demo: [field("private_key", "private key"), field("wallet_address", "wallet address"),
				{ ...field("subaccount", "subaccount"), required: false }], live: [] },
		}]
		stubOperations({ "credentials.list": () => ({ credentials: dydx }) })
		await initializeI18n("zh-CN")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		const wallet = await screen.findByPlaceholderText("请输入 主钱包地址")
		const subaccount = screen.getByPlaceholderText("请输入 子账户")
		const walletLabel = wallet.closest("label")?.textContent ?? ""
		expect(walletLabel).toContain("必填")
		expect(walletLabel).toContain("请填写主钱包地址，请勿填写 API Key 钱包地址。")
		expect(subaccount.closest("label")?.textContent).toContain("可选")
		expect(wallet.getAttribute("type")).toBe("text")
		expect(screen.queryByText(/wallet address|subaccount/)).toBeNull()
	})

	it("shows Lighter indices in clear, masks its private key, and preserves the selected environment", async () => {
		const fields = [field("private_key", "private key"), field("account_index", "account index"), field("api_key_index", "API key index")]
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ venue: "LIGHTER", modes: { demo: fields, live: fields } }] }),
			"credentials.test.unsaved": () => ({ result: "ok", steps: [{ step: "websocket", status: "passed" }], warnings: [{ code: "permissions_unverified" }] }),
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		const privateKey = await screen.findByPlaceholderText("Enter Private key")
		const accountIndex = screen.getByPlaceholderText("Enter Account index")
		const apiKeyIndex = screen.getByPlaceholderText("Enter API key index")
		expect(privateKey.getAttribute("type")).toBe("password")
		expect(accountIndex.getAttribute("type")).toBe("text")
		expect(apiKeyIndex.getAttribute("type")).toBe("text")
		expect(accountIndex.getAttribute("inputmode")).toBeNull()
		expect(apiKeyIndex.getAttribute("inputmode")).toBeNull()
		expect(document.getElementById(accountIndex.getAttribute("aria-describedby")!)?.textContent)
			.toBe("Supports decimal or 0x-prefixed hexadecimal. Paste the exchange account index directly.")
		expect(document.getElementById(apiKeyIndex.getAttribute("aria-describedby")!)?.textContent)
			.toBe("Supports decimal or 0x-prefixed hexadecimal. Paste the exchange API key index directly; its numeric value must be from 4 to 254.")

		const values = { private_key: "test-private-key", account_index: "0x2a", api_key_index: "0x04" }
		fireEvent.change(privateKey, { target: { value: values.private_key } })
		fireEvent.change(accountIndex, { target: { value: values.account_index } })
		fireEvent.change(apiKeyIndex, { target: { value: values.api_key_index } })
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))
		await waitFor(() => expect(host.calls.find((call) => call.operation === "credentials.test.unsaved")?.args)
			.toEqual({ venue: "LIGHTER", mode: "demo", values }))
		expect(await screen.findByText("Test passed")).toBeTruthy()
		expect(screen.getByTestId("credential-check-scope").textContent).toBe("This test does not verify actual order placement.")
	})

	it("lists configured credential metadata without exposing values in input placeholders", async () => {
		stubOperations({ "credentials.list": () => ({ credentials: [{
			...venues[0],
			modes: { ...venues[0].modes, demo: [field("api_key", "API key", true), field("api_secret", "API secret", true)] },
		}] }) })
		await initializeI18n("en")

		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)

		const savedTab = await screen.findByRole("tab", { name: "Saved credentials (1)" })
		fireEvent.mouseDown(savedTab, { button: 0, ctrlKey: false })
		expect(screen.getByRole("heading", { name: "Saved credentials" })).toBeTruthy()
		expect(screen.getByText("Saved · value hidden")).toBeTruthy()
		fireEvent.mouseDown(screen.getByRole("tab", { name: "Add credentials" }), { button: 0, ctrlKey: false })
		expect(screen.getByPlaceholderText("Enter API key")).toBeTruthy()
		expect(screen.getByPlaceholderText("Enter API secret")).toBeTruthy()
		expect(screen.queryByText("API_KEY")).toBeNull()
		expect(document.body.textContent).not.toContain("••••••••")
	})

	it("tests the form's unsaved values and explains what the exchange refused", async () => {
		const host = stubOperations({
			"credentials.list": () => ({ credentials: venues }),
			"credentials.test.unsaved": () => ({ result: "environment_mismatch", balances: [], via_proxy: false, via_company_proxy: false, steps: [
				{ step: "fields", status: "passed" },
				{ step: "rest", status: "failed", code: "environment_mismatch", venue_code: "50101",
					detail: "APIKey does not match current environment.", elapsed_ms: 240 },
			] }),
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.change(await screen.findByPlaceholderText("Enter API key"), { target: { value: "typed" } })
		fireEvent.change(screen.getByPlaceholderText("Enter API secret"), { target: { value: "typed-secret" } })
		fireEvent.change(screen.getByPlaceholderText("Enter Private key"), { target: { value: "typed-key" } })
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))

		const result = await screen.findByTestId("credential-check")
		expect(host.calls.find((call) => call.operation === "credentials.test.unsaved")?.args)
			.toEqual({ venue: "TEST", mode: "demo", values: { api_key: "typed", api_secret: "typed-secret", private_key: "typed-key" } })
		expect(host.operations()).not.toContain("credentials.save")
		expect(result.textContent).toContain("The key belongs to the other environment (TEST 50101)")
		expect(result.textContent).toContain("Demo trading needs a key created in the exchange's demo trading page")
		expect(result.textContent).toContain("Account read · failed · 240 ms")
		expect(result.textContent).toContain("Connected directly (no proxy).")
	})

	it("必填字段留空时不提交测试或保存，标出缺少的字段，填写后清除提示", async () => {
		const host = stubOperations({
			"credentials.list": () => ({ credentials: venues }),
			"credentials.test.unsaved": () => ({ result: "ok", balances: [], steps: [{ step: "fields", status: "passed" }] }),
		})
		await initializeI18n("zh-CN")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		const apiKey = await screen.findByPlaceholderText("请输入 API Key")
		fireEvent.click(screen.getByRole("button", { name: "测试连接" }))

		const errors = () => screen.queryAllByTestId("credential-field-error").map((item) => item.textContent)
		expect(errors()).toEqual(["请填写 API Key。", "请填写 密钥。", "请填写 私钥。"])
		expect(apiKey.getAttribute("aria-describedby")).toBe("credential-api_key-error")
		expect(apiKey.getAttribute("aria-invalid")).toBe("true")
		expect(document.activeElement).toBe(apiKey)
		expect(screen.queryByTestId("credential-check")).toBeNull()

		fireEvent.change(apiKey, { target: { value: "typed" } })
		expect(apiKey.getAttribute("aria-invalid")).toBe("false")
		expect(errors()).toHaveLength(2)
		fireEvent.click(screen.getByRole("button", { name: "保存并测试" }))
		expect(errors()).toEqual(["请填写 密钥。", "请填写 私钥。"])
		expect(host.operations()).toEqual(["credentials.list"])

		// Whitespace only also counts as empty.
		fireEvent.change(screen.getByPlaceholderText("请输入 密钥"), { target: { value: "   " } })
		fireEvent.change(screen.getByPlaceholderText("请输入 私钥"), { target: { value: "typed-key" } })
		fireEvent.click(screen.getByRole("button", { name: "测试连接" }))
		expect(errors()).toEqual(["请填写 密钥。"])
		expect(host.operations()).toEqual(["credentials.list"])
	})

	it("已保存的必填字段留空仍可测试，沿用已保存的值", async () => {
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ ...venues[0],
				modes: { ...venues[0].modes, demo: [field("api_key", "API key", true), field("api_secret", "API secret", true)] } }] }),
			"credentials.test.unsaved": () => ({ result: "ok", balances: [], steps: [{ step: "fields", status: "passed" }, { step: "rest", status: "passed" }] }),
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Add credentials" }), { button: 0, ctrlKey: false })
		fireEvent.change(await screen.findByPlaceholderText("Enter API key"), { target: { value: "rotated" } })
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))

		expect((await screen.findByTestId("credential-check")).textContent).toContain("Test passed")
		expect(screen.queryByTestId("credential-field-error")).toBeNull()
		expect(host.calls.find((call) => call.operation === "credentials.test.unsaved")?.args)
			.toEqual({ venue: "TEST", mode: "demo", values: { api_key: "rotated" } })
	})

	it.each(["LIGHTER", "KALSHI"].flatMap((venue) => ["demo", "live"].map((mode) => [venue, mode])))
	("%s %s 保存前后和已保存行沿用相同的成功样式", async (venue, mode) => {
		let saved = false
		const names = venue === "LIGHTER" ? ["private_key", "account_index", "api_key_index"] : ["api_key", "api_secret"]
		const fields = () => names.map((name) => field(name, name, saved))
		const check: CredentialCheck = { result: "ok", warnings: [{ code: "permissions_unverified" }], steps: [
			{ step: "fields", status: "passed" }, { step: "rest", status: "passed" },
			{ step: "permissions", status: "skipped", code: venue === "LIGHTER" ? "check_not_implemented" : "permission_info_unavailable" },
			{ step: "websocket", status: "passed" }] }
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ venue, modes: { demo: mode === "demo" ? fields() : [], live: mode === "live" ? fields() : [] } }] }),
			"credentials.test.unsaved": () => check,
			"credentials.save": () => { saved = true; return { venue, mode, saved_fields: names } },
			"credentials.test": () => check,
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		await screen.findByRole("combobox")
		fireEvent.mouseDown(screen.getByRole("tab", { name: mode }), { button: 0, ctrlKey: false })
		const values: Record<string, string> = venue === "LIGHTER"
			? { private_key: "offline-test-key", account_index: "281", api_key_index: "4" }
			: { api_key: "offline-test-key", api_secret: "offline-test-secret" }
		const labels: Record<string, string> = { private_key: "Private key", account_index: "Account index", api_key_index: "API key index", api_key: "API key", api_secret: "API secret" }
		for (const name of names) {
			fireEvent.change(await screen.findByPlaceholderText(`Enter ${labels[name]}`), { target: { value: values[name] } })
		}
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))
		const formResult = await screen.findByTestId("credential-check")
		expect(formResult.textContent).toContain("Test passed")
		expect(formResult.className).toContain("--brand-faint")
		expect(host.calls.find((call) => call.operation === "credentials.test.unsaved")?.args).toEqual({ venue, mode, values })
		fireEvent.click(screen.getByRole("button", { name: "Save and test" }))
		await screen.findByRole("button", { name: `Test ${venue} ${mode} credentials` })
		await waitFor(() => expect(screen.getByTestId("credential-check").className).toContain("--brand-faint"))
		expect(screen.getByTestId("credential-check").textContent).toContain("Test passed")
		expect(screen.queryByTestId("credential-check-warning")).toBeNull()
		expect(screen.getAllByTestId("credential-check-scope")).toHaveLength(1)
		fireEvent.click(screen.getByRole("button", { name: `Test ${venue} ${mode} credentials` }))
		await waitFor(() => expect(host.operations().filter((operation) => operation === "credentials.test")).toHaveLength(2))
		expect(screen.getByTestId("credential-check").className).toContain("--brand-faint")
	})

	it("only shows tests run during this visit and hides results when returning", async () => {
		const configured = { ...venues[0], modes: { ...venues[0].modes, demo: [field("api_key", "API key", true)] } }
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ ...configured, checks: { demo: { result: "ok", checked_at: "2026-09-30T08:00:00Z",
				steps: [{ step: "fields", status: "passed" }, { step: "rest", status: "passed" }, { step: "websocket", status: "passed" }] } } }] }),
			"credentials.test": () => ({ result: "ok", balances: [{ currency: "USDT", total: "1000" }],
				steps: [{ step: "fields", status: "passed" }, { step: "rest", status: "passed" }, { step: "websocket", status: "skipped" }] }),
		})
		await initializeI18n("en")
		const view = render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Saved credentials (1)" }), { button: 0, ctrlKey: false })
		expect(screen.queryByTestId("credential-check")).toBeNull()
		expect(host.operations()).not.toContain("credentials.test")

		fireEvent.click(screen.getByRole("button", { name: "Test TEST demo credentials" }))
		await waitFor(() => expect(screen.getByTestId("credential-check").textContent).toContain("Balances: USDT 1000"))
		expect(host.calls.find((call) => call.operation === "credentials.test")?.args).toEqual({ venue: "TEST", mode: "demo" })
		expect(screen.getByTestId("credential-check").textContent).toContain("Private stream login · not verified in this test")
		expect(screen.getByTestId("credential-check").textContent).toContain("Test passed")

		view.unmount()
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Saved credentials (1)" }), { button: 0, ctrlKey: false })
		expect(screen.queryByTestId("credential-check")).toBeNull()
		expect(host.operations().filter((operation) => operation === "credentials.test")).toHaveLength(1)
	})

	it("tells a test asked too soon apart from a failed one", async () => {
		const host = stubOperations({
			"credentials.list": () => ({ credentials: venues }),
			"credentials.test.unsaved": () => { throw new Error("rate_limited") },
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.change(await screen.findByPlaceholderText("Enter API key"), { target: { value: "typed" } })
		fireEvent.change(screen.getByPlaceholderText("Enter API secret"), { target: { value: "typed-secret" } })
		fireEvent.change(screen.getByPlaceholderText("Enter Private key"), { target: { value: "typed-key" } })
		fireEvent.click(screen.getByRole("button", { name: "Test connection" }))
		const notice = await screen.findByRole("status")
		expect(notice.textContent).toBe("Tests run at most once every 5 seconds. Wait a moment and test again.")
		expect(screen.queryByText("Could not run the connection test.")).toBeNull()
		expect(screen.queryByTestId("credential-check")).toBeNull()
		expect(host.operations()).toContain("credentials.test.unsaved")
	})

	it("offers to re-enter the credentials of a saved exchange whose test failed, at that exchange and mode", async () => {
		const configured = { ...venues[0], modes: { ...venues[0].modes, live: [field("api_key", "API key", true)] } }
		stubOperations({
			"credentials.list": () => ({ credentials: [configured] }),
			"credentials.test": () => ({ result: "permission_missing", balances: [], steps: [
				{ step: "rest", status: "failed", code: "permission_missing", venue_code: "FORBIDDEN", missing: ["futures"] }] }),
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={async () => true}><Credentials /></ConfirmContext.Provider>)
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Saved credentials (1)" }), { button: 0, ctrlKey: false })
		expect(screen.queryByRole("button", { name: "Edit TEST live credentials" })).toBeNull()
		fireEvent.click(screen.getByRole("button", { name: "Test TEST live credentials" }))
		await screen.findByTestId("credential-check")
		fireEvent.click(screen.getByRole("button", { name: "Edit TEST live credentials" }))
		// The form, at that exchange and mode, with the saved field marked as such.
		expect((await screen.findByRole("tab", { name: "Add credentials" })).getAttribute("aria-selected")).toBe("true")
		expect(screen.getByRole("tab", { name: "live" }).getAttribute("aria-selected")).toBe("true")
		expect(screen.getByPlaceholderText("Enter API key")).toBeTruthy()
		expect(screen.getByText("Saved locally")).toBeTruthy()
	})

	it("deletes one exchange environment after confirmation and refreshes the list", async () => {
		let deleted = false
		const confirm = vi.fn(async () => true)
		const host = stubOperations({
			"credentials.list": () => ({ credentials: [{ ...venues[0], modes: {
				...venues[0].modes,
				demo: [field("api_key", "API key", !deleted)],
				live: [field("api_key", "API key", true)],
			} }] }),
			"credentials.delete": () => {
				deleted = true
				return { venue: "TEST", mode: "demo", deleted_fields: ["API_KEY"] }
			},
		})
		await initializeI18n("en")
		render(<ConfirmContext.Provider value={confirm}><Credentials /></ConfirmContext.Provider>)
		fireEvent.mouseDown(await screen.findByRole("tab", { name: "Saved credentials (2)" }), { button: 0, ctrlKey: false })
		fireEvent.click(screen.getByRole("button", { name: "Delete TEST demo credentials" }))
		await waitFor(() => expect(host.operations()).toContain("credentials.delete"))
		expect(confirm).toHaveBeenCalledWith(expect.objectContaining({ destructive: true }))
		expect(host.calls.find((call) => call.operation === "credentials.delete")?.args).toEqual({ venue: "TEST", mode: "demo" })
		await screen.findByRole("tab", { name: "Saved credentials (1)" })
		expect(screen.getByRole("button", { name: "Delete TEST live credentials" })).toBeTruthy()
	})
})
