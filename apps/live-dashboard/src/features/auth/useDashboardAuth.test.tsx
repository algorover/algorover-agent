// @vitest-environment jsdom
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n, { initializeI18n } from "../../i18n"
import { failed, stubOperations } from "../../test/operations"
import { GoogleSignInButton } from "./GoogleSignInButton"
import { LoginGateDialog } from "./LoginGateDialog"
import { useDashboardAuth, type LoginStatus } from "./useDashboardAuth"

const LOGIN = "login-id-12345678901234567890"
const LINK = "https://api.example.test/api/auth/google/browser?ticket=t-1"

function host(open: () => unknown, status: () => unknown = () => ({ status: "pending", error: null })) {
	let authenticated = false
	const stub = stubOperations({
		"identity.status.get": () => ({ authenticated, account_ref: authenticated ? "a".repeat(64) : null }),
		"identity.profile.get": () => ({ account_ref: "a".repeat(64), display_name: "Emma", email: null, avatar_url: null }),
		"identity.login.start": () => ({ login_id: LOGIN, expires_in: 600 }),
		"identity.login.cancel": () => ({ canceled: true }),
		"identity.login.google.open": open,
		"identity.login.google.status": () => {
			const value = status() as { status: string }
			if (value.status === "authenticated") authenticated = true
			return value
		},
	})
	return stub
}

async function signedOutHook() {
	const view = renderHook(() => useDashboardAuth())
	await waitFor(() => expect(view.result.current.authState).toBe("unauthenticated"))
	return view
}

describe("Google sign-in when the Host has no browser", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals() })

	it("offers the Host's sign-in link and finishes through the same Host poll", async () => {
		let reads = 0
		const stub = host(() => ({ opened: true, status: "pending", browser_opened: false, authorization_url: LINK }),
			() => (++reads < 2 ? { status: "pending", error: null } : { status: "authenticated", error: null }))
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.openGoogleLogin()).toBe(true) })
		expect(view.result.current.googleSetup).toEqual({ state: "opening", authorizationUrl: LINK })
		expect(view.result.current.loginStatus).toEqual({ key: "auth.browserLinkWaiting" })
		render(<GoogleSignInButton busy setup={view.result.current.googleSetup} onOpen={async () => true} />)
		const link = screen.getByRole("link", { name: "Open Google sign-in in your browser" })
		expect(link.getAttribute("href")).toBe(LINK)
		expect(link.getAttribute("target")).toBe("_blank")
		expect(link.getAttribute("rel")).toBe("noopener noreferrer")
		expect(screen.getByRole("button", { name: "Copy sign-in link" })).toBeTruthy()
		expect(screen.getByRole("button", { name: "Cancel Google sign-in" })).toBeTruthy()
		await waitFor(() => expect(view.result.current.authState).toBe("authenticated"), { timeout: 5000 })
		expect(view.result.current.googleSetup).toEqual({ state: "idle" })
		expect(stub.operations()).not.toContain("identity.login.cancel")
	})

	it("keeps the unchanged path when the Host opened its own browser", async () => {
		host(() => ({ opened: true, status: "pending", browser_opened: true }))
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		expect(view.result.current.googleSetup).toEqual({ state: "opening" })
		expect(view.result.current.loginStatus).toEqual({ key: "auth.browserWaiting" })
		render(<GoogleSignInButton busy setup={view.result.current.googleSetup} onOpen={async () => true} />)
		expect(screen.queryByRole("link")).toBeNull()
		expect(screen.queryByRole("button", { name: "Copy sign-in link" })).toBeNull()
	})

	it.each(["javascript:alert(1)", "http://api.example.test/api/auth/google/browser?ticket=t", "https://user:pw@api.example.test/x", 42])(
		"refuses a sign-in link that is not a plain HTTPS address (%s) and cancels the flow", async (value) => {
			const stub = host(() => ({ opened: true, status: "pending", browser_opened: false, authorization_url: value }))
			const view = await signedOutHook()
			await act(async () => { expect(await view.result.current.openGoogleLogin()).toBe(false) })
			expect(view.result.current.googleSetup).toEqual({ state: "unavailable" })
			expect(stub.operations()).toContain("identity.login.cancel")
			expect(stub.operations()).not.toContain("identity.login.google.status")
		})
})

