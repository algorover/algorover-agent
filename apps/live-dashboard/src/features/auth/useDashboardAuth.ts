import { useCallback, useEffect, useRef, useState } from "react"
import i18n, { normalizeSupportedLocale } from "../../i18n"
import { tr } from "../../api/client"
import { advanceAuthGeneration, callOperation, currentAuthGeneration, HOST_UNREACHABLE, OperationCancelled, OperationError } from "../../api/operations"
import { behaviorErrorCode, behaviorTag } from "../../api/behaviorTag"
import type { AccountUser, AuthState } from "../../model/types"
import { claimViewMemory, clearViewMemory } from "../../app/viewMemory"

type EmailStep = "email" | "code"
/** ``authorizationUrl``: the Host had no browser to open (a VPS behind an SSH tunnel), so this page offers the sign-in link.
 * ``linkOpened``: that one-use link was followed (clicked here, or the Marketplace saw it), so only a fresh one can be opened. */
export type GoogleSetup = { state: "idle" | "opening" | "unavailable"; authorizationUrl?: string; linkOpened?: boolean }
/** ``auth``: the Marketplace could not answer the token renewal; the saved session is kept and checked again. */
export type UnavailableKind = "api" | "service" | "auth"
/** A sign-in status line as the text key it is shown by: translated where it is rendered, so a language switch updates it. */
export type LoginStatus = { key: string; params?: Record<string, unknown> } | null
/**
 * What the sign-in form says under its invite code field: ``invalid`` stops the step until the code is
 * fixed or cleared; ``unavailable`` (no invite programme) and ``skipped`` (the code could not be
 * checked) let the sign-in go on without a code.
 */
export type ReferralNotice = "invalid" | "unavailable" | "skipped"
type IdentityStatus = { authenticated?: unknown; account_ref?: unknown; state?: unknown; reason?: unknown }
type Profile = { display_name?: string | null; email?: string | null; avatar_url?: string | null }

const EMAIL_RESEND_COOLDOWN_SECONDS = 60

function failureCode(error: unknown): string {
	const code = error instanceof OperationError ? error.code.toUpperCase() : error instanceof Error ? error.message.toUpperCase() : ""
	// The product reports the protocol failure as auth_protocol_error (also as a Google status).
	return code === "AUTH_PROTOCOL_ERROR" ? "PROTOCOL_ERROR" : code
}

function signInLink(value: unknown): string {
	if (typeof value !== "string") throw new Error("PROTOCOL_ERROR")
	let url: URL
	try {
		url = new URL(value)
	} catch {
		throw new Error("PROTOCOL_ERROR")
	}
	if (url.protocol !== "https:" || url.username || url.password) throw new Error("PROTOCOL_ERROR")
	return url.href
}

export function loginStatusText(status: LoginStatus): string {
	return status ? tr(status.key, status.params) : ""
}

function authStatus(error: unknown, fallback: string): LoginStatus {
	const code = failureCode(error)
	if (code === "SERVER_UPDATE_REQUIRED") return { key: "auth.serverUpdateRequired" }
	if (code === "RATE_LIMITED") return { key: "auth.rateLimited" }
	if (code === "LOGIN_EXPIRED" || code === "AUTH_REQUIRED") return { key: "auth.loginMissing" }
	if (code === "PROTOCOL_ERROR") return { key: "auth.protocolError" }
	if (code === "CREDENTIAL_STORE_ERROR") return { key: "auth.credentialStoreFailed" }
	if (code === "BROWSER_OPEN_FAILED") return { key: "auth.browserOpenFailed" }
	if (code === "GOOGLE_LOGIN_FAILED") return { key: "auth.googleDenied" }
	if (code === "GOOGLE_NOT_CONFIGURED") return { key: "auth.googleNotConfigured" }
	if (code === "AUTH_SERVICE_UNAVAILABLE" || code === "GOOGLE_PROVIDER_UNAVAILABLE") return { key: "auth.serviceUnavailable" }
	if (code === "GOOGLE_CREDENTIAL_INVALID") return { key: "auth.googleExpired" }
	const httpStatus = /^HTTP_(\d{3})$/.exec(code)
	if (httpStatus) return httpStatus[1].startsWith("5") ? { key: "auth.serviceUnavailable" } : { key: "auth.unexpectedHttpStatus", params: { status: httpStatus[1] } }
	// Other sign-in codes with their own text (login_not_ready, account_switch_requires_logout, ...).
	if (code && i18n.exists(`errors.codes.${code.toLowerCase()}`)) return { key: `errors.codes.${code.toLowerCase()}` }
	return { key: fallback }
}

