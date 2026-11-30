// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import App from "./App"
import { initializeI18n, type SupportedLocale } from "./i18n"
import { LocaleProvider } from "./i18n/LocaleProvider"
import { advanceAuthGeneration, currentAuthGeneration } from "./api/operations"
import { setSessionForTests, startSession } from "./api/session"
import type { DashboardIdentity } from "./model/types"
import { accepted, needsConfirmation, stubOperations } from "./test/operations"

type Handler = (args: Record<string, unknown>) => unknown
type Handlers = Record<string, Handler | ReturnType<typeof needsConfirmation>>

const ACCOUNT = "a".repeat(64)
const LOGIN = "login-id-12345678901234567890"
const emptyPage = { strategies: [], total: 0, page: 1, page_size: 15 }

const labels: Record<SupportedLocale, string> = { en: "Marketplace", ko: "마켓플레이스", "zh-CN": "策略市场", "zh-TW": "策略市集" }
const defaultSortLabels: Record<SupportedLocale, string> = {
	en: "Highest annualized return",
	ko: "연환산 수익률 높은 순",
	"zh-CN": "年化收益率最高",
	"zh-TW": "年化報酬率最高",
}
const sortLabels: Record<SupportedLocale, string[]> = {
	en: ["Highest annualized return", "Newest first", "Lowest maximum drawdown", "Highest Sharpe ratio"],
	ko: ["연환산 수익률 높은 순", "최신 등록순", "최대 낙폭 낮은 순", "샤프지수 높은 순"],
	"zh-CN": ["年化收益率最高", "最新发布", "最大回撤最低", "夏普率最高"],
	"zh-TW": ["年化報酬率最高", "最新發布", "最大回撤最低", "夏普率最高"],
}
const signInLabels: Record<SupportedLocale, string> = { en: "Sign in", ko: "로그인", "zh-CN": "登录", "zh-TW": "登入" }
// Signed out, the sidebar account menu holds sign in.
const accountMenuLabels: Record<SupportedLocale, string> = { en: "Account menu", ko: "계정 메뉴", "zh-CN": "账户菜单", "zh-TW": "帳戶選單" }
const loginGateLabels: Record<SupportedLocale, string> = {
	en: "Sign in to continue", ko: "계속하려면 로그인하세요", "zh-CN": "登录后继续", "zh-TW": "登入後繼續",
}

const signedOut = (): Handlers => ({
	"identity.status.get": () => ({ authenticated: false, account_ref: null }),
	"identity.login.start": () => ({ login_id: LOGIN, expires_in: 600 }),
	"identity.login.cancel": () => ({ canceled: true }),
	"catalog.strategy.browse": () => emptyPage,
})

const signedIn = (profile: Record<string, unknown> = {}): Handlers => ({
	"identity.status.get": () => ({ authenticated: true, account_ref: ACCOUNT }),
	"identity.profile.get": () => ({ account_ref: ACCOUNT, display_name: "Emma", email: "emma@example.com", avatar_url: null, ...profile }),
	"strategy.installed.view": () => ({ strategies: [] }),
	"backtest.result.browse": () => ({ runs: [] }),
	"job.list": () => ({ jobs: [] }),
	"catalog.strategy.browse": () => emptyPage,
})

function account(initial = false) {
	let authenticated = initial
	return {
		signIn: () => { authenticated = true },
		handlers: (): Handlers => ({
			...signedOut(),
			"identity.status.get": () => ({ authenticated, account_ref: authenticated ? ACCOUNT : null }),
			"identity.profile.get": () => ({ account_ref: ACCOUNT, display_name: "Emma", email: null, avatar_url: null }),
			"strategy.installed.view": () => ({ strategies: [] }),
			"backtest.result.browse": () => ({ runs: [] }),
			"job.list": () => ({ jobs: [] }),
		}),
	}
}

const renderApp = async (locale: SupportedLocale = "en", identity?: DashboardIdentity) => {
	await initializeI18n(locale)
	return render(<LocaleProvider initialLocale={locale}><App identity={identity} /></LocaleProvider>)
}

function overrideTransport(fetch: ReturnType<typeof vi.fn>, operation: string, answer: () => Promise<Response>) {
	const base = fetch.getMockImplementation()!
	fetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) =>
		String(input).endsWith(`/operations/${operation}`) ? answer() : base(input, init))
}

const sampleWorkspace = (name = "sample", displayName = "Sample strategy") => {
	const leg = {
		id: "BINANCE",
		venue: "BINANCE",
		markets: [{ instrument_id: "BTCUSDT-PERP.BINANCE", bar_type: "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", venue: "BINANCE", data_type: "bars" }],
		base_currency: "USDT",
		account_type: "USDT_FUTURES",
		oms_type: "NETTING",
		defaults: { starting_balance: 10000, leverage: 5, maker_fee_bps: 2, taker_fee_bps: 5 },
		constraints: { starting_balance: { minimum: 1, maximum: 1_000_000_000_000 }, leverage_options: [1, 2, 3, 5, 10], fee_bps: { minimum: 0, maximum: 10000 } },
	}
	return {
		workspace: {
			schema_version: 1,
			strategy: { name, display_name: displayName, venue_model: "single_venue", venue_model_supported: true },
			configurations: [{ name: "default", source: "package" }],
			active_configuration: {
				name: "default", source: "package", revision: 0, stale: false, base_preset: "default", base_config_sha256: "a".repeat(64),
				selected_target_id: "BINANCE",
				targets: [{ id: "BINANCE", label: "BINANCE", venue_model: "single_venue", legs: [leg] }],
				settings: { starting_balances: { BINANCE: 10000 }, leverages: { BINANCE: 5 }, maker_fee_bps: { BINANCE: 2 }, taker_fee_bps: { BINANCE: 5 } },
				constraints: { BINANCE: leg.constraints },
				locked: { legs: [leg] },
			},
			capabilities: { period_days: [30, 90, 365], multi_venue_execution: false },
		},
		resolved_plan: {},
		workspace_revision: 0,
		workspace_digest: "d".repeat(64),
	}
}
const installedSample = { name: "sample", display_name: "Sample strategy", content_locale: "en", presets: ["default"],
	marketplace: { slug: "sample", version: "1.0.0" } }
const credentials = { credentials: [{ venue: "BINANCE", modes: { demo: [], live: [] } }] }

const openSignIn = async (locale: SupportedLocale = "en") => {
	fireEvent.pointerDown(await screen.findByRole("button", { name: accountMenuLabels[locale] }), { button: 0, ctrlKey: false })
	fireEvent.click(await screen.findByRole("menuitem", { name: signInLabels[locale] }))
}
const requestCode = async () => {
	fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "user@example.com" } })
	fireEvent.click(screen.getByRole("button", { name: "Continue with email" }))
}
const openAccountMenu = async (name = "Open account") =>
	fireEvent.pointerDown(await screen.findByRole("button", { name }), { button: 0, ctrlKey: false })
const menuItems = (menu: HTMLElement) => [...menu.querySelectorAll('[role^="menuitem"]')].map((item) => item.getAttribute("aria-label") ?? item.textContent)
const chooseLanguage = async (language: string, menuName = "Open account") => {
	await openAccountMenu(menuName)
	fireEvent.click(await screen.findByRole("menuitem", { name: /^Language/ }))
	fireEvent.click(await screen.findByRole("menuitemradio", { name: language }))
}
const chooseSignOut = async () => {
	await openAccountMenu()
	fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out" }))
}
const openSampleWorkspace = async () => {
	fireEvent.click((await screen.findAllByRole("button", { name: "Downloaded strategies" }))[0])
	const card = (await screen.findByText("Sample strategy")).closest("article")
	fireEvent.click(within(card!).getByRole("button", { name: /Open strategy/ }))
}

afterEach(() => {
	cleanup()
	vi.useRealTimers()
	vi.restoreAllMocks()
	vi.unstubAllGlobals()
	window.history.replaceState({}, "", "/")
	window.localStorage.clear()
	delete document.documentElement.dataset.theme
})