describe("a followed sign-in link is renewed, not reused", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals() })
	const RENEWED = "https://api.example.test/api/auth/google/browser?ticket=t-2"

	function button(view: Awaited<ReturnType<typeof signedOutHook>>) {
		const current = view.result.current
		return <GoogleSignInButton busy setup={current.googleSetup} onOpen={current.openGoogleLogin}
			onLinkOpened={current.markGoogleLinkOpened} onRenew={current.renewGoogleLink} />
	}

	it("after the link is clicked, offers a new link that the Host fetches on the same flow", async () => {
		const calls: unknown[] = []
		const stub = host((...args: unknown[]) => {
			calls.push(args[0])
			return { opened: true, status: "pending", browser_opened: false, authorization_url: calls.length === 1 ? LINK : RENEWED }
		})
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		const screenView = render(button(view))
		const link = screen.getByRole("link", { name: "Open Google sign-in in your browser" })
		link.addEventListener("click", (event) => event.preventDefault())
		await act(async () => { link.click() })
		expect(view.result.current.googleSetup).toEqual({ state: "opening", authorizationUrl: LINK, linkOpened: true })
		expect(view.result.current.loginStatus).toEqual({ key: "auth.browserLinkOpened" })
		screenView.rerender(button(view))
		expect(screen.queryByRole("link")).toBeNull()
		expect(screen.queryByRole("button", { name: "Copy sign-in link" })).toBeNull()
		expect(screen.getByRole("button", { name: "Cancel Google sign-in" })).toBeTruthy()
		await act(async () => { screen.getByRole("button", { name: "Get a new sign-in link" }).click() })
		await waitFor(() => expect(view.result.current.googleSetup).toEqual({ state: "opening", authorizationUrl: RENEWED, linkOpened: false }))
		expect(calls).toEqual([{ login_id: LOGIN }, { login_id: LOGIN, renew: true }])
		expect(view.result.current.loginStatus).toEqual({ key: "auth.browserLinkWaiting" })
		screenView.rerender(button(view))
		expect(screen.getByRole("link", { name: "Open Google sign-in in your browser" }).getAttribute("href")).toBe(RENEWED)
		expect(stub.operations().filter((name) => name === "identity.login.start")).toHaveLength(1)
		expect(stub.operations()).not.toContain("identity.login.cancel")
	})

	it("learns from the Host that the link was followed elsewhere and offers a new one", async () => {
		host(() => ({ opened: true, status: "pending", browser_opened: false, authorization_url: LINK }),
			() => ({ status: "pending", error: null, link_opened: true }))
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		await waitFor(() => expect(view.result.current.googleSetup).toEqual({ state: "opening", authorizationUrl: LINK, linkOpened: true }))
		expect(view.result.current.loginStatus).toEqual({ key: "auth.browserLinkOpened" })
		render(button(view))
		expect(screen.getByRole("button", { name: "Get a new sign-in link" })).toBeTruthy()
	})

	it("gives up the flow when the Host cannot renew the link", async () => {
		let opens = 0
		const stub = host(() => {
			if (++opens === 1) return { opened: true, status: "pending", browser_opened: false, authorization_url: LINK }
			throw new Error("LOGIN_EXPIRED")
		})
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		act(() => view.result.current.markGoogleLinkOpened())
		await act(async () => { expect(await view.result.current.renewGoogleLink()).toBe(false) })
		expect(view.result.current.googleSetup).toEqual({ state: "unavailable" })
		expect(view.result.current.loginStatus).toEqual({ key: "auth.loginMissing" })
		expect(stub.operations()).toContain("identity.login.cancel")
	})
})