function statusReadMissed(error: unknown): boolean {
	if (error instanceof Error && error.message === "LOCAL_SERVICE_DISCONNECTED") return true
	return error instanceof OperationError && [HOST_UNREACHABLE, "owner_temporarily_unavailable"].includes(error.code)
}

export function useDashboardAuth() {
	const [authState, setAuthState] = useState<AuthState>("checking")
	const [emailStep, setEmailStep] = useState<EmailStep>("email")
	const [loginStatus, setLoginStatus] = useState<LoginStatus>(null)
	const [emailCodeError, setEmailCodeError] = useState("")
	const [loginBusy, setLoginBusy] = useState(false)
	const [resendSeconds, setResendSeconds] = useState(0)
	const [googleSetup, setGoogleSetup] = useState<GoogleSetup>({ state: "idle" })
	const [accountUser, setAccountUser] = useState<AccountUser | null>(null)
	const [unavailableKind, setUnavailableKind] = useState<UnavailableKind>("api")
	/** While signed in: the failure code of a status check the Marketplace could not answer (shown as a notice, not a sign-out). */
	const [authNotice, setAuthNotice] = useState<string | null>(null)
	const authStateRef = useRef<AuthState>("checking")
	authStateRef.current = authState
	const resendDeadline = useRef(0)
	const loginBusyRef = useRef(false)
	const loginId = useRef<string | null>(null)
	const authStatusGeneration = useRef(0)
	const flowGeneration = useRef(0)
	const flowPromise = useRef<Promise<{ id: string; expiresIn: number }> | null>(null)
	const renewing = useRef(false)
	const [referralNotice, setReferralNotice] = useState<ReferralNotice | null>(null)
	// The invite code the Server holds for a flow; a new flow starts without one.
	const boundReferral = useRef<{ id: string; code: string } | null>(null)

	const startResendCooldown = useCallback(() => {
		resendDeadline.current = Date.now() + EMAIL_RESEND_COOLDOWN_SECONDS * 1000
		setResendSeconds(EMAIL_RESEND_COOLDOWN_SECONDS)
	}, [])

	const clearResendCooldown = useCallback(() => {
		resendDeadline.current = 0
		setResendSeconds(0)
	}, [])

	useEffect(() => {
		if (resendSeconds <= 0) return
		const update = () => setResendSeconds(Math.max(0, Math.ceil((resendDeadline.current - Date.now()) / 1000)))
		const timer = window.setInterval(update, 1000)
		return () => window.clearInterval(timer)
	}, [resendSeconds])

	const cancelFlow = useCallback(async (id: string | null) => {
		if (!id) return
		try {
			await callOperation("identity.login.cancel", { login_id: id })
		} catch {
			/* Remote deadlines clean up expired or unreachable flows. */
		}
	}, [])

	const cancelCurrentFlow = useCallback(async () => {
		flowGeneration.current += 1
		const pending = flowPromise.current
		const id = loginId.current ?? (pending ? ((await pending.catch(() => null))?.id ?? null) : null)
		loginId.current = null
		flowPromise.current = null
		setGoogleSetup({ state: "idle" })
		await cancelFlow(id)
	}, [cancelFlow])

	const refreshAuthStatus = useCallback(async () => {
		const generation = authStatusGeneration.current
		let status: IdentityStatus
		let profile: Profile = {}
		try {
			status = await callOperation<IdentityStatus>("identity.status.get")
			if (status.authenticated === true) profile = await callOperation<Profile>("identity.profile.get").catch(() => ({}))
		} catch (error) {
			if (generation !== authStatusGeneration.current) return null
			if (error instanceof OperationError && error.code !== HOST_UNREACHABLE) throw error
			throw new Error("LOCAL_SERVICE_DISCONNECTED")
		}
		if (generation !== authStatusGeneration.current) return null
		if (typeof status.authenticated !== "boolean") throw new Error("PROTOCOL_ERROR")
		if (status.state === "unavailable") {
			// The Host could not renew the token (Marketplace down, 5xx, rate limit): the session is
			// neither confirmed nor ended. Keep the account and the page; the check runs again soon.
			const reason = typeof status.reason === "string" && status.reason ? status.reason : "auth_service_unavailable"
			setAuthNotice(reason)
			if (authStateRef.current === "authenticated") return true
			setUnavailableKind("auth")
			setAuthState("unavailable")
			setAccountUser(null)
			return null
		}
		setAuthNotice(null)
		// Before the account's pages mount: they open where this account left them, not where another one did.
		if (status.authenticated && typeof status.account_ref === "string") claimViewMemory(status.account_ref)
		setAuthState(status.authenticated ? "authenticated" : "unauthenticated")
		setAccountUser(status.authenticated && typeof status.account_ref === "string" ? {
			id: status.account_ref,
			display_name: profile.display_name ?? undefined,
			email: profile.email ?? undefined,
			avatar_url: profile.avatar_url ?? null,
		} : null)
		return status.authenticated
	}, [])

	const handleAuthCheckFailure = useCallback((error: unknown) => {
		const disconnected = error instanceof Error && error.message === "LOCAL_SERVICE_DISCONNECTED"
		if (!disconnected && authStateRef.current === "authenticated") {
			// A failed status read is not a sign-out: keep the account and the page, say so, check again.
			setAuthNotice(error instanceof OperationError ? error.code : "auth_service_unavailable")
			return
		}
		setUnavailableKind(disconnected ? "service" : "api")
		setAuthState(disconnected ? "unavailable" : "unauthenticated")
		setAccountUser(null)
	}, [])

	useEffect(() => {
		let cancelled = false
		let timer: number | undefined
		const check = async (delay = 1000) => {
			try {
				await refreshAuthStatus()
			} catch (error) {
				if (cancelled) return
				handleAuthCheckFailure(error)
				timer = window.setTimeout(() => void check(Math.min(delay * 2, 30_000)), delay)
			}
		}
		void check()
		return () => {
			cancelled = true
			if (timer !== undefined) window.clearTimeout(timer)
		}
	}, [handleAuthCheckFailure, refreshAuthStatus])

	useEffect(() => {
		if (authState !== "unauthenticated" || googleSetup.state === "opening") return
		let active = false
		const check = () => {
			if (active || document.hidden) return
			active = true
			void refreshAuthStatus().catch(handleAuthCheckFailure).finally(() => { active = false })
		}
		const timer = window.setInterval(check, 5000)
		window.addEventListener("focus", check)
		return () => { window.clearInterval(timer); window.removeEventListener("focus", check) }
	}, [authState, googleSetup.state, refreshAuthStatus, handleAuthCheckFailure])

	useEffect(() => {
		if (authState !== "authenticated") return
		// Sooner while the last check could not be answered, so the notice clears as soon as the service is back.
		const timer = window.setInterval(() => {
			void refreshAuthStatus().catch(handleAuthCheckFailure)
		}, authNotice ? 15_000 : 60_000)
		return () => window.clearInterval(timer)
	}, [authNotice, authState, handleAuthCheckFailure, refreshAuthStatus])

	useEffect(() => {
		const receiveAuthState = (event: Event) => {
			const detail = (event as CustomEvent<{ state?: AuthState; generation?: number }>).detail
			if (typeof detail?.generation === "number" && detail.generation !== currentAuthGeneration()) return
			if (detail?.state === "unauthenticated" || detail?.state === "unavailable") {
				authStatusGeneration.current += 1
				flowGeneration.current += 1
				loginId.current = null
				flowPromise.current = null
				setGoogleSetup({ state: "idle" })
				setAuthState(detail.state)
				setAuthNotice(null)
				setAccountUser(null)
				setEmailStep("email")
				setEmailCodeError("")
				setReferralNotice(null)
				if (detail.state === "unavailable") setUnavailableKind("api")
				clearResendCooldown()
				loginBusyRef.current = false
				setLoginBusy(false)
			}
		}
		window.addEventListener("algorover:auth-state", receiveAuthState)
		return () => window.removeEventListener("algorover:auth-state", receiveAuthState)
	}, [clearResendCooldown])

	const ensureFlow = useCallback(async () => {
		if (loginId.current) return { id: loginId.current, expiresIn: 600 }
		if (flowPromise.current) return flowPromise.current
		advanceAuthGeneration()
		const pending = (async () => {
			const started = await callOperation<{ login_id?: unknown; expires_in?: unknown }>("identity.login.start")
			if (typeof started.login_id !== "string" || typeof started.expires_in !== "number" || started.expires_in <= 0) {
				throw new Error("PROTOCOL_ERROR")
			}
			loginId.current = started.login_id
			return { id: started.login_id, expiresIn: started.expires_in }
		})()
		flowPromise.current = pending
		try {
			return await pending
		} finally {
			if (flowPromise.current === pending) flowPromise.current = null
		}
	}, [])

	const bindReferral = async (id: string, value: string | undefined) => {
		if (value === undefined) return true
		const wanted = value.trim()
		const bound = boundReferral.current?.id === id ? boundReferral.current.code : ""
		if (wanted === bound) return true
		try {
			await callOperation("identity.login.referral.set", {
				login_id: id, referral_code: wanted, locale: normalizeSupportedLocale(i18n.language) ?? "en" })
			boundReferral.current = { id, code: wanted }
			setReferralNotice(null)
			return true
		} catch (error) {
			const code = failureCode(error)
			if (code === "REFERRAL_CODE_INVALID") {
				setReferralNotice("invalid")
				return false
			}
			if (code === "REFERRAL_UNAVAILABLE") {
				boundReferral.current = null
				setReferralNotice(wanted ? "unavailable" : null)
				return true
			}
			// A closed flow fails the step itself; and while the Server still holds an earlier code,
			// going on would apply a code the form no longer shows.
			if (code === "LOGIN_EXPIRED" || code === "AUTH_REQUIRED" || bound) throw error
			setReferralNotice("skipped")
			return true
		}
	}

	const openGoogleLogin = async (referral?: string) => {
		if (googleSetup.state === "opening") {
			await cancelCurrentFlow()
			loginBusyRef.current = false
			setLoginBusy(false)
			setLoginStatus({ key: "auth.googleCanceled" })
			return false
		}
		if (loginBusyRef.current) return false
		loginBusyRef.current = true
		setLoginBusy(true)
		setLoginStatus({ key: "auth.opening" })
		const generation = flowGeneration.current
		try {
			const { id } = await ensureFlow()
			if (!(await bindReferral(id, referral))) {
				loginBusyRef.current = false
				setLoginBusy(false)
				setLoginStatus(null)
				return false
			}
			const result = await callOperation<{ opened?: unknown; browser_opened?: unknown; authorization_url?: unknown }>(
				"identity.login.google.open", { login_id: id })
			if (generation !== flowGeneration.current) return false
			if (result.opened !== true) throw new Error("BROWSER_OPEN_FAILED")
			if (result.browser_opened === false) {
				// The Host keeps polling either way; the person opens the link in this browser.
				setGoogleSetup({ state: "opening", authorizationUrl: signInLink(result.authorization_url) })
				setLoginStatus({ key: "auth.browserLinkWaiting" })
				return true
			}
			setGoogleSetup({ state: "opening" })
			setLoginStatus({ key: "auth.browserWaiting" })
			return true
		} catch (error) {
			if (generation !== flowGeneration.current) return false
			await cancelCurrentFlow()
			setGoogleSetup({ state: "unavailable" })
			setLoginStatus(authStatus(error, "auth.startFailed"))
			loginBusyRef.current = false
			setLoginBusy(false)
			return false
		}
	}

	const markGoogleLinkOpened = useCallback(() => {
		setGoogleSetup((setup) => (setup.state === "opening" && setup.authorizationUrl && !setup.linkOpened ? { ...setup, linkOpened: true } : setup))
		setLoginStatus((status) => (status?.key === "auth.browserLinkWaiting" ? { key: "auth.browserLinkOpened" } : status))
	}, [])

	const renewGoogleLink = async () => {
		if (googleSetup.state !== "opening" || !googleSetup.authorizationUrl || !loginId.current || renewing.current) return false
		renewing.current = true
		const generation = flowGeneration.current
		try {
			const result = await callOperation<{ opened?: unknown; browser_opened?: unknown; authorization_url?: unknown }>(
				"identity.login.google.open", { login_id: loginId.current, renew: true })
			if (generation !== flowGeneration.current) return false
			if (result.opened !== true || result.browser_opened !== false) throw new Error("PROTOCOL_ERROR")
			setGoogleSetup({ state: "opening", authorizationUrl: signInLink(result.authorization_url), linkOpened: false })
			setLoginStatus({ key: "auth.browserLinkWaiting" })
			return true
		} catch (error) {
			if (generation !== flowGeneration.current) return false
			await cancelCurrentFlow()
			setGoogleSetup({ state: "unavailable" })
			setLoginStatus(authStatus(error, "auth.startFailed"))
			loginBusyRef.current = false
			setLoginBusy(false)
			return false
		} finally {
			renewing.current = false
		}
	}

	useEffect(() => {
		if (googleSetup.state !== "opening" || !loginId.current) return
		const id = loginId.current
		const generation = flowGeneration.current
		let stopped = false
		let timer: number | undefined
		let misses = 0
		const started = Date.now()
		const check = async () => {
			try {
				if (Date.now() - started > 10 * 60_000) throw new Error("LOGIN_EXPIRED")
				const result = await callOperation<{ status?: string; error?: string | null; link_opened?: unknown }>("identity.login.google.status", { login_id: id })
				if (stopped || generation !== flowGeneration.current) return
				misses = 0
				if (result.status === "authenticated") {
					if (await refreshAuthStatus() !== true) throw new Error("AUTH_REQUIRED")
					if (stopped || generation !== flowGeneration.current) return
					advanceAuthGeneration()
					loginId.current = null
					flowGeneration.current += 1
					setGoogleSetup({ state: "idle" })
					setLoginStatus(null)
					setReferralNotice(null)
					loginBusyRef.current = false
					setLoginBusy(false)
					behaviorTag({ event: "login_success", payload: { method: "google", stage: "browser_complete" } })
					return
				}
				if (result.status !== "pending") throw new Error(result.error ? result.error.toUpperCase() : "LOGIN_EXPIRED")
				if (result.link_opened === true) markGoogleLinkOpened()
				timer = window.setTimeout(() => void check(), 2000)
			} catch (error) {
				if (stopped || generation !== flowGeneration.current) return
				// The Host keeps polling the Marketplace on its own: a missed status read only
				// delays this page, so it must not cancel a sign-in the user may be finishing.
				if (statusReadMissed(error) && Date.now() - started <= 10 * 60_000) {
					misses += 1
					timer = window.setTimeout(() => void check(), Math.min(2000 * 2 ** misses, 15_000))
					return
				}
				await cancelCurrentFlow()
				setGoogleSetup({ state: "unavailable" })
				setLoginStatus(authStatus(error, "auth.startFailed"))
				loginBusyRef.current = false
				setLoginBusy(false)
			}
		}
		void check()
		return () => { stopped = true; if (timer !== undefined) window.clearTimeout(timer) }
	}, [googleSetup.state, refreshAuthStatus, cancelCurrentFlow, markGoogleLinkOpened])

	const requestEmailCode = async (email: string, referral?: string) => {
		if (loginBusyRef.current) return false
		loginBusyRef.current = true
		setLoginBusy(true)
		setLoginStatus(null)
		setEmailCodeError("")
		try {
			const { id } = await ensureFlow()
			if (!(await bindReferral(id, referral))) return false
			const result = await callOperation<{ accepted?: boolean }>("identity.login.email.request", { login_id: id, email })
			if (result.accepted !== true) throw new Error("AUTH_SERVICE_UNAVAILABLE")
			setEmailStep("code")
			setLoginStatus({ key: "auth.codeSent" })
			startResendCooldown()
			return true
		} catch (error) {
			// A closed flow cannot be used again: the next attempt starts a new one.
			if (["LOGIN_EXPIRED", "AUTH_REQUIRED"].includes(failureCode(error))) await cancelCurrentFlow()
			setLoginStatus(authStatus(error, "auth.startFailed"))
			behaviorTag({
				event: "login_failure",
				payload: { method: "email", stage: "request_code", error_code: behaviorErrorCode(error) },
			})
			return false
		} finally {
			loginBusyRef.current = false
			setLoginBusy(false)
		}
	}

	const confirmEmailCode = async (code: string) => {
		if (loginBusyRef.current || !loginId.current) return false
		loginBusyRef.current = true
		setLoginBusy(true)
		setLoginStatus(null)
		setEmailCodeError("")
		try {
			await callOperation("identity.login.email.confirm", { login_id: loginId.current, code })
			const authenticated = await refreshAuthStatus()
			if (authenticated) {
				advanceAuthGeneration()
				flowGeneration.current += 1
				loginId.current = null
				setGoogleSetup({ state: "idle" })
				clearResendCooldown()
				setReferralNotice(null)
				behaviorTag({ event: "login_success", payload: { method: "email", stage: "confirm_code" } })
			}
			if (!authenticated)
				behaviorTag({
					event: "login_failure",
					payload: { method: "email", stage: "confirm_code", error_code: "AUTH_REQUIRED" },
				})
			return authenticated === true
		} catch (error) {
			const failure = failureCode(error)
			if (failure === "LOGIN_EXPIRED" || failure === "AUTH_REQUIRED") {
				await cancelCurrentFlow()
				clearResendCooldown()
				setEmailStep("email")
				setLoginStatus({ key: "auth.loginMissing" })
			} else if (failure === "INVALID_EMAIL_CODE") {
				setEmailCodeError(tr("auth.invalidCode"))
			} else {
				setLoginStatus(authStatus(error, "auth.startFailed"))
			}
			behaviorTag({
				event: "login_failure",
				payload: { method: "email", stage: "confirm_code", error_code: behaviorErrorCode(error) },
			})
			return false
		} finally {
			loginBusyRef.current = false
			setLoginBusy(false)
		}
	}

	const resendEmailCode = async () => {
		if (loginBusyRef.current || resendSeconds > 0 || !loginId.current) return false
		loginBusyRef.current = true
		setLoginBusy(true)
		setEmailCodeError("")
		try {
			const result = await callOperation<{ accepted?: boolean; restart_required?: boolean }>(
				"identity.login.email.resend", { login_id: loginId.current })
			if (result.restart_required) {
				await cancelCurrentFlow()
				clearResendCooldown()
				setEmailStep("email")
				setLoginStatus({ key: "auth.loginMissing" })
				return false
			}
			setLoginStatus({ key: "auth.codeSent" })
			startResendCooldown()
			return true
		} catch (error) {
			setLoginStatus(authStatus(error, "auth.startFailed"))
			return false
		} finally {
			loginBusyRef.current = false
			setLoginBusy(false)
		}
	}

	const changeEmail = async () => {
		await cancelCurrentFlow()
		clearResendCooldown()
		setEmailStep("email")
		setLoginStatus(null)
		setEmailCodeError("")
		setReferralNotice(null)
	}
	const retry = async () => {
		setAuthState("checking")
		try {
			await refreshAuthStatus()
		} catch (error) {
			handleAuthCheckFailure(error)
		}
	}
	const recheck = async () => {
		try {
			await refreshAuthStatus()
		} catch (error) {
			handleAuthCheckFailure(error)
		}
	}
	const logout = async () => {
		const generation = advanceAuthGeneration()
		await cancelCurrentFlow()
		try {
			await callOperation("identity.logout", { local_only: false })
		} catch (error) {
			if (error instanceof OperationCancelled) return null
			return failureCode(error) || "AUTH_SERVICE_UNAVAILABLE"
		}
		if (generation !== currentAuthGeneration()) return null
		authStatusGeneration.current += 1
		clearResendCooldown()
		clearViewMemory()
		setEmailStep("email")
		setAuthState("unauthenticated")
		setAuthNotice(null)
		setAccountUser(null)
		setLoginStatus(null)
		setEmailCodeError("")
		setReferralNotice(null)
		loginBusyRef.current = false
		setLoginBusy(false)
		return null
	}

	return {
		accountUser,
		authNotice,
		authState,
		emailStep,
		emailCodeError,
		googleSetup,
		loginBusy,
		loginStatus,
		referralNotice,
		resendSeconds,
		unavailableKind,
		clearEmailCodeError: () => setEmailCodeError(""),
		clearReferralNotice: () => setReferralNotice(null),
		requestEmailCode,
		confirmEmailCode,
		resendEmailCode,
		openGoogleLogin,
		markGoogleLinkOpened,
		renewGoogleLink,
		changeEmail,
		logout,
		recheck,
		retry,
	}
}