describe("dashboard shell", () => {
	for (const [environment, label] of [["local", "本地环境"], ["unknown", "环境未知"]] as const) {
		it(`shows the actual ${environment} environment and product version`, async () => {
			stubOperations(signedOut())
			await renderApp("zh-CN", { environment, version: "1.2.7", marketplace_origin: "https://api.algorover.ai" })
			// The environment and version sit in the sidebar account menu.
			await openAccountMenu("账户菜单")
			expect((await screen.findByText(label)).getAttribute("title")).toBe("https://api.algorover.ai")
			expect(screen.getByRole("menuitem", { name: /检查更新/ }).textContent).toContain("V1.2.7")
		})
	}

	it("shows the product version without naming the production environment", async () => {
		stubOperations(signedOut())
		await renderApp("zh-CN", { environment: "production", version: "1.2.7", marketplace_origin: "https://api.algorover.ai" })
		await openAccountMenu("账户菜单")
		expect((await screen.findByRole("menuitem", { name: /检查更新/ })).textContent).toContain("V1.2.7")
		expect(screen.queryByText("正式环境")).toBeNull()
	})

	it("says in the top bar whether the page comes from this computer or the user's VPS", async () => {
		stubOperations(signedOut())
		await renderApp("zh-CN", { environment: "production", version: "1.2.7", placement: "remote", placement_host: "ubuntu01" })
		const badge = await screen.findByText("运行在 VPS · ubuntu01")
		expect(badge.closest("header")).toBeTruthy()
		expect(badge.getAttribute("aria-label")).toBe("运行在 VPS · ubuntu01: 这个页面来自你的 VPS，经 SSH 隧道打开。")
		cleanup()
		stubOperations(signedOut())
		await renderApp("en", { environment: "production", version: "1.2.7", placement: "local" })
		const local = await screen.findByText("Running on this computer")
		expect(local.className).toContain("local")
		expect(screen.queryByText(/Running on VPS/)).toBeNull()
	})

	it("says that AlgoRover has to be opened again after a reboot when no service manager runs it", async () => {
		stubOperations(signedIn())
		await renderApp("zh-CN", { environment: "production", version: "1.2.7", placement: "local", autostart: false })
		const badge = await screen.findByText("重启后需手动恢复")
		expect(badge.closest("header")).toBeTruthy()
		expect(badge.getAttribute("aria-label")).toContain("在对话中重新打开 AlgoRover")
		const notice = await screen.findByTestId("autostart-notice")
		expect(notice.textContent).toContain("这台机器重启或注销登录后不会自动启动")
		fireEvent.click(within(notice).getByRole("button", { name: "关闭" }))
		expect(screen.queryByTestId("autostart-notice")).toBeNull()
		expect(screen.getByText("重启后需手动恢复")).toBeTruthy()
		cleanup()
		stubOperations(signedIn())
		await renderApp("zh-CN", { environment: "production", version: "1.2.7", placement: "local" })
		await screen.findByText("运行在本机")
		expect(screen.queryByText("重启后需手动恢复")).toBeNull()
		expect(screen.queryByTestId("autostart-notice")).toBeNull()
	})

	it("does not label a missing environment identity as Local", async () => {
		stubOperations(signedOut())
		await renderApp()
		await openAccountMenu("Account menu")
		expect(await screen.findByText("Environment unknown")).toBeTruthy()
		expect(screen.queryByText("Local runtime")).toBeNull()
	})

	it("opens the ordinary Marketplace without a strategy dialog", async () => {
		window.history.replaceState({}, "", "/#/marketplace")
		const host = stubOperations(signedOut())
		await renderApp()
		expect(await screen.findByRole("heading", { name: "Explore strategy packages." })).toBeTruthy()
		expect(screen.queryByRole("dialog")).toBeNull()
		expect(host.operations()).not.toContain("catalog.strategy.detail")
	})

	it("opens an exact strategy link from the current URL", async () => {
		const digest = "a".repeat(64)
		window.history.replaceState({}, "", `/#/_target/v1/strategy/trend-alpha/1.2.3/${digest}`)
		const host = stubOperations({ ...signedOut(), "catalog.strategy.detail": () => ({ strategy: {
			slug: "trend-alpha", version: "1.2.3", content_sha256: digest, name: "Trend Alpha", summary: "Exact target" } }) })
		await renderApp()
		expect(within(await screen.findByRole("dialog")).getByRole("heading", { name: "Trend Alpha" })).toBeTruthy()
		expect(window.location.hash).toBe("#/marketplace")
		expect(host.calls.find((call) => call.operation === "catalog.strategy.detail")?.args).toEqual({ slug: "trend-alpha", version: "1.2.3", locale: "en" })
	})

	it("opens the redeem dialog from a conversation's redeem link and removes the code from the address", async () => {
		window.history.replaceState({}, "", "/#/_target/v1/redeem/EP-7K3M-9QX2-H8WD-4TRC")
		const host = stubOperations({ ...signedOut(), "redeem.code.resolve": () => ({
			code_status: "available", agent: { display_name: "Emma" },
			strategy: { slug: "trend-alpha", name: "Trend Alpha", available: true, access_mode: "redeem_code", current_version: "1.2.3", content_sha256: null },
		}) })
		await renderApp()
		const dialog = await screen.findByRole("dialog")
		expect(await within(dialog).findByText("Trend Alpha · Pro Trader: Emma")).toBeTruthy()
		expect(window.location.hash).toBe("#/marketplace")
		expect(host.calls.find((call) => call.operation === "redeem.code.resolve")?.args).toEqual({ code: "EP-7K3M-9QX2-H8WD-4TRC" })
		expect(host.operations()).not.toContain("redeem.code.claim")
	})

	const customDetail = () => ({
		custom_id: "k7m2q9", label: { kind: "user", text: "Period 20" }, label_text: "Period 20", base_name: "Adaptive ADX",
		display_name: "Adaptive ADX · Period 20", source: { kind: "marketplace", slug: "adaptive-adx", version: "2.3.2" },
		root: { slug: "adaptive-adx", version: "2.3.2" }, summary: null, assets: [], risk_profile: null, current_revision: 1,
		current: { revision: 1, slug: "custom-k7m2q9-r1", version: "0.0.1", created_at: "2026-10-12T08:00:00Z", change_summary: "length 14→20",
			strategy: "custom_k7m2q9_r1" },
		revision_count: 1, draft: { state: "clean", path: "/tmp/draft", matches_revision: 1, changed_files: [], ignored_files: [] },
		latest_backtest: null, instances: { known: true, running: 0, items: [] }, created_at: "2026-10-12T08:00:00Z", updated_at: "2026-10-12T08:00:00Z",
		revisions: [], parameters: { preset: "default", source: "revision", items: [] },
		market: { preset: "default", retargetable: false, reason: "markets_complex" },
	})
	const customRevision = { name: "custom_k7m2q9_r1", display_name: "Adaptive ADX · Period 20 r1", content_locale: "en", presets: ["default"],
		source: "custom", marketplace: { source: "custom", slug: "custom-k7m2q9-r1", version: "0.0.1" },
		custom: { id: "k7m2q9", revision: 1, label: "Period 20", current: true }, venue_model: "single_venue", venue_model_supported: true }

	for (const link of ["/#/_target/v1/custom/k7m2q9/r1", `/#/_target/v1/strategy/custom-k7m2q9-r1/0.0.1/${"a".repeat(64)}`]) {
		it(`opens a custom strategy from the assistant link ${link.slice(0, 32)}…`, async () => {
			window.history.replaceState({}, "", link)
			const host = stubOperations({ ...signedIn(), "custom_strategy.get": () => ({ custom_strategy: customDetail() }) })
			await renderApp()
			await waitFor(() => expect(host.calls.find((call) => call.operation === "custom_strategy.get")?.args)
				.toMatchObject({ custom_id: "k7m2q9" }))
			expect(window.location.hash).toBe("#/custom")
			expect(host.operations()).not.toContain("catalog.strategy.detail")
		})
	}

	const liveAccounts = () => {
		const ready = { state: "ready", reason: null, since: "2026-11-01T00:00:00Z", actions: [] }
		const engines = ["OKX", "GATEIO"].map((venue) => ({ trading_account_key: `tak_${venue}_live`, account_ref: ACCOUNT, venue, mode: "live",
			process: "running", engine: ready, actions: [] }))
		return {
			"trading.service.status": () => ({ state: "running", engines }),
			"trading.state.get": ({ venue }: Record<string, unknown>) => ({ trading_account_key: `tak_${String(venue)}_live`, venue, mode: "live", seq: 1, engine: ready,
				exposures: [], open_intents: [], instances: venue !== "GATEIO" ? [] : [{ instance_id: "si_new", strategy: { slug: "sample", version: "1.0.0" }, mode: "live",
					desired: { state: "running" }, actual: { ...ready, state: "running" }, risk: { mode: "normal", reasons: [] }, instruments: ["BTC_USDT-PERP.GATEIO"], preset: "default" }] }),
			"trading.events.list": () => ({ events: [] }),
			"trading.market.get": () => ({ node_running: false, positions: [], realized_pnl: [], account: { rows: [] } }),
			"trading.entitlement.refresh": () => ({}),
			"diagnostics.failure.list": () => ({ failures: [] }),
		}
	}
	const accountLink = "/#/_target/v1/trading-account/GATEIO/live/si_new"

	it("opens a conversation's link at its trading account, then leaves the address an ordinary one", async () => {
		window.localStorage.setItem("algorover.live.selectedAccount", "tak_OKX_live")
		window.history.replaceState({}, "", accountLink)
		stubOperations({ ...signedIn(), ...liveAccounts() })
		await renderApp()
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBe("true")
		expect(screen.getByTestId("account-tile-tak_GATEIO_live").getAttribute("aria-selected")).toBe("true")
		expect(window.location.hash).toBe("#/live")
	})

	it("follows a new conversation link when the monitor is already open in this tab", async () => {
		window.localStorage.setItem("algorover.live.selectedAccount", "tak_OKX_live")
		window.history.replaceState({}, "", "/#/live")
		stubOperations({ ...signedIn(), ...liveAccounts() })
		await renderApp()
		await waitFor(() => expect(screen.getByTestId("account-tile-tak_OKX_live").getAttribute("aria-selected")).toBe("true"))
		act(() => { window.location.hash = accountLink.slice(1) })
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBe("true")
		expect(window.location.hash).toBe("#/live")
	})

	it("keeps a conversation's trading account link across signing in", async () => {
		window.localStorage.setItem("algorover.live.selectedAccount", "tak_OKX_live")
		window.history.replaceState({}, "", accountLink)
		const state = account()
		stubOperations({ ...state.handlers(), ...liveAccounts(),
			"identity.login.google.open": () => ({ opened: true }),
			"identity.login.google.status": () => { state.signIn(); return { status: "authenticated", error: null } } })
		await renderApp()
		await waitFor(() => expect(window.location.hash).toBe("#/marketplace"))
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect((await screen.findByTestId("instance-si_new")).getAttribute("aria-current")).toBe("true")
		expect(window.location.hash).toBe("#/live")
	})

	it("loads a revision saved in a conversation after the page read the installed strategies", async () => {
		window.history.replaceState({}, "", "/#/_target/v1/custom/k7m2q9")
		let views = 0
		const host = stubOperations({ ...signedIn(), "custom_strategy.get": () => ({ custom_strategy: customDetail() }),
			"strategy.installed.view": () => ({ strategies: views++ === 0 ? [] : [customRevision] }),
			"workspace.configuration.open": () => { throw new Error("workspace_storage_error") } })
		await renderApp()
		await waitFor(() => expect(host.calls.some((call) => call.operation === "workspace.configuration.open"
			&& call.args.strategy === "custom_k7m2q9_r1")).toBe(true))
		expect(views).toBeGreaterThanOrEqual(2)
		expect(screen.queryByText(/is not in the installed strategy list yet/)).toBeNull()
	})

	const strategyLink = `/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`
	for (const [name, link, answer] of [
		["a link of the assistant", `/#${strategyLink}`, { csrf: "c1", profile: "live" }],
		// The link lost its page on the way (re-created without it, or cut): the Host remembers it.
		["a bare Dashboard address", "/", { csrf: "c2", profile: "live", next: strategyLink }],
	] as const) {
		it(`opens the strategy dialog from ${name}`, async () => {
			const digest = "a".repeat(64)
			const host = stubOperations({ ...signedOut(), "catalog.strategy.detail": () => ({ strategy: {
				slug: "trend-alpha", version: "1.2.3", content_sha256: digest, name: "Trend Alpha", summary: "Exact target" } }) })
			const tokens: unknown[] = []
			const base = host.fetch.getMockImplementation()!
			host.fetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
				if (String(input) !== "/app/api/session") return base(input, init)
				tokens.push(JSON.parse(String(init?.body)))
				return new Response(JSON.stringify(answer), { status: 200, headers: { "Content-Type": "application/json" } })
			})
			setSessionForTests(null)
			window.history.replaceState({}, "", link)
			await startSession()
			expect(window.location.hash).toBe(`#${strategyLink}`)
			await renderApp()
			const dialog = await screen.findByRole("dialog")
			expect(within(dialog).getByRole("heading", { name: "Trend Alpha" })).toBeTruthy()
			expect(within(dialog).getByText("Exact target")).toBeTruthy()
			expect(window.location.hash).toBe("#/marketplace")
			expect(host.calls.find((call) => call.operation === "catalog.strategy.detail")?.args).toEqual({ slug: "trend-alpha", version: "1.2.3", locale: "en" })
			expect(tokens).toEqual([link === "/" ? { open: true } : {}])
		})
	}

	it("opens the strategy of a new assistant link in a tab that already shows the Dashboard", async () => {
		const digest = "a".repeat(64)
		const host = stubOperations({ ...signedOut(), "catalog.strategy.detail": () => ({ strategy: {
			slug: "trend-alpha", version: "1.2.3", content_sha256: digest, name: "Trend Alpha", summary: "Exact target" } }) })
		window.history.replaceState({}, "", "/#/marketplace")
		await renderApp()
		expect(await screen.findByRole("heading", { name: "Explore strategy packages." })).toBeTruthy()
		// Only the fragment changes: the browser does not reload the page.
		act(() => { window.location.hash = `#${strategyLink}` })
		expect(within(await screen.findByRole("dialog")).getByRole("heading", { name: "Trend Alpha" })).toBeTruthy()
		expect(window.location.hash).toBe("#/marketplace")
		expect(host.fetch.mock.calls.map(([input]) => String(input))).not.toContain("/app/api/session")
	})

	it("keeps the selected page in the URL across remounts and shows the trading service on Live", async () => {
		stubOperations({ ...signedIn(), "trading.service.status": () => ({ state: "running", settings: { prevent_sleep: true }, engines: [] }) })
		const first = await renderApp()
		fireEvent.click((await screen.findAllByRole("button", { name: "Live" }))[0])
		await waitFor(() => expect(window.location.hash).toBe("#/live"))
		first.unmount()
		await renderApp()
		expect((await screen.findAllByText(/Trading service/)).length).toBeGreaterThan(0)
		expect(await screen.findByText("No strategy deployed yet. Open a strategy and deploy it to Demo or Live.")).toBeTruthy()
	})

	for (const locale of Object.keys(signInLabels) as SupportedLocale[]) {
		it(`localizes the signed-out shell for ${locale}`, async () => {
			stubOperations(signedOut())
			const { container } = await renderApp(locale)
			expect((await screen.findAllByText(labels[locale])).length).toBeGreaterThan(0)
			expect(container.querySelector(".app-shell")).not.toBeNull()
			await openSignIn(locale)
			expect(await screen.findByRole("heading", { name: loginGateLabels[locale] })).toBeTruthy()
		})
	}

	for (const locale of Object.keys(labels) as SupportedLocale[]) {
		it(`renders navigation and browses the Marketplace in ${locale}`, async () => {
			const host = stubOperations(signedIn())
			await renderApp(locale)
			expect((await screen.findAllByText(labels[locale])).length).toBeGreaterThan(0)
			await waitFor(() => expect(host.calls.some((call) => call.operation === "catalog.strategy.browse" && call.args.locale === locale)).toBe(true))
			expect(host.calls.find((call) => call.operation === "catalog.strategy.browse")?.args).toMatchObject({ sort: "return" })
			const sort = screen.getByRole("button", { name: locale === "en" ? "Sort strategies" : locale === "ko" ? "전략 정렬" : "策略排序" })
			expect(sort.textContent).toContain(defaultSortLabels[locale])
			fireEvent.pointerDown(sort, { button: 0, ctrlKey: false })
			for (const label of sortLabels[locale]) expect(screen.getByRole("menuitemradio", { name: label })).toBeTruthy()
		})
	}

	it("keeps the page when the Host restarted with a new page token", async () => {
		const host = stubOperations(signedIn())
		const tokens: string[] = []
		const base = host.fetch.getMockImplementation()!
		host.fetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
			if (String(input) === "/app/api/session") {
				tokens.push("read")
				return new Response(JSON.stringify({ csrf: "after-restart", profile: "live" }), { status: 200 })
			}
			const csrf = new Headers(init?.headers).get("X-AlgoRover-CSRF")
			if (String(input).endsWith("/backtest.result.browse") && csrf !== "after-restart") return new Response("{}", { status: 401 })
			return base(input, init)
		})
		await renderApp()
		await waitFor(() => expect(host.operations()).toContain("backtest.result.browse"))
		expect(tokens).toEqual(["read"])
		expect(screen.queryByRole("heading", { name: "Cannot reach AlgoRover" })).toBeNull()
	})

	it("falls back to the account initial when the remote avatar fails to load", async () => {
		stubOperations(signedIn({ avatar_url: "https://example.test/broken-avatar.png" }))
		await renderApp()
		const accountButton = await screen.findByRole("button", { name: "Open account" })
		const avatar = await waitFor(() => { const image = accountButton.querySelector("img"); expect(image).not.toBeNull(); return image! })
		fireEvent.error(avatar)
		expect(accountButton.querySelector("img")).toBeNull()
		expect(accountButton.querySelector(".account-avatar")?.textContent).toBe("E")
	})

	it("keeps Marketplace cards readable and toggles the narrow sidebar", async () => {
		stubOperations({ ...signedIn(), "catalog.strategy.browse": () => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Summary" }], total: 1, page: 1, page_size: 15 }) })
		const { container } = await renderApp()
		const strategyCard = (await screen.findByText("Sample")).closest("article")
		expect(strategyCard?.className).toContain("equalHeight")
		expect(screen.getByRole("button", { name: "View details: Sample" })).toBeTruthy()
		expect(screen.getByRole("button", { name: "Install strategy" })).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Downloaded strategies" }))
		await waitFor(() => expect(container.querySelector(".strategies-grid")?.className).toContain("strategy-card-grid"))
		expect(container.querySelector(".app-shell")?.className).toContain("sidebar-collapsed")
		expect(screen.getByRole("button", { name: "Expand sidebar" }).getAttribute("aria-expanded")).toBe("false")
		fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }))
		expect(container.querySelector(".app-shell")?.className).not.toContain("sidebar-collapsed")
		expect(screen.getByRole("button", { name: "Collapse sidebar" }).getAttribute("aria-expanded")).toBe("true")
		// The expanded choice survives a reload.
		cleanup()
		const reloaded = await renderApp()
		await screen.findByRole("button", { name: "Collapse sidebar" })
		expect(reloaded.container.querySelector(".app-shell")?.className).not.toContain("sidebar-collapsed")
	})

	it("uses the left icon rail on narrow viewports without overwriting the desktop preference", async () => {
		const query = Object.assign(new EventTarget(), { matches: true })
		vi.stubGlobal("matchMedia", (media: string) => media === "(max-width: 720px)"
			? query
			: Object.assign(new EventTarget(), { matches: false }))
		window.localStorage.setItem("algorover.sidebar", "expanded")
		stubOperations(signedIn())
		const { container } = await renderApp()
		const sidebar = screen.getByRole("complementary")
		expect(container.querySelector(".app-shell")?.classList.contains("sidebar-collapsed")).toBe(true)
		expect(within(sidebar).getByRole("button", { name: "Credentials" })).toBeTruthy()
		expect(await within(sidebar).findByRole("button", { name: "Open account" })).toBeTruthy()
		expect(within(sidebar).queryByRole("button", { name: /^(Expand|Collapse) sidebar$/ })).toBeNull()

		act(() => {
			query.matches = false
			query.dispatchEvent(new Event("change"))
		})
		expect(within(sidebar).getByRole("button", { name: "Collapse sidebar" }).getAttribute("aria-expanded")).toBe("true")
		expect(window.localStorage.getItem("algorover.sidebar")).toBe("expanded")
	})

	it("orders the sidebar account menu and switches the color theme, signed in or out", async () => {
		stubOperations(signedIn({ display_name: "Ada", email: "ada@example.com" }))
		await renderApp("en", { version: "1.3.20" })
		await openAccountMenu()
		const menu = await screen.findByRole("menu")
		expect(within(menu).getByText("Ada")).toBeTruthy()
		expect(within(menu).getByText("ada@example.com")).toBeTruthy()
		expect(within(menu).getByText("Environment unknown")).toBeTruthy()
		// Account center, then the settings (appearance, language, version, community), then sign out last.
		expect(menuItems(menu)).toEqual(["Account center", "Light", "Dark", "LanguageEnglish", "Check for updatesV1.3.20", "Telegram", "Discord", "Sign out"])
		expect(within(menu).getByRole("menuitemradio", { name: "Dark" }).getAttribute("aria-checked")).toBe("true")
		fireEvent.click(within(menu).getByRole("menuitemradio", { name: "Light" }))
		expect(document.documentElement.dataset.theme).toBe("light")
		expect(window.localStorage.getItem("algorover.theme")).toBe("light")

		cleanup()
		stubOperations(signedOut())
		await renderApp()
		await openAccountMenu("Account menu")
		const signedOutMenu = await screen.findByRole("menu")
		expect(within(signedOutMenu).getByText("Not signed in")).toBeTruthy()
		expect(menuItems(signedOutMenu)).toEqual(["Sign in", "Light", "Dark", "LanguageEnglish", "Check for updates—", "Telegram", "Discord"])
		fireEvent.click(within(signedOutMenu).getByRole("menuitemradio", { name: "Dark" }))
		expect(document.documentElement.dataset.theme).toBe("dark")
		expect(window.localStorage.getItem("algorover.theme")).toBe("dark")
		// Choosing a theme leaves the menu open.
		expect(screen.getByRole("menu")).toBeTruthy()
	})

	it("opens the account center only from the account menu", async () => {
		stubOperations({ ...signedIn(), "marketplace.history.list": () => ({ installations: [] }) })
		const { container } = await renderApp()
		const trigger = await screen.findByRole("button", { name: "Open account" })
		// The pages above no longer list the account center.
		expect([...container.querySelectorAll(".sidebar nav button")].map((button) => button.getAttribute("aria-label")))
			.toEqual(["Marketplace", "Downloaded strategies", "Custom strategies", "Live", "Credentials"])
		expect(container.querySelectorAll(".sidebar-tools button")).toHaveLength(1)
		fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false })
		fireEvent.click(await screen.findByRole("menuitem", { name: "Account center" }))
		await waitFor(() => expect(window.location.hash).toBe("#/account"))
		expect(container.querySelector(".crumb b")?.textContent).toBe("Account center")
		expect(screen.getByRole("button", { name: "Open account" }).getAttribute("aria-current")).toBe("page")
	})

	it("shows the activities above the account entry for anyone, and nothing when there are none", async () => {
		const activity = { id: 1, title: "Drawdown review week", description: "Compare maximum drawdown and closed trades.",
			url: "https://discord.gg/JrEGprD54", translations: {} }
		stubOperations({ ...signedOut(), "app.activities.list": () => ({ available: true, activities: [activity] }) })
		const { container } = await renderApp()
		// The sidebar opens as the icon rail: a gift button, right above the account entry.
		const gift = await screen.findByRole("button", { name: "Events" })
		expect(gift.parentElement?.previousElementSibling?.tagName).toBe("NAV")
		expect(gift.parentElement?.nextElementSibling?.className).toBe("sidebar-tools")
		fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }))
		const card = container.querySelector<HTMLElement>(".sidebar > .activity-card")!
		expect(within(card).getByText("Drawdown review week")).toBeTruthy()
		expect((within(card).getByRole("link", { name: "View activity" }) as HTMLAnchorElement).href).toBe("https://discord.gg/JrEGprD54")
		expect(card.nextElementSibling?.className).toBe("sidebar-tools")
		expect(screen.queryByRole("button", { name: "Events" })).toBeNull()

		cleanup()
		window.localStorage.clear()
		const host = stubOperations({ ...signedOut(), "app.activities.list": () => ({ available: true, activities: [] }) })
		const none = await renderApp()
		await waitFor(() => expect(host.operations()).toContain("app.activities.list"))
		await screen.findByRole("button", { name: "Account menu" })
		expect(none.container.querySelector(".activity-card, .activity-gift")).toBeNull()
		expect(none.container.querySelector(".sidebar nav")?.nextElementSibling?.className).toBe("sidebar-tools")
	})

	it("holds the language, the version note and the community links in the account menu", async () => {
		stubOperations(signedOut())
		await renderApp("en", { version: "1.3.20" })
		await openAccountMenu("Account menu")
		const menu = await screen.findByRole("menu")
		const telegram = within(menu).getByRole("menuitem", { name: "Telegram" }) as HTMLAnchorElement
		const discord = within(menu).getByRole("menuitem", { name: "Discord" }) as HTMLAnchorElement
		expect(telegram.href).toBe("https://t.me/+8g9d-oCgn0wyMDI0")
		expect(discord.href).toBe("https://discord.gg/JrEGprD54")
		for (const link of [telegram, discord]) {
			expect(link.target).toBe("_blank")
			expect(link.rel).toBe("noopener noreferrer")
		}
		// Checking for updates explains where upgrades happen; it does not compare versions.
		fireEvent.click(within(menu).getByRole("menuitem", { name: /Check for updates/ }))
		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByText("V1.3.20")).toBeTruthy()
		expect(within(dialog).getByText(/Upgrade the AlgoRover plugin in your personal plugin marketplace, then start a new conversation/)).toBeTruthy()
		fireEvent.click(within(dialog).getByRole("button", { name: "Close" }))
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())

		await chooseLanguage("简体中文", "Account menu")
		expect(await screen.findByRole("button", { name: "账户菜单" })).toBeTruthy()
	})
})