describe("a session check the Marketplace cannot answer is not a sign-out", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers() })
	const ACCOUNT = "a".repeat(64)

	function session(answers: () => Record<string, unknown>) {
		return stubOperations({
			"identity.status.get": answers,
			"identity.profile.get": () => ({ account_ref: ACCOUNT, display_name: "Emma", email: null, avatar_url: null }),
		})
	}

	it("keeps the signed-in account and raises a notice, then clears it when the service answers again", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		let checks = 0
		session(() => {
			checks += 1
			if (checks === 2) return { authenticated: false, account_ref: ACCOUNT, state: "unavailable", reason: "auth_service_unavailable" }
			if (checks === 3) throw new Error("rate_limited")
			return { authenticated: true, account_ref: ACCOUNT, state: "authenticated" }
		})
		const view = renderHook(() => useDashboardAuth())
		await waitFor(() => expect(view.result.current.authState).toBe("authenticated"))
		expect(view.result.current.accountUser?.display_name).toBe("Emma")
		await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
		await waitFor(() => expect(view.result.current.authNotice).toBe("auth_service_unavailable"))
		expect(view.result.current.authState).toBe("authenticated")
		expect(view.result.current.accountUser?.display_name).toBe("Emma")
		// A failed status read while signed in is reported the same way, and checks run sooner meanwhile.
		await act(async () => { await vi.advanceTimersByTimeAsync(15_000) })
		await waitFor(() => expect(view.result.current.authNotice).toBe("rate_limited"))
		expect(view.result.current.authState).toBe("authenticated")
		await act(async () => { await view.result.current.recheck() })
		expect(view.result.current.authNotice).toBeNull()
		expect(view.result.current.authState).toBe("authenticated")
		expect(view.result.current.accountUser?.display_name).toBe("Emma")
	})

	it("shows the retryable unavailable screen when the page opens during the outage, and signs in once it ends", async () => {
		let down = true
		session(() => (down
			? { authenticated: false, account_ref: ACCOUNT, state: "unavailable", reason: "auth_service_unavailable" }
			: { authenticated: true, account_ref: ACCOUNT, state: "authenticated" }))
		const view = renderHook(() => useDashboardAuth())
		await waitFor(() => expect(view.result.current.authState).toBe("unavailable"))
		expect(view.result.current.unavailableKind).toBe("auth")
		expect(view.result.current.authNotice).toBe("auth_service_unavailable")
		down = false
		await act(async () => { await view.result.current.retry() })
		expect(view.result.current.authState).toBe("authenticated")
		expect(view.result.current.authNotice).toBeNull()
	})

	it("still signs out on a confirmed unauthenticated answer", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		let checks = 0
		session(() => (++checks === 1
			? { authenticated: true, account_ref: ACCOUNT, state: "authenticated" }
			: { authenticated: false, account_ref: null, state: "unauthenticated" }))
		const view = renderHook(() => useDashboardAuth())
		await waitFor(() => expect(view.result.current.authState).toBe("authenticated"))
		await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
		await waitFor(() => expect(view.result.current.authState).toBe("unauthenticated"))
		expect(view.result.current.accountUser).toBeNull()
		expect(view.result.current.authNotice).toBeNull()
	})
})

describe("the sign-in link copy button", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals() })

	it("puts the link on the clipboard without opening it, and confirms", async () => {
		const writeText = vi.fn(async () => undefined)
		vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } })
		render(<GoogleSignInButton busy setup={{ state: "opening", authorizationUrl: LINK }} onOpen={async () => true} />)
		await act(async () => { screen.getByRole("button", { name: "Copy sign-in link" }).click() })
		expect(writeText).toHaveBeenCalledWith(LINK)
		await waitFor(() => expect(screen.getByRole("button", { name: "Link copied" })).toBeTruthy())
		expect(screen.getByRole("link", { name: "Open Google sign-in in your browser" }).getAttribute("href")).toBe(LINK)
	})
})

