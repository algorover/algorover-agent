// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it } from "vitest"
import { initializeI18n } from "../../i18n"
import type { CredentialCheck } from "../../model/types"
import { CredentialCheckResult } from "./CredentialCheckResult"

describe("credential check result", () => {
	beforeEach(async () => { await initializeI18n("zh-CN") })
	afterEach(cleanup)

	it("shows a Coinbase gateway login refusal independently of trading permissions", () => {
		// These two rows are redacted responses from one check of saved credentials.
		render(<CredentialCheckResult venue="COINBASE_INTL" check={{ result: "authentication_failed", steps: [
			{ step: "rest", status: "failed", code: "authentication_failed", venue_code: "13004", detail: "DeribitAuthError: public/auth rejected (HTTP 401): [13004] invalid_credentials" },
			{ step: "websocket", status: "failed", code: "authentication_failed", venue_code: "13004", detail: "DeribitAuthError: public/auth rejected: [13004] invalid_credentials" },
			{ step: "permissions", status: "skipped", code: "authentication_required" },
		] }} />)
		const text = screen.getByTestId("credential-check").textContent
		expect(text).toContain("国际衍生品登录")
		expect(text).toContain("主要")
		expect(text).toContain("全球衍生品组合")
		expect(text).toContain("私有推送登录")
		expect(text).not.toContain("API Key 权限 · 失败")
		expect(text).not.toContain("Passphrase")
		expect(text).not.toContain("币安")
	})

	it("shows where to transfer USDC after a successful Coinbase login", () => {
		render(<CredentialCheckResult venue="COINBASE_INTL" check={{ result: "ok", warnings: [
			{ code: "balance_empty", currency: "USDC" }, { code: "permissions_unverified" },
		], steps: [
			{ step: "rest", status: "passed" },
			{ step: "permissions", status: "skipped", code: "permission_info_unavailable" },
			{ step: "private_subscription", status: "passed" },
		] }} />)
		const warning = screen.getByTestId("credential-check-warning").textContent
		expect(warning).toContain("USDC 从「主要」转入「全球衍生品」")
		expect(warning).toContain("到账后重新测试连接")
		expect(screen.getByTestId("credential-check").textContent).toContain("私有推送订阅 · 通过")
	})

	it("names the test proxy when it carried a check that could not connect", () => {
		const steps: CredentialCheck["steps"] = [{ step: "rest", status: "failed", code: "network_unreachable" }]
		render(<CredentialCheckResult check={{ result: "network_unreachable", via_proxy: true, via_company_proxy: true, steps }} venue="BINANCE" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("测试代理无法连接交易所。可以在个人中心关闭开发模式后重试。")
		expect(screen.getByTestId("credential-check").textContent).toContain("经测试代理连接。")
		cleanup()
		render(<CredentialCheckResult check={{ result: "network_unreachable", via_proxy: true, via_company_proxy: false, steps }} venue="BINANCE" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("检查你的网络、VPN 或系统代理。")
		expect(screen.getByTestId("credential-check").textContent).toContain("经系统代理连接。")
	})

	it("本地必填校验失败的结果不带连接路径，不显示经代理或直连", () => {
		render(<CredentialCheckResult venue="ALPACA" check={{ result: "credentials_missing", checked_at: "2026-11-16T02:00:00Z", balances: [], steps: [
			{ step: "fields", status: "failed", code: "credentials_missing", detail: "api_key, api_secret" }] }} />)
		const text = screen.getByTestId("credential-check").textContent ?? ""
		expect(text).toContain("缺少必填字段")
		expect(text).toContain("本机凭证检查结果")
		expect(text).not.toContain("连接。")
		expect(text).not.toContain("直连")
	})

	it("names the missing futures permission instead of a refused key, and links the key page", () => {
		const check: CredentialCheck = { result: "permission_missing", key_page: "https://www.binance.com/en/my/settings/api-management", balances: [], steps: [
			{ step: "fields", status: "passed" },
			{ step: "rest", status: "failed", code: "authentication_failed", venue_code: "-2015" },
			{ step: "permissions", status: "failed", code: "permission_missing", venue_code: "apiRestrictions", missing: ["futures"] },
		] }
		render(<CredentialCheckResult check={check} venue="BINANCE" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("API Key 缺少所需权限")
		expect(result.textContent).toContain("勾选“允许合约”")
		expect(result.textContent).toContain("需要新建一个 Key")
		expect(result.textContent).toContain("API Key 权限 · 失败")
		const link = screen.getByRole("link", { name: /打开 BINANCE API 管理/ })
		expect(link.getAttribute("href")).toBe("https://www.binance.com/en/my/settings/api-management")
	})

	it("passes but warns when the futures account holds no settlement currency", () => {
		const check: CredentialCheck = { result: "ok", balances: [{ currency: "BTC", total: "0.1" }],
			warnings: [{ code: "balance_empty", currency: "USDT" }],
			steps: [{ step: "fields", status: "passed" }, { step: "rest", status: "passed" }, { step: "permissions", status: "passed" }] }
		render(<CredentialCheckResult check={check} venue="OKX" />)
		expect(screen.getByTestId("credential-check-warning").textContent).toContain("合约账户里没有 USDT")
		expect(screen.queryByRole("link")).toBeNull()
	})

	it("does not read as all clear when the account cannot start a strategy", () => {
		const check: CredentialCheck = { result: "ok", balances: [], warnings: [{ code: "hyperliquid_account_empty", currency: "USDC" }],
			steps: [{ step: "fields", status: "passed" }, { step: "rest", status: "passed" }, { step: "account_ownership", status: "passed" }] }
		render(<CredentialCheckResult check={check} venue="HYPERLIQUID" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("连接正常，但账户还不能启动策略")
		expect(result.textContent).not.toContain("本次测试通过")
		expect(result.className).toContain("--warning")
		expect(screen.getByTestId("credential-check-warning").textContent).toContain("没有 USDC")
		expect(result.textContent).toContain("不是 API 代理钱包地址")
		expect(result.textContent).toContain("私钥与账户匹配 · 通过")
		expect(result.textContent).not.toContain("签名")
	})

	it("stays green without warnings", () => {
		const check: CredentialCheck = { result: "ok", balances: [{ currency: "USDC", total: "999" }], steps: [{ step: "rest", status: "passed" }] }
		render(<CredentialCheckResult check={check} venue="HYPERLIQUID" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("本次测试通过")
		expect(screen.getByTestId("credential-check").className).not.toContain("--warning")
		expect(screen.queryByTestId("credential-check-account-mode")).toBeNull()
	})

	it("names a unified account in the exchange's terms and stays green with its shared USDC", () => {
		const check: CredentialCheck = { result: "ok", balances: [{ currency: "USDC", total: "999" }], account_mode: "unifiedAccount",
			steps: [{ step: "rest", status: "passed" }, { step: "account_ownership", status: "passed" }] }
		render(<CredentialCheckResult check={check} venue="HYPERLIQUID" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("本次测试通过")
		expect(screen.getByTestId("credential-check-account-mode").textContent).toBe("账户模式：统一账户（现货与合约共用余额）")
		expect(screen.getByTestId("credential-check").textContent).not.toContain("划转")
	})

	it("tells a standard account to transfer, and a unified account that its funds are on hold", () => {
		const steps: CredentialCheck["steps"] = [{ step: "rest", status: "passed" }]
		render(<CredentialCheckResult check={{ result: "ok", balances: [{ currency: "USDC", total: "50" }], account_mode: "disabled", steps,
			warnings: [{ code: "hyperliquid_funds_in_spot", currency: "USDC" }] }} venue="HYPERLIQUID" />)
		expect(screen.getByTestId("credential-check-warning").textContent).toContain("这是标准账户，启动策略前请先划转到合约账户")
		expect(screen.getByTestId("credential-check-account-mode").textContent).toContain("标准账户")
		cleanup()
		render(<CredentialCheckResult check={{ result: "ok", balances: [{ currency: "USDC", total: "50" }], account_mode: "portfolioMargin", steps,
			warnings: [{ code: "hyperliquid_funds_on_hold", currency: "USDC" }] }} venue="HYPERLIQUID" />)
		expect(screen.getByTestId("credential-check-warning").textContent).toContain("USDC 已全部被未成交订单或持仓占用")
		expect(screen.getByTestId("credential-check-account-mode").textContent).toContain("组合保证金")
		cleanup()
		// A mode this build does not know is still shown in the exchange's word.
		render(<CredentialCheckResult check={{ result: "ok", balances: [{ currency: "USDC", total: "50" }], account_mode: "futureMode", steps }} venue="HYPERLIQUID" />)
		expect(screen.getByTestId("credential-check-account-mode").textContent).toBe("账户模式：futureMode")
	})

	it("names the main account when an agent wallet address was entered", () => {
		const check: CredentialCheck = { result: "account_address_is_agent", balances: [], steps: [
			{ step: "rest", status: "passed" },
			{ step: "account_ownership", status: "failed", code: "account_address_is_agent", account: "0xAAAA…aaaa", detail: "role=agent" }] }
		render(<CredentialCheckResult check={check} venue="HYPERLIQUID" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("填写的是 API 代理钱包地址")
		expect(result.textContent).toContain("0xAAAA…aaaa，私钥不用改")
	})

	it("names the missing Gate futures permission from the account read's label, and links the key page", () => {
		const check: CredentialCheck = { result: "permission_missing", key_page: "https://www.gate.com/myaccount/api_key_manage", balances: [], steps: [
			{ step: "fields", status: "passed" },
			{ step: "rest", status: "failed", code: "permission_missing", venue_code: "FORBIDDEN", missing: ["futures"] }] }
		render(<CredentialCheckResult check={check} venue="GATEIO" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("API Key 缺少所需权限 (GATEIO FORBIDDEN)")
		expect(result.textContent).toContain("Gate：这个 Key 没有合约权限")
		expect(result.textContent).not.toContain("币安")
		expect(screen.getByRole("link", { name: /打开 GATEIO API 管理/ }).getAttribute("href")).toBe("https://www.gate.com/myaccount/api_key_manage")
		expect(result.textContent).toContain("刚在交易所改过的权限可能需要几分钟生效")
	})

	it("tells a Kalshi account without perpetuals apart from a key without the write scope", () => {
		const notEnabled: CredentialCheck = { result: "account_mode_unsupported", balances: [], steps: [
			{ step: "fields", status: "passed" },
			{ step: "rest", status: "failed", code: "permission_missing", venue_code: "HTTP 403", venue_message: "forbidden" },
			{ step: "permissions", status: "failed", code: "account_mode_unsupported", venue_code: "margin_enabled=false" }] }
		render(<CredentialCheckResult check={notEnabled} venue="KALSHI" />)
		let result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("这个 Kalshi 账户还没有开通永续合约")
		expect(result.textContent).toContain("forbidden")
		cleanup()
		const readOnly: CredentialCheck = { result: "permission_missing", key_page: "https://kalshi.com/account/profile", balances: [], steps: [
			{ step: "rest", status: "passed" },
			{ step: "permissions", status: "failed", code: "permission_missing", venue_code: "scopes", missing: ["trade"] }] }
		render(<CredentialCheckResult check={readOnly} venue="KALSHI" />)
		result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("Kalshi：这个 Key 没有 write 或 write::trade 权限")
		expect(screen.getByRole("link", { name: /打开 KALSHI API 管理/ }).getAttribute("href")).toBe("https://kalshi.com/account/profile")
		cleanup()
		render(<CredentialCheckResult check={{ ...readOnly, key_page: "https://demo.kalshi.co/account/profile" }} venue="KALSHI" />)
		expect(screen.getByRole("link", { name: /打开 KALSHI API 管理/ }).getAttribute("href")).toBe("https://demo.kalshi.co/account/profile")
	})

	it("links the key page the check names, and none when it names none", () => {
		// Which page fixes a result (the demo site or the account page) is the backend's answer, per exchange and mode.
		const check: CredentialCheck = { result: "permission_missing", balances: [], steps: [
			{ step: "rest", status: "failed", code: "permission_missing", venue_code: "FORBIDDEN", missing: ["futures"] }] }
		render(<CredentialCheckResult check={{ ...check, key_page: "https://testnet.gate.com/myaccount/profile/api-key/manage" }} venue="GATEIO" />)
		expect(screen.getByRole("link", { name: /打开 GATEIO API 管理/ }).getAttribute("href")).toBe("https://testnet.gate.com/myaccount/profile/api-key/manage")
		cleanup()
		render(<CredentialCheckResult check={check} venue="GATEIO" />)
		expect(screen.queryByRole("link")).toBeNull()
		cleanup()
		render(<CredentialCheckResult check={{ ...check, key_page: null }} venue="GATEIO" />)
		expect(screen.queryByRole("link")).toBeNull()
	})

	it("says when the test ran, so an older verdict is not read as the current one", () => {
		render(<CredentialCheckResult check={{ result: "ok", checked_at: "2026-11-09T06:03:22Z", balances: [], steps: [{ step: "rest", status: "passed" }] }} venue="GATEIO" />)
		const when = screen.getByTestId("credential-check-time").textContent ?? ""
		expect(when).toMatch(/^测试于 \d{2}:\d{2}:\d{2} · 本机凭证检查结果$/)
		cleanup()
		render(<CredentialCheckResult check={{ result: "ok", balances: [], steps: [] }} venue="GATEIO" />)
		expect(screen.queryByTestId("credential-check-time")).toBeNull()
	})

	it("tells a read-only Bybit key apart from one without the contract permission", () => {
		const readOnly: CredentialCheck = { result: "permission_missing", key_page: "https://www.bybit.com/app/user/api-management", steps: [
			{ step: "rest", status: "failed", code: "permission_missing", venue_code: "10005" },
			{ step: "permissions", status: "failed", code: "permission_missing", venue_code: "readOnly=1", missing: ["trade"] }] }
		render(<CredentialCheckResult check={readOnly} venue="BYBIT" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("Bybit：这个 Key 是只读的")
		expect(screen.getByRole("link", { name: /打开 BYBIT API 管理/ }).getAttribute("href")).toBe("https://www.bybit.com/app/user/api-management")
		cleanup()
		const noContract: CredentialCheck = { result: "permission_missing", steps: [
			{ step: "rest", status: "passed" },
			{ step: "permissions", status: "failed", code: "permission_missing", venue_code: "permissions", missing: ["futures"] }] }
		render(<CredentialCheckResult check={noContract} venue="BYBIT" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("勾选“合约”（订单、持仓）或“统一交易”")
		cleanup()
		// Demo keys have no key read: the refusal keeps Bybit's own words.
		const unnamed: CredentialCheck = { result: "permission_missing", steps: [
			{ step: "rest", status: "failed", code: "permission_missing", venue_code: "10005" },
			{ step: "permissions", status: "skipped" }] }
		render(<CredentialCheckResult check={unnamed} venue="BYBIT" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("Bybit 因缺少权限拒绝了这个 Key")
	})

	it("explains a Bitget account that is switching modes and a Gate account without futures", () => {
		render(<CredentialCheckResult check={{ result: "account_mode_unsupported", steps: [
			{ step: "permissions", status: "failed", code: "account_mode_unsupported", venue_code: "accountMode=switching" }] }} venue="BITGET" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("Bitget 账户正在切换模式")
		cleanup()
		render(<CredentialCheckResult check={{ result: "account_mode_unsupported", steps: [
			{ step: "rest", status: "failed", code: "account_mode_unsupported", venue_code: "USER_NOT_FOUND" }] }} venue="GATEIO" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("还没有开通合约账户")
		expect(screen.queryByRole("link")).toBeNull()
	})

	it("falls back to the general wording for an exchange without its own", () => {
		render(<CredentialCheckResult check={{ result: "permission_missing", steps: [
			{ step: "permissions", status: "failed", code: "permission_missing", missing: ["futures"] }] }} venue="KRAKEN" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("在交易所的 API 管理里为这个 Key 开启合约")
		expect(screen.queryByRole("link")).toBeNull()
	})

	it("shows a dYdX public-only check as partial", () => {
		const check: CredentialCheck = { result: "partial", balances: [{ currency: "USDC", total: "10" }], steps: [
			{ step: "fields", status: "passed" }, { step: "rest", label: "publicRest", status: "passed" },
			{ step: "permissions", status: "skipped" }, { step: "websocket", status: "skipped" }] }
		render(<CredentialCheckResult check={check} venue="DYDX" />)
		const view = screen.getByTestId("credential-check")
		expect(view.textContent).toContain("部分验证：公开账户读取成功")
		expect(view.textContent).toContain("签名授权、交易权限和私有推送尚未验证")
		expect(view.textContent).toContain("公开账户读取 · 通过")
		expect(view.textContent).toContain("余额：USDC 10")
		expect(view.className).not.toContain("danger")
	})

	it("suspects an API key wallet address when dYdX finds no subaccount", () => {
		render(<CredentialCheckResult check={{ result: "account_empty", steps: [
			{ step: "rest", status: "failed", code: "account_empty", venue_code: "HTTP 404" }] }} venue="DYDX" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("不是 API Key 钱包地址")
	})

	it("distinguishes verified dYdX ownership from untested trading permissions", () => {
		// A passed authorization check must still not be shown as order permission or the private stream having passed.
		render(<CredentialCheckResult check={{ result: "partial", steps: [
			{ step: "rest", status: "passed" }, { step: "account_ownership", status: "passed" },
			{ step: "websocket", status: "skipped" }] }} venue="DYDX" />)
		const text = screen.getByTestId("credential-check").textContent
		expect(text).toContain("私钥与账户匹配 · 通过")
		expect(text).toContain("链上委托认证器匹配")
		expect(text).toContain("实际下单权限和私有推送尚未验证")
		expect(text).not.toContain("授权要到策略启动时")
	})

	it.each(["permission_missing", "account_key_mismatch"])("shows dYdX authorization rejection %s as a failure", (result) => {
		render(<CredentialCheckResult check={{ result, steps: [
			{ step: "rest", status: "passed" }, { step: "account_ownership", status: "failed", code: result }] }} venue="DYDX" />)
		const text = screen.getByTestId("credential-check").textContent
		expect(text).toContain("私钥与账户匹配 · 失败")
		expect(text).toContain("主钱包")
		expect(text).not.toContain("Hyperliquid")
		expect(text).not.toContain("部分验证")
	})

	it("explains an OKX account in spot mode", () => {
		const check: CredentialCheck = { result: "account_mode_unsupported", steps: [
			{ step: "permissions", status: "failed", code: "account_mode_unsupported", venue_code: "acctLv=1" }] }
		render(<CredentialCheckResult check={check} venue="OKX" />)
		expect(screen.getByTestId("credential-check").textContent).toContain("合约模式")
	})

	it.each(["account_mode_unsupported", "position_mode_unsupported"])("Aster %s 不误报交易所账户不能交易合约", (venueCode) => {
		render(<CredentialCheckResult venue="ASTER" check={{ result: "account_mode_unsupported", checked_at: "2026-11-14T14:00:00Z", steps: [
			{ step: "rest", status: "passed" },
			{ step: "permissions", label: "aster_permissions", status: "failed", code: "account_mode_unsupported", venue_code: venueCode },
		] }} />)
		const text = screen.getByTestId("credential-check").textContent
		expect(text).toContain("Aster 账户模式与适配器不兼容")
		expect(text).toContain("Agent 权限与账户模式 · 失败")
		expect(text).toContain("单资产和多资产保证金均受支持")
		expect(text).not.toContain("账户当前的模式不能交易永续合约")
		expect(text).not.toContain("结果来自交易所实时返回")
		if (venueCode === "position_mode_unsupported") expect(text).toContain("仅支持单向持仓")
	})

	describe.each(["LIGHTER", "KALSHI"])("%s 检查范围说明", (venue) => {
		it.each([
			["zh-CN", "本次测试通过", "暂不支持自动验证", "未获取到当前 Key 的权限信息", "本次测试不验证实际下单能力。"],
			["zh-TW", "本次測試通過", "暫不支援自動驗證", "未取得目前 Key 的權限資訊", "本次測試不驗證實際下單能力。"],
			["en", "Test passed", "Automatic verification is not supported yet", "Permissions for the current key were not returned", "This test does not verify actual order placement."],
			["ko", "이번 테스트 통과", "자동 검증은 아직 지원하지 않습니다", "현재 키의 권한 정보를 받지 못했습니다", "이 테스트는 실제 주문 가능 여부를 검증하지 않습니다."],
		] as const)("在 %s 中沿用成功样式并仅说明一次验证范围", async (locale, summary, unsupported, unavailable, scope) => {
			await initializeI18n(locale)
			const check: CredentialCheck = { result: "ok", balances: [{ currency: "USDC", total: "100" }],
				warnings: [{ code: "permissions_unverified" }], steps: [
					{ step: "fields", status: "passed" }, { step: "rest", status: "passed", ...(venue === "LIGHTER" ? { label: "public_account" } : {}) },
					{ step: "permissions", status: "skipped", code: venue === "LIGHTER" ? "check_not_implemented" : "permission_info_unavailable" },
					{ step: "websocket", status: "passed" },
				] }
			render(<CredentialCheckResult check={check} venue={venue} />)
			const result = screen.getByTestId("credential-check")
			expect(result.textContent).toContain(summary)
			expect(result.textContent).toContain(venue === "LIGHTER" ? unsupported : unavailable)
			expect(result.textContent).toContain("USDC 100")
			expect(result.className).toContain("--brand-faint")
			expect(result.className).not.toContain("--warning")
			expect(screen.queryByTestId("credential-check-warning")).toBeNull()
			expect(screen.getAllByText(scope)).toHaveLength(1)
			if (venue === "LIGHTER" && locale === "zh-CN") {
				expect(result.textContent).toContain("公开账户读取 · 通过")
				expect(result.textContent).toContain("私有推送登录 · 通过")
			}
		})

		it("权限未验证与资金告警同时存在时保留黄色提示和资金结论", () => {
			render(<CredentialCheckResult venue={venue} check={{ result: "ok", warnings: [
				{ code: "permissions_unverified" }, { code: "balance_empty", currency: "USDC" }],
				steps: [{ step: "permissions", status: "skipped" }] }} />)
			const result = screen.getByTestId("credential-check")
			expect(result.className).toContain("--warning")
			expect(result.textContent).toContain("连接正常，但账户还不能启动策略")
			expect(screen.getAllByTestId("credential-check-warning")).toHaveLength(1)
			expect(screen.getByTestId("credential-check-warning").textContent).toContain("合约账户里没有 USDC")
		})

		it.each(["authentication_failed", "permission_missing"])("%s 仍按真实失败展示", (result) => {
			render(<CredentialCheckResult venue={venue} check={{ result, warnings: [{ code: "permissions_unverified" }],
				steps: [{ step: "permissions", status: "failed", code: result }] }} />)
			const view = screen.getByTestId("credential-check")
			expect(view.className).toContain("--danger")
			expect(view.textContent).toContain("API Key 权限 · 失败")
			expect(view.textContent).not.toContain("本次测试通过")
		})
	})

	it.each([undefined, "future_reason"])("旧结果或未知跳过原因 %s 不推断成不支持", (code) => {
		render(<CredentialCheckResult venue="KALSHI" check={{ result: "ok", warnings: [{ code: "permissions_unverified" }],
			steps: [{ step: "permissions", status: "skipped", code }] }} />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("API Key 权限 · 本次未验证")
		expect(result.textContent).not.toContain("暂不支持")
		expect(result.textContent).not.toContain("future_reason")
		expect(result.className).toContain("--brand-faint")
	})

	it.each(["BINANCE", "BYBIT"])("%s 当前环境未覆盖的检查使用相同的成功样式", (venue) => {
		render(<CredentialCheckResult venue={venue} check={{ result: "ok", steps: [
			{ step: "permissions", status: "skipped", code: "environment_not_covered" },
			{ step: "websocket", status: "skipped", code: "check_not_implemented" }] }} />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("API Key 权限 · 当前环境暂未覆盖此项检查")
		expect(result.textContent).toContain("私有推送登录 · 暂不支持自动验证")
		expect(result.className).toContain("--brand-faint")
	})

	it("Kalshi 已取得权限时不显示未验证说明", () => {
		render(<CredentialCheckResult venue="KALSHI" check={{ result: "ok", steps: [
			{ step: "permissions", status: "passed" }, { step: "websocket", status: "passed" }] }} />)
		expect(screen.getByTestId("credential-check").textContent).toContain("API Key 权限 · 通过")
		expect(screen.queryByTestId("credential-check-scope")).toBeNull()
	})

	it("does not present a public Lighter balance as successful private authentication", () => {
		const check: CredentialCheck = { result: "authentication_failed", balances: [{ currency: "USDC", total: "100" }],
			warnings: [{ code: "permissions_unverified" }], steps: [
				{ step: "rest", label: "public_account", status: "passed" }, { step: "permissions", status: "skipped" },
				{ step: "websocket", status: "failed", code: "authentication_failed" },
			] }
		render(<CredentialCheckResult check={check} venue="LIGHTER" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain("公开账户读取 · 通过")
		expect(result.textContent).toContain("私有推送登录 · 失败")
		expect(result.textContent).not.toContain("账户连接已验证")
		expect(result.textContent).not.toContain("USDC 100")
	})

	it.each([
		["zh-CN", "凭证字段格式不正确", "尚未向交易所验证凭证"],
		["zh-TW", "憑證欄位格式不正確", "尚未向交易所驗證憑證"],
		["en", "Credential field format is invalid", "Exchange authentication has not been attempted"],
		["ko", "자격 증명 필드 형식이 올바르지 않습니다", "거래소 인증은 아직 시도하지 않았습니다"],
	] as const)("describes local credential validation without claiming exchange rejection in %s", async (locale, summary, hint) => {
		await initializeI18n(locale)
		const check: CredentialCheck = { result: "credentials_invalid", steps: [
			{ step: "fields", status: "failed", code: "credentials_invalid", detail: "account index must be a whole number" },
		] }
		render(<CredentialCheckResult check={check} venue="LIGHTER" />)
		const result = screen.getByTestId("credential-check")
		expect(result.textContent).toContain(summary)
		expect(result.textContent).toContain(hint)
		expect(result.textContent).toContain("account index must be a whole number")
		expect(result.textContent).not.toContain("Passphrase")
		expect(screen.queryByRole("link")).toBeNull()
	})
})