describe("sign-in", () => {
	it("keeps email registration and login on the page", async () => {
		stubOperations({ ...signedOut(), "identity.login.email.request": () => ({ accepted: true }) })
		await renderApp()
		await openSignIn()
		const email = await screen.findByLabelText("Email")
		expect(email.getAttribute("placeholder")).toBe("Enter your email, e.g. name@example.com")
		await requestCode()
		expect((await screen.findByLabelText("Six-digit code")).getAttribute("placeholder")).toBe("Enter the 6-digit code from your email")
	})

	it("shows an error and keeps the email step when the code request fails", async () => {
		stubOperations({ ...signedOut(), "identity.login.email.request": () => { throw new Error("auth_service_unavailable") } })
		await renderApp()
		await openSignIn()
		await requestCode()
		expect(await screen.findByText("The login service is temporarily unavailable.")).toBeTruthy()
		expect(screen.getByLabelText("Email")).toBeTruthy()
		expect(screen.queryByLabelText("Six-digit code")).toBeNull()
	})

	it("keeps an active email-code flow and its error when a stale unauthenticated event arrives", async () => {
		stubOperations({ ...signedOut(), "identity.login.email.request": () => ({ accepted: true }),
			"identity.login.email.confirm": () => { throw new Error("invalid_email_code") } })
		await renderApp()
		await openSignIn()
		await requestCode()
		fireEvent.change(await screen.findByLabelText("Six-digit code"), { target: { value: "123456" } })
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }))
		const invalidCode = await screen.findByRole("alert")
		expect(invalidCode.textContent).toBe("The code is invalid or expired.")
		expect(screen.getByLabelText("Six-digit code").getAttribute("aria-invalid")).toBe("true")

		const staleGeneration = currentAuthGeneration()
		act(() => { advanceAuthGeneration() })
		act(() => window.dispatchEvent(new CustomEvent("algorover:auth-state", {
			detail: { state: "unauthenticated", generation: staleGeneration } })))
		expect(screen.getByLabelText("Six-digit code")).toBeTruthy()
		expect(screen.getByRole("alert").textContent).toBe("The code is invalid or expired.")
	})

	it("returns to the email step when the code confirmation reports an expired login", async () => {
		stubOperations({ ...signedOut(), "identity.login.email.request": () => ({ accepted: true }),
			"identity.login.email.confirm": () => { throw new Error("login_expired") } })
		await renderApp()
		await openSignIn()
		await requestCode()
		fireEvent.change(await screen.findByLabelText("Six-digit code"), { target: { value: "123456" } })
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }))
		expect(await screen.findByLabelText("Email")).toBeTruthy()
		expect(screen.getByText("This login expired. Start again.")).toBeTruthy()
	})

	it("keeps email available when browser sign-in cannot start", async () => {
		const host = stubOperations({ ...signedOut(), "identity.login.google.open": () => { throw new Error("google_provider_unavailable") } })
		await renderApp("zh-CN")
		await openSignIn("zh-CN")
		fireEvent.click(await screen.findByRole("button", { name: "使用 Google 继续" }))
		expect(await screen.findByText("登录服务暂时不可用。")).toBeTruthy()
		expect(screen.getByRole("button", { name: "使用邮箱继续" })).toBeTruthy()
		expect(host.operations()).toContain("identity.login.cancel")
	})

	it("disables email-code resend for 60 seconds after each successful send", async () => {
		const host = stubOperations({ ...signedOut(), "identity.login.email.request": () => ({ accepted: true }),
			"identity.login.email.resend": () => ({ accepted: true, restart_required: false }),
			"identity.login.email.confirm": () => { throw new Error("invalid_email_code") } })
		await renderApp()
		await openSignIn()
		fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "user@example.com" } })
		vi.useFakeTimers({ shouldAdvanceTime: true })
		fireEvent.click(screen.getByRole("button", { name: "Continue with email" }))
		const coolingDown = await screen.findByRole("button", { name: "Resend in 60s" })
		expect((coolingDown as HTMLButtonElement).disabled).toBe(true)
		fireEvent.click(coolingDown)
		expect(host.operations()).not.toContain("identity.login.email.resend")
		await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
		const resend = await screen.findByRole("button", { name: "Resend code" })
		expect((resend as HTMLButtonElement).disabled).toBe(false)
		fireEvent.click(resend)
		await waitFor(() => expect(host.operations().filter((operation) => operation === "identity.login.email.resend")).toHaveLength(1))
		expect(await screen.findByRole("button", { name: "Resend in 60s" })).toBeTruthy()
	})

	it("uses React validation instead of the browser email validation popup", async () => {
		const host = stubOperations(signedOut())
		await renderApp()
		await openSignIn()
		const email = await screen.findByLabelText("Email")
		expect(email.closest("form")?.noValidate).toBe(true)
		fireEvent.click(screen.getByRole("button", { name: "Continue with email" }))
		expect(screen.getByRole("alert").textContent).toBe("Enter your email address.")
		expect(email.getAttribute("aria-invalid")).toBe("true")
		fireEvent.change(email, { target: { value: "not-an-email" } })
		fireEvent.click(screen.getByRole("button", { name: "Continue with email" }))
		expect(screen.getByRole("alert").textContent).toBe("Enter a valid email address.")
		expect(host.operations()).not.toContain("identity.login.start")
	})

	it("completes Google login by polling the Host without browser tokens", async () => {
		const state = account()
		const host = stubOperations({ ...state.handlers(),
			"identity.login.google.open": () => ({ opened: true }),
			"identity.login.google.status": () => { state.signIn(); return { status: "authenticated", error: null } } })
		await renderApp()
		await openSignIn()
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByRole("button", { name: "Open account" })).toBeTruthy()
		expect(host.calls.find((call) => call.operation === "identity.login.google.open")?.args).toEqual({ login_id: LOGIN })
	})

	it("keeps waiting for Google when the Host misses a status read instead of canceling", async () => {
		const state = account()
		let reads = 0
		const host = stubOperations({ ...state.handlers(),
			"identity.login.google.open": () => ({ opened: true }),
			"identity.login.google.status": () => {
				if (++reads === 2) throw new Error("owner_temporarily_unavailable")
				if (reads < 4) return { status: "pending", error: null }
				state.signIn()
				return { status: "authenticated", error: null }
			} })
		let unreachable = true
		const base = host.fetch.getMockImplementation()!
		host.fetch.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
			if (String(input).endsWith("/operations/identity.login.google.status") && reads === 2 && unreachable) {
				unreachable = false
				throw new TypeError("offline")
			}
			return base(input, init)
		})
		await renderApp()
		await openSignIn()
		// Run the sign-in poll waits (2-15 s) at once and keep their lengths; other timers are untouched.
		const realSetTimeout = window.setTimeout.bind(window)
		const delays: number[] = []
		vi.spyOn(window, "setTimeout").mockImplementation(((handler: () => void, timeout = 0) => {
			if (timeout < 2000 || timeout > 15_000) return realSetTimeout(handler, timeout)
			delays.push(timeout)
			return realSetTimeout(handler, 0)
		}) as typeof window.setTimeout)
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByRole("button", { name: "Open account" })).toBeTruthy()
		expect(reads).toBe(4)
		expect(delays).toEqual(expect.arrayContaining([2000, 4000, 8000]))
		expect(host.operations()).not.toContain("identity.login.cancel")
		expect(screen.queryByText("The login service is temporarily unavailable.")).toBeNull()
	})

	it("says a denied Google sign-in was canceled, not that the service is down", async () => {
		const state = account()
		stubOperations({ ...state.handlers(),
			"identity.login.google.open": () => ({ opened: true }),
			"identity.login.google.status": () => ({ status: "failed", error: "google_login_failed" }) })
		await renderApp()
		await openSignIn()
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByText("Google sign-in was canceled.")).toBeTruthy()
	})

	it("starts a fresh flow after browser login fails", async () => {
		const state = account()
		let opens = 0
		const host = stubOperations({ ...state.handlers(),
			"identity.login.google.open": () => { if (++opens === 1) throw new Error("google_provider_unavailable"); return { opened: true } },
			"identity.login.google.status": () => { state.signIn(); return { status: "authenticated", error: null } } })
		await renderApp()
		await openSignIn()
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByText("The login service is temporarily unavailable.")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByRole("button", { name: "Open account" })).toBeTruthy()
		expect(host.operations().filter((operation) => operation === "identity.login.start")).toHaveLength(2)
		expect(host.operations().filter((operation) => operation === "identity.login.cancel")).toHaveLength(1)
	})

	it("reports an authentication-status failure after browser confirmation and cancels the flow", async () => {
		let checks = 0
		const host = stubOperations({ ...signedOut(),
			"identity.status.get": () => { if (++checks > 1) throw new Error("auth_service_unavailable"); return { authenticated: false, account_ref: null } },
			"identity.login.google.open": () => ({ opened: true }),
			"identity.login.google.status": () => ({ status: "authenticated", error: null }) })
		await renderApp()
		await openSignIn()
		fireEvent.click(await screen.findByRole("button", { name: "Continue with Google" }))
		expect(await screen.findByText("The login service is temporarily unavailable.")).toBeTruthy()
		expect(host.operations()).toContain("identity.login.cancel")
	})

	it("shows an unavailable state when the Host cannot be reached", async () => {
		const host = stubOperations(signedOut())
		overrideTransport(host.fetch, "identity.status.get", async () => { throw new TypeError("offline") })
		await renderApp()
		expect((await screen.findByRole("alert")).textContent).toContain("The local AlgoRover service exited unexpectedly")
		const before = host.fetch.mock.calls.length
		fireEvent.click(screen.getByRole("button", { name: "Check after reopening" }))
		await waitFor(() => expect(host.fetch.mock.calls.length).toBeGreaterThan(before))
	})

	it("returns to the login form when the sign-in service cannot complete the check", async () => {
		stubOperations({ ...signedOut(), "identity.status.get": () => { throw new Error("auth_service_unavailable") } })
		await renderApp()
		await openSignIn()
		expect(await screen.findByRole("button", { name: "Continue with email" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Retry connection" })).toBeNull()
	})

	it("keeps a protected page and the account when the Host cannot renew the session, and says so", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		let down = false
		const host = stubOperations({ ...signedIn(), "credentials.list": () => credentials,
			"identity.status.get": () => (down
				? { authenticated: false, account_ref: ACCOUNT, state: "unavailable", reason: "auth_service_unavailable" }
				: { authenticated: true, account_ref: ACCOUNT, state: "authenticated" }) })
		await renderApp()
		await screen.findByRole("button", { name: "Open account" })
		act(() => { window.location.hash = "#/credentials" })
		await screen.findByRole("heading", { name: "Exchange access" })
		down = true
		await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
		const notice = await screen.findByTestId("auth-service-notice")
		expect(notice.textContent).toContain("The login service is temporarily unavailable. You stay signed in on this page")
		// No sign-in dialog, no jump to the Marketplace: the session is not known to have ended.
		expect(screen.queryByRole("dialog")).toBeNull()
		expect(screen.getByRole("heading", { name: "Exchange access" })).toBeTruthy()
		expect(screen.getByRole("button", { name: "Open account" })).toBeTruthy()
		expect(host.operations()).not.toContain("identity.login.start")
		down = false
		fireEvent.click(within(notice).getByRole("button", { name: "Check now" }))
		await waitFor(() => expect(screen.queryByTestId("auth-service-notice")).toBeNull())
		expect(screen.getByRole("heading", { name: "Exchange access" })).toBeTruthy()
	})

	it("stops loading business data when authentication becomes unavailable", async () => {
		const host = stubOperations(signedIn())
		await renderApp()
		await waitFor(() => expect(host.operations()).toContain("backtest.result.browse"))
		const before = host.operations().filter((operation) => operation === "backtest.result.browse").length
		act(() => window.dispatchEvent(new CustomEvent("algorover:auth-state", { detail: { state: "unavailable" } })))
		expect(await screen.findByRole("alert")).toBeTruthy()
		await act(async () => { await new Promise((resolve) => window.setTimeout(resolve, 1500)) })
		expect(host.operations().filter((operation) => operation === "backtest.result.browse")).toHaveLength(before)
	})

	it("signs out only after the user confirms the Host's request", async () => {
		const logout = vi.fn(() => ({ logged_out: true }))
		stubOperations({ ...signedIn(), "identity.logout": needsConfirmation(logout) })
		await renderApp()
		await chooseSignOut()
		const declined = await screen.findByRole("alertdialog")
		// The page asks in its own words and language, not with the Host's operation title.
		expect(within(declined).getByRole("heading", { name: "Sign out?" })).toBeTruthy()
		fireEvent.click(within(declined).getByRole("button", { name: "Cancel" }))
		await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull())
		expect(logout).not.toHaveBeenCalled()
		expect(screen.getByRole("button", { name: "Open account" })).toBeTruthy()
		expect(screen.queryByText("Remote logout failed; local credentials were kept so you can retry.")).toBeNull()

		await chooseSignOut()
		fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Sign out" }))
		expect(await screen.findByRole("button", { name: "Account menu" })).toBeTruthy()
		expect(logout).toHaveBeenCalledWith({ local_only: false })
	})

	it("keeps the account signed in and explains a failed logout", async () => {
		stubOperations({ ...signedIn(), "identity.logout": needsConfirmation(() => { throw new Error("auth_service_unavailable") }) })
		await renderApp()
		await chooseSignOut()
		fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Sign out" }))
		expect((await screen.findAllByText(/Remote logout failed; local credentials were kept so you can retry\./)).length).toBeGreaterThan(0)
		expect(screen.getByRole("button", { name: "Open account" })).toBeTruthy()
	})

	it("keeps the signed-out shell after logout when an older auth check fails", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		let rejectOld!: (reason: Error) => void
		let checks = 0
		stubOperations({ ...signedIn(),
			"identity.status.get": () => ++checks === 1 ? { authenticated: true, account_ref: ACCOUNT }
				: new Promise((_resolve, reject) => { rejectOld = reject }),
			"identity.logout": needsConfirmation(() => ({ logged_out: true })) })
		await renderApp()
		await screen.findByRole("button", { name: "Open account" })
		await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
		await chooseSignOut()
		fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Sign out" }))
		expect(await screen.findByRole("button", { name: "Account menu" })).toBeTruthy()
		await act(async () => { rejectOld(new Error("auth_service_unavailable")); await Promise.resolve() })
		expect(screen.getByRole("button", { name: "Account menu" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Retry connection" })).toBeNull()
	})
})

describe("strategies and deployment", () => {
	it("ignores a stale installed-strategy response after a language switch", async () => {
		let resolveEnglish!: (value: unknown) => void
		stubOperations({ ...signedIn(), "strategy.installed.view": (args) => args.locale === "en"
			? new Promise((resolve) => { resolveEnglish = resolve })
			: { strategies: [{ name: "stable", display_name: "中文策略", summary: "中文摘要", description: null, content_locale: "zh-CN", presets: [] }] } })
		await renderApp()
		await screen.findAllByText("Marketplace")
		await chooseLanguage("简体中文")
		await waitFor(() => expect(screen.getAllByText("下载策略").length).toBeGreaterThan(0))
		await act(async () => resolveEnglish({ strategies: [{ name: "stable", display_name: "English strategy", summary: "English summary",
			description: null, content_locale: "en", presets: [] }] }))
		fireEvent.click(screen.getAllByText("下载策略")[0])
		expect(await screen.findByText("中文策略")).toBeTruthy()
		expect(screen.queryByText("English strategy")).toBeNull()
	})

	it("shows the strategy description in the workspace and the deployment modes", async () => {
		const run = { run_id: "run-1", mode: "backtest", strategy: { name: "grid_dca", preset: "default" }, configuration: { name: "default" }, metrics: {} }
		stubOperations({ ...signedIn(),
			"backtest.result.browse": () => ({ runs: [run] }),
			"strategy.installed.view": () => ({ strategies: [{ name: "grid_dca", display_name: "Grid DCA", summary: "Short summary",
				description: "Full strategy description", content_locale: "en", presets: ["default"] }] }),
			"workspace.configuration.open": () => sampleWorkspace("grid_dca", "Grid DCA"),
			"backtest.result.view": () => ({ run }),
			"credentials.list": () => credentials })
		await renderApp()
		fireEvent.click((await screen.findAllByRole("button", { name: "Downloaded strategies" }))[0])
		const card = (await screen.findByText("Grid DCA")).closest("article")
		fireEvent.click(within(card!).getByRole("button", { name: /Open strategy/ }))
		expect(await screen.findByText("Full strategy description")).toBeTruthy()
		expect(screen.queryByText("Short summary")).toBeNull()
		expect((await screen.findAllByText("Single venue only")).length).toBeGreaterThan(0)
		expect(screen.getByDisplayValue("BTCUSDT-PERP").hasAttribute("disabled")).toBe(true)
		fireEvent.click(screen.getByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		const demoOption = within(dialog).getByText("Exchange demo account. Orders are submitted to the venue’s test environment.").closest("button")!
		const liveOption = within(dialog).getByText("Production account. This can submit real orders and use real funds.").closest("button")!
		expect(demoOption.getAttribute("aria-pressed")).toBe("true")
		fireEvent.click(liveOption)
		expect(liveOption.className).toContain("active")
		expect(demoOption.className).not.toContain("active")
	})

	it("deploys live only after the Host's confirmation of the prepared deployment", async () => {
		const start = vi.fn(() => ({ instance_id: "si_1" }))
		const host = stubOperations({ ...signedIn(),
			"strategy.installed.view": () => ({ strategies: [installedSample] }),
			"workspace.configuration.open": () => sampleWorkspace(),
			"workspace.configuration.get": () => sampleWorkspace(),
			"credentials.list": () => credentials,
			"trading.instance.prepare": () => ({ command: { command_id: "cmd_prep_1", state: "applied", reason: null }, result: { prepared_ref: "prep_1" }, snapshot_seq: 1 }),
			"trading.instance.start": needsConfirmation(start) })
		await renderApp()
		await openSampleWorkspace()
		fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: "Review live deployment" }))
		expect((within(dialog).getByLabelText("I understand this will submit real orders.") as HTMLInputElement).checked).toBe(true)
		fireEvent.click(within(dialog).getByRole("button", { name: "Start live" }))

		const confirmation = await screen.findByRole("alertdialog")
		expect(start).not.toHaveBeenCalled()
		expect(within(confirmation).getByRole("heading").textContent).toMatch(/\(Live\)\?$/)
		expect(confirmation.textContent).toContain("real funds on BINANCE Live")
		fireEvent.click(within(confirmation).getByRole("button", { name: "Start Live" }))
		await waitFor(() => expect(start).toHaveBeenCalledOnce())
		expect(host.calls.find((call) => call.operation === "trading.instance.prepare")?.args).toMatchObject({
			venue: "BINANCE", mode: "live", strategy_slug: "sample", strategy_version: "1.0.0", preset: "default",
			overrides: { workspace: { configuration: "default", revision: 0, base_config_sha256: "a".repeat(64), workspace_digest: "d".repeat(64), period_days: null } } })
		expect(host.calls.find((call) => call.operation === "trading.instance.start")?.args).toMatchObject({ venue: "BINANCE", mode: "live", prepared_ref: "prep_1" })
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
		// The deployment is announced and the trading page opens where it starts.
		expect((await screen.findAllByText(/was deployed to BINANCE Live and is starting/)).length).toBeGreaterThan(0)
		await waitFor(() => expect(window.location.hash).toBe("#/live"))
	})

	it("opens the monitor on the account just deployed to, not the one remembered", async () => {
		window.localStorage.setItem("algorover.live.selectedAccount", "tak_OKX_live")
		const ready = { state: "ready", reason: null, since: "2026-11-01T00:00:00Z", actions: [] }
		const engines = ["OKX", "BINANCE"].map((venue) => ({ trading_account_key: `tak_${venue}_live`, account_ref: ACCOUNT, venue, mode: "live",
			process: "running", engine: ready, actions: [] }))
		const account = (venue: unknown) => ({ trading_account_key: `tak_${String(venue)}_live`, venue, mode: "live", seq: 1, engine: ready, exposures: [], open_intents: [],
			instances: venue !== "BINANCE" ? [] : [{ instance_id: "si_1", strategy: { slug: "sample", version: "1.0.0" }, mode: "live", desired: { state: "running" },
				actual: { ...ready, state: "pending" }, risk: { mode: "normal", reasons: [] }, instruments: ["BTCUSDT-PERP.BINANCE"], preset: "default" }] })
		stubOperations({ ...signedIn(),
			"strategy.installed.view": () => ({ strategies: [installedSample] }),
			"workspace.configuration.open": () => sampleWorkspace(),
			"workspace.configuration.get": () => sampleWorkspace(),
			"credentials.list": () => credentials,
			"trading.instance.prepare": () => ({ command: { command_id: "cmd_prep_1", state: "applied", reason: null }, result: { prepared_ref: "prep_1" }, snapshot_seq: 1 }),
			"trading.instance.start": needsConfirmation(() => ({ command: { command_id: "cmd_start_1", state: "applied", reason: null }, result: { instance_id: "si_1" },
				snapshot_seq: 2, trading_account_key: "tak_BINANCE_live" })),
			"trading.service.status": () => ({ state: "running", engines }),
			"trading.state.get": ({ venue }) => account(venue),
			"trading.events.list": () => ({ events: [] }),
			"trading.market.get": () => ({ node_running: false, positions: [], realized_pnl: [], account: { rows: [] } }),
			"trading.entitlement.refresh": () => ({}),
			"diagnostics.failure.list": () => ({ failures: [] }) })
		await renderApp()
		await openSampleWorkspace()
		fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: /^Live/ }))
		await waitFor(() => expect(dialog.textContent).toContain("Credentials ready"))
		fireEvent.click(within(dialog).getByRole("button", { name: "Review live deployment" }))
		fireEvent.click(within(dialog).getByRole("button", { name: "Start live" }))
		const confirmation = await screen.findByRole("alertdialog")
		fireEvent.click(within(confirmation).getByRole("button", { name: "Start Live" }))

		expect((await screen.findByTestId("instance-si_1", {}, { timeout: 3000 })).getAttribute("aria-current")).toBe("true")
		expect(screen.getByTestId("account-tile-tak_BINANCE_live").getAttribute("aria-selected")).toBe("true")
		expect(screen.getByTestId("account-tile-tak_OKX_live").getAttribute("aria-selected")).toBe("false")
		expect(window.localStorage.getItem("algorover.live.selectedAccount")).toBe("tak_BINANCE_live")

		// An ordinary visit afterwards opens the remembered account, without marking the deployment again.
		fireEvent.click(screen.getByTestId("account-tile-tak_OKX_live"))
		fireEvent.click(screen.getAllByRole("button", { name: "Downloaded strategies" })[0])
		await waitFor(() => expect(window.location.hash).toBe("#/strategies"))
		window.location.hash = "#/live"
		await waitFor(() => expect(screen.getByTestId("account-tile-tak_OKX_live").getAttribute("aria-selected")).toBe("true"))
	})

	it("shows a failed deployment above the open deployment dialog", async () => {
		stubOperations({ ...signedIn(),
			"strategy.installed.view": () => ({ strategies: [installedSample] }),
			"workspace.configuration.open": () => sampleWorkspace(),
			"workspace.configuration.get": () => sampleWorkspace(),
			"credentials.list": () => credentials,
			"trading.instance.prepare": () => { throw new Error("configuration_invalid") } })
		await renderApp()
		await openSampleWorkspace()
		fireEvent.click(await screen.findByRole("button", { name: "Deploy" }))
		const dialog = await screen.findByRole("dialog")
		const startDemo = within(dialog).getByRole("button", { name: "Start demo" })
		await waitFor(() => expect(startDemo.hasAttribute("disabled")).toBe(false))
		fireEvent.click(startDemo)
		const message = "The configuration is invalid. Correct it and try again."
		await waitFor(() => expect(screen.getAllByText(message).length).toBeGreaterThanOrEqual(2))
		expect(screen.getByRole("dialog")).toBe(dialog)
		const viewport = document.querySelector('[data-slot="toast-viewport"]')
		// Toasts (layer 2300) sit above dialogs (layer 1900).
		expect(viewport?.className).toContain("z-[2300]")
		expect(viewport?.parentElement).toBe(document.body)
		fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
		const notice = document.querySelector(".notice") as HTMLElement
		fireEvent.click(within(notice).getByRole("button", { name: "Dismiss" }))
		expect(document.querySelector(".notice")).toBeNull()
	})

	it("reports an invalid credentials response instead of rendering an empty exchange selector", async () => {
		stubOperations({ ...signedIn(), "credentials.list": () => ({ credentials: { venues: ["BINANCE"] } }) })
		await renderApp()
		fireEvent.click((await screen.findAllByRole("button", { name: "Credentials" }))[0])
		expect((await screen.findAllByText("Could not load credential status")).length).toBeGreaterThan(0)
	})

	it("keeps an installed card aligned with the exact Marketplace result already loaded", async () => {
		const host = stubOperations({ ...signedIn(),
			"strategy.installed.view": () => ({ strategies: [{ name: "sample", display_name: "Sample", content_locale: "en", presets: ["default"],
				marketplace: { slug: "sample", version: "1.0.0", content_sha256: "a".repeat(64) },
				publisher_backtest: { period: { start: "2025-01-01T00:00:00Z", end: "2026-01-01T00:00:00Z" },
					metrics: { annualized_return_pct: 1, max_drawdown_pct: 2, sharpe: 3 } } }] }),
			"catalog.strategy.browse": () => ({ strategies: [{ slug: "sample", version: "1.0.0", content_sha256: "a".repeat(64), name: "Sample",
				summary: "Current Marketplace summary", backtest_start: "2026-04-01T00:00:00Z", backtest_end: "2026-05-01T00:00:00Z",
				annualized_return_pct: 12, max_drawdown_pct: 4, sharpe: 5 }], total: 1, page: 1, page_size: 15 }) })
		await renderApp()
		expect(await screen.findByLabelText("Return (annualized): 12.00%")).toBeTruthy()
		const browses = host.operations().filter((operation) => operation === "catalog.strategy.browse").length
		fireEvent.click(screen.getByRole("button", { name: "Downloaded strategies" }))
		expect(await screen.findByText("Publisher backtest · 2026/04/01 – 2026/05/01")).toBeTruthy()
		expect(screen.getByLabelText("Return (annualized): 12.00%")).toBeTruthy()
		expect(screen.queryByLabelText("Return (annualized): 1.00%")).toBeNull()
		expect(host.operations().filter((operation) => operation === "catalog.strategy.browse")).toHaveLength(browses)
	})
})