describe("the sign-in status line follows the page language", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(async () => { cleanup(); vi.unstubAllGlobals(); await i18n.changeLanguage("en") })

	function dialog(status: LoginStatus, setup: { state: "idle" | "opening" | "unavailable"; authorizationUrl?: string }) {
		return (
			<LoginGateDialog open title="t" description="d" authState="unauthenticated" step="email" busy={setup.state === "opening"}
				status={status} emailCodeError="" resendSeconds={0} googleSetup={setup} onOpenChange={() => undefined}
				referralNotice={null} onReferralEdit={() => undefined}
				onEmail={async () => true} onCode={async () => true} onCodeEdit={() => undefined} onResend={async () => true}
				onGoogleOpen={async () => true} onChangeEmail={async () => undefined} />
		)
	}

	it("re-translates the waiting hint, the link and the buttons when the language changes", async () => {
		host(() => ({ opened: true, status: "pending", browser_opened: false, authorization_url: LINK }))
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		const screenView = render(dialog(view.result.current.loginStatus, view.result.current.googleSetup))
		expect(screen.getByRole("status").textContent).toContain("No browser could be opened on the machine running AlgoRover")
		await act(async () => { await i18n.changeLanguage("zh-CN") })
		screenView.rerender(dialog(view.result.current.loginStatus, view.result.current.googleSetup))
		expect(screen.getByRole("status").textContent).toContain("运行 AlgoRover 的机器上无法打开浏览器")
		expect(screen.getByRole("status").textContent).toContain("“在浏览器中打开 Google 登录”")
		expect(screen.getByRole("link", { name: "在浏览器中打开 Google 登录" }).getAttribute("href")).toBe(LINK)
		expect(screen.getByRole("button", { name: "取消 Google 登录" })).toBeTruthy()
	})

	it("shows the expiry in whichever language the page has, before or after the switch", async () => {
		host(() => ({ opened: true, status: "pending", browser_opened: false, authorization_url: LINK }),
			() => ({ status: "expired", error: "LOGIN_EXPIRED" }))
		const view = await signedOutHook()
		await act(async () => { await view.result.current.openGoogleLogin() })
		await waitFor(() => expect(view.result.current.loginStatus).toEqual({ key: "auth.loginMissing" }))
		expect(view.result.current.googleSetup).toEqual({ state: "unavailable" })
		const screenView = render(dialog(view.result.current.loginStatus, view.result.current.googleSetup))
		expect(screen.getByRole("status").textContent).toBe("This login expired. Start again.")
		expect(screen.queryByRole("link")).toBeNull()
		await act(async () => { await i18n.changeLanguage("zh-CN") })
		screenView.rerender(dialog(view.result.current.loginStatus, view.result.current.googleSetup))
		expect(screen.getByRole("status").textContent).toBe("登录进度已不存在，请重新登录。")
		expect(screen.getByRole("button", { name: "使用 Google 继续" })).toBeTruthy()
		await act(async () => { await i18n.changeLanguage("en") })
		screenView.rerender(dialog(view.result.current.loginStatus, view.result.current.googleSetup))
		expect(screen.getByRole("status").textContent).toBe("This login expired. Start again.")
	})
})

describe("the invite code of the sign-in form", () => {
	beforeAll(async () => { await initializeI18n("zh-TW") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals() })

	function referralHost(bind: (args: Record<string, unknown>) => unknown = () => ({ accepted: true })) {
		return stubOperations({
			"identity.status.get": () => ({ authenticated: false, account_ref: null }),
			"identity.login.start": () => ({ login_id: LOGIN, expires_in: 600 }),
			"identity.login.cancel": () => ({ canceled: true }),
			"identity.login.referral.set": bind,
			"identity.login.email.request": () => ({ accepted: true }),
			"identity.login.google.open": () => ({ opened: true, status: "pending", browser_opened: true }),
			"identity.login.google.status": () => ({ status: "pending", error: null }),
		})
	}
	const referralCalls = (stub: ReturnType<typeof stubOperations>) =>
		stub.calls.filter((call) => call.operation === "identity.login.referral.set").map((call) => call.args)

	it("is bound to the flow in the page language before the email code is requested", async () => {
		const stub = referralHost()
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", " AR-7K3M-9QX2 ")).toBe(true) })
		expect(referralCalls(stub)).toEqual([{ login_id: LOGIN, referral_code: "AR-7K3M-9QX2", locale: "zh-TW" }])
		const order = stub.operations().filter((operation) => operation.startsWith("identity.login."))
		expect(order).toEqual(["identity.login.start", "identity.login.referral.set", "identity.login.email.request"])
		expect(view.result.current.referralNotice).toBeNull()
		expect(view.result.current.emailStep).toBe("code")
	})

	it("asks nothing when the field is empty, and nothing again for a code already bound", async () => {
		const stub = referralHost()
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "  ")).toBe(true) })
		expect(referralCalls(stub)).toEqual([])
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2") })
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2") })
		// A step without the field (Google from the code step) leaves the flow's code alone.
		await act(async () => { await view.result.current.openGoogleLogin() })
		expect(referralCalls(stub)).toHaveLength(1)
	})

	it("stops at a code the Server does not know until it is fixed or cleared", async () => {
		const stub = referralHost((args) => (args.referral_code === "AR-0000-0000" ? failed("referral_code_invalid") : { accepted: true }))
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "AR-0000-0000")).toBe(false) })
		expect(view.result.current.referralNotice).toBe("invalid")
		expect(view.result.current.loginBusy).toBe(false)
		expect(view.result.current.emailStep).toBe("email")
		expect(stub.operations()).not.toContain("identity.login.email.request")
		act(() => view.result.current.clearReferralNotice())
		// Cleared: nothing was bound, so the sign-in goes on without asking again.
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "")).toBe(true) })
		expect(referralCalls(stub)).toHaveLength(1)
		expect(view.result.current.referralNotice).toBeNull()
	})

	it.each([
		["referral_unavailable", "unavailable"],
		["rate_limited", "skipped"],
		["auth_service_unavailable", "skipped"],
	] as const)("signs in without a code when binding fails as %s", async (code, notice) => {
		const stub = referralHost(() => failed(code))
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2")).toBe(true) })
		expect(view.result.current.referralNotice).toBe(notice)
		expect(view.result.current.emailStep).toBe("code")
		expect(stub.operations()).toContain("identity.login.email.request")
	})

	it("binds again after an edit and clears a bound code the user removed", async () => {
		const stub = referralHost()
		const view = await signedOutHook()
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2") })
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "AR-4T8W-2HNB") })
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "") })
		expect(referralCalls(stub).map((args) => args.referral_code)).toEqual(["AR-7K3M-9QX2", "AR-4T8W-2HNB", ""])
	})

	it("does not go on with a removed code the Server still holds", async () => {
		let answers = 0
		const stub = referralHost(() => (++answers === 1 ? { accepted: true } : failed("auth_service_unavailable")))
		const view = await signedOutHook()
		await act(async () => { await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2") })
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "")).toBe(false) })
		expect(stub.operations().filter((operation) => operation === "identity.login.email.request")).toHaveLength(1)
		expect(view.result.current.loginStatus).not.toBeNull()
	})

	it("is bound before Google sign-in opens, and an unknown code keeps Google closed", async () => {
		const stub = referralHost((args) => (args.referral_code === "AR-0000-0000" ? failed("referral_code_invalid") : { accepted: true }))
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.openGoogleLogin("AR-0000-0000")).toBe(false) })
		expect(view.result.current.referralNotice).toBe("invalid")
		expect(view.result.current.loginBusy).toBe(false)
		expect(view.result.current.loginStatus).toBeNull()
		expect(stub.operations()).not.toContain("identity.login.google.open")
		await act(async () => { expect(await view.result.current.openGoogleLogin("AR-7K3M-9QX2")).toBe(true) })
		const order = stub.operations().filter((operation) => /referral|google\.open/.test(operation))
		expect(order).toEqual(["identity.login.referral.set", "identity.login.referral.set", "identity.login.google.open"])
		expect(view.result.current.googleSetup).toEqual({ state: "opening" })
	})

	it("starts a new flow, with no code bound, after the flow expired", async () => {
		let expired = true
		const stub = referralHost(() => (expired ? failed("login_expired") : { accepted: true }))
		const view = await signedOutHook()
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2")).toBe(false) })
		expect(view.result.current.referralNotice).toBeNull()
		expect(stub.operations()).toContain("identity.login.cancel")
		expired = false
		await act(async () => { expect(await view.result.current.requestEmailCode("new@example.test", "AR-7K3M-9QX2")).toBe(true) })
		expect(stub.operations().filter((operation) => operation === "identity.login.start")).toHaveLength(2)
	})
})