describe("returning to a section", () => {
	const workspaceHost = (strategies: () => unknown[] = () => [installedSample]) => stubOperations({ ...signedIn(),
		"strategy.installed.view": () => ({ strategies: strategies() }),
		"workspace.configuration.open": () => sampleWorkspace(),
		"credentials.list": () => credentials })
	const sidebar = async (name: string) => fireEvent.click((await screen.findAllByRole("button", { name }))[0])

	it("shows the workspace the user left, and the list again when the current section is clicked", async () => {
		workspaceHost()
		await renderApp()
		await openSampleWorkspace()
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		await sidebar("Credentials")
		expect(await screen.findByRole("heading", { name: "Exchange access" })).toBeTruthy()
		await sidebar("Downloaded strategies")
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		expect(screen.queryByRole("button", { name: /Open strategy/ })).toBeNull()

		await sidebar("Downloaded strategies")
		expect(await screen.findByRole("button", { name: /Open strategy/ })).toBeTruthy()
		await sidebar("Credentials")
		await sidebar("Downloaded strategies")
		expect(await screen.findByRole("button", { name: /Open strategy/ })).toBeTruthy()
	})

	it("shows the list again after the workspace's own back link", async () => {
		workspaceHost()
		await renderApp()
		await openSampleWorkspace()
		fireEvent.click(await screen.findByRole("button", { name: "All strategies" }))
		await sidebar("Credentials")
		await sidebar("Downloaded strategies")
		expect(await screen.findByRole("button", { name: /Open strategy/ })).toBeTruthy()
	})

	it("reopens the workspace after the page is reloaded", async () => {
		workspaceHost()
		await renderApp()
		await openSampleWorkspace()
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		cleanup()
		await renderApp()
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		expect(screen.queryByRole("button", { name: /Open strategy/ })).toBeNull()
	})

	it("shows the list when the remembered strategy was removed meanwhile", async () => {
		let installed: unknown[] = [installedSample]
		workspaceHost(() => installed)
		await renderApp()
		await openSampleWorkspace()
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		cleanup()
		installed = [{ ...installedSample, name: "other", display_name: "Other strategy" }]
		await renderApp()
		expect(await screen.findByText("Other strategy")).toBeTruthy()
		expect(screen.queryByText("Selected configuration: default", { exact: false })).toBeNull()
	})

	it("opens the Marketplace on the page the user left", async () => {
		const host = stubOperations({ ...signedIn(), "credentials.list": () => credentials, "catalog.strategy.browse": (args) => {
			const second = args.page === 2
			return { strategies: [{ slug: second ? "second-page" : "first-page", version: "1.0.0", name: second ? "Second page" : "First page", summary: "Summary" }],
				total: 31, page: second ? 2 : 1, page_size: 15 }
		} })
		await renderApp()
		expect(await screen.findByText("31 strategies · Page 1 of 3")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Next" }))
		expect(await screen.findByText("Second page")).toBeTruthy()
		await sidebar("Credentials")
		expect(await screen.findByRole("heading", { name: "Exchange access" })).toBeTruthy()
		host.calls.length = 0
		await sidebar("Marketplace")
		expect(await screen.findByText("Second page")).toBeTruthy()
		expect(host.calls.filter((call) => call.operation === "catalog.strategy.browse").map((call) => call.args.page)).toEqual([2])

		await sidebar("Marketplace")
		expect(await screen.findByText("First page")).toBeTruthy()
	})

	it("keeps the Marketplace search and page when the page is reloaded", async () => {
		const host = stubOperations({ ...signedIn(), "catalog.strategy.browse": (args) => {
			const second = args.page === 2
			return { strategies: [{ slug: second ? "second-page" : "first-page", version: "1.0.0", name: second ? "Second page" : "First page", summary: "Summary" }],
				total: 31, page: second ? 2 : 1, page_size: 15 }
		} })
		await renderApp()
		expect(await screen.findByText("31 strategies · Page 1 of 3")).toBeTruthy()
		fireEvent.change(screen.getByRole("searchbox"), { target: { value: "grid" } })
		await waitFor(() => expect(host.calls.some((call) => call.operation === "catalog.strategy.browse" && call.args.query === "grid")).toBe(true))
		expect(await screen.findByText("31 strategies · Page 1 of 3")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Next" }))
		expect(await screen.findByText("Second page")).toBeTruthy()
		cleanup()
		host.calls.length = 0

		await renderApp()
		expect(await screen.findByText("Second page")).toBeTruthy()
		expect((screen.getByRole("searchbox") as HTMLInputElement).value).toBe("grid")
		// The page never asks for the first page or the unfiltered catalog on the way back.
		const requests = host.calls.filter((call) => call.operation === "catalog.strategy.browse")
		expect(requests.length).toBeGreaterThan(0)
		expect(requests.every((call) => call.args.query === "grid" && call.args.page === 2)).toBe(true)
	})

	it("forgets the positions when the user signs out", async () => {
		stubOperations({ ...signedIn(), "strategy.installed.view": () => ({ strategies: [installedSample] }),
			"workspace.configuration.open": () => sampleWorkspace(), "identity.logout": () => ({ logged_out: true }) })
		await renderApp()
		await openSampleWorkspace()
		expect(await screen.findByText("Selected configuration: default", { exact: false })).toBeTruthy()
		expect(window.sessionStorage.getItem("algorover.dashboard.viewMemory.v1")).toContain("sample")
		await chooseSignOut()
		expect(await screen.findByRole("button", { name: "Account menu" })).toBeTruthy()
		expect(window.sessionStorage.getItem("algorover.dashboard.viewMemory.v1") ?? "").not.toContain("sample")
	})
})

describe("Marketplace installs", () => {
	const catalogOf = (version = "1.0.0") => () => ({ strategies: [{ slug: "sample", version, name: "Sample", summary: "Summary" }], total: 1, page: 1, page_size: 15 })

	it("does not reload runs or strategies while the Marketplace is idle", async () => {
		const host = stubOperations(signedIn())
		await renderApp()
		await waitFor(() => expect(host.operations().filter((operation) => operation === "backtest.result.browse")).toHaveLength(1))
		const views = host.operations().filter((operation) => operation === "strategy.installed.view").length
		await act(async () => { await new Promise((resolve) => window.setTimeout(resolve, 2200)) })
		expect(host.operations().filter((operation) => operation === "backtest.result.browse")).toHaveLength(1)
		expect(host.operations().filter((operation) => operation === "strategy.installed.view")).toHaveLength(views)
	})

	it("clears the install busy state after the Host reports the session ended", async () => {
		stubOperations({ ...signedIn(), "catalog.strategy.browse": catalogOf(), "strategy.install": () => { throw new Error("auth_required") } })
		await renderApp()
		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))
		expect((await screen.findAllByText("Sign in to continue.")).length).toBeGreaterThanOrEqual(1)
		expect((screen.getByRole("button", { name: "Install strategy" }) as HTMLButtonElement).disabled).toBe(false)
	})

	it("resumes the original install after email login", async () => {
		const state = account()
		const host = stubOperations({ ...state.handlers(),
			"catalog.strategy.browse": catalogOf("2.5.3"),
			"identity.login.email.request": () => ({ accepted: true }),
			"identity.login.email.confirm": () => { state.signIn(); return { authenticated: true, account_ref: ACCOUNT } },
			"strategy.install": () => accepted("job_install"),
			"job.status.get": () => ({ job_ref: "job_install", kind: "strategy.install", state: "completed" }) })
		await renderApp()
		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))
		expect(await screen.findByText("Sign in to install Sample")).toBeTruthy()
		expect(host.operations()).not.toContain("strategy.install")
		fireEvent.change(screen.getByLabelText("Email"), { target: { value: "user@example.com" } })
		fireEvent.click(screen.getByRole("button", { name: "Continue with email" }))
		fireEvent.change(await screen.findByLabelText("Six-digit code"), { target: { value: "123456" } })
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }))
		await waitFor(() => expect(host.operations().filter((operation) => operation === "strategy.install")).toHaveLength(1))
		expect(host.calls.find((call) => call.operation === "strategy.install")?.args).toMatchObject({ strategy_slug: "sample", strategy_version: "2.5.3" })
		expect(await screen.findByText("Installed “Sample”. Open it from Strategies.")).toBeTruthy()
	})

	it("shows the latest Marketplace version as text", async () => {
		stubOperations({ ...signedIn(), "catalog.strategy.browse": catalogOf("2.5.3") })
		await renderApp()
		expect(await screen.findByText("v2.5.3")).toBeTruthy()
		expect(screen.queryByRole("combobox", { name: "Strategy version" })).toBeNull()
	})

	it("shows network and account quota usage and reset times of a failed install", async () => {
		const period = (limit: number, used: number, resets_at: string) => ({ limit, used, resets_at })
		stubOperations({ ...signedIn(), "catalog.strategy.browse": catalogOf(),
			"strategy.install": () => accepted("job_quota"),
			"job.status.get": () => ({ job_ref: "job_quota", state: "failed", failure: { code: "download_quota_exceeded", parameters: {
				retry_after: 3600,
				limiting_scopes: ["network", "live_user"],
				quotas: {
					network: { daily: period(20, 20, "2026-08-21T00:00:00Z"), monthly: period(100, 42, "2026-09-01T00:00:00Z") },
					live_user: { daily: period(20, 19, "2026-08-21T00:00:00Z"), monthly: period(100, 100, "2026-09-01T00:00:00Z") },
				} } } }) })
		await renderApp()
		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))
		const message = (await screen.findAllByText(/strategy download quota is exhausted/i))[0]
		expect(message.textContent).toContain("Source network: daily 20/20")
		expect(message.textContent).toContain("Account: daily 19/20")
		expect(message.textContent).toContain("2026-09-01T00:00:00Z UTC")
		expect(message.textContent).toContain("Retry after 3600 seconds")
	})

	it("requests fifteen-item pages and updates the catalog summary", async () => {
		const host = stubOperations({ ...signedIn(), "catalog.strategy.browse": (args) => {
			const second = args.page === 2
			return { strategies: [{ slug: second ? "second-page" : "first-page", version: "1.0.0", name: second ? "Second page" : "First page", summary: "Summary" }],
				total: 31, page: second ? 2 : 1, page_size: 15 }
		} })
		await renderApp()
		expect(await screen.findByText("31 strategies · Page 1 of 3")).toBeTruthy()
		expect(host.calls.find((call) => call.operation === "catalog.strategy.browse")?.args).toMatchObject({ page: 1, page_size: 15 })
		fireEvent.click(screen.getByRole("button", { name: "Next" }))
		expect(await screen.findByText("Second page")).toBeTruthy()
		expect(screen.getByText("31 strategies · Page 2 of 3")).toBeTruthy()
	})
})
