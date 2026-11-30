// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { callOperation, OperationError } from "./operations"
import { csrfToken, HostUnavailableError, setSessionForTests, startSession } from "./session"

type Answer = { status: number; body: Record<string, unknown> }

function host(tokens: Answer[], operations: Answer[] = []) {
	const calls: Array<{ path: string; body: unknown; csrf: string | null }> = []
	const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
		const path = String(input)
		const headers = new Headers(init?.headers)
		calls.push({ path, body: JSON.parse(String(init?.body ?? "{}")), csrf: headers.get("X-AlgoRover-CSRF") })
		const answer = (path === "/app/api/session" ? tokens : operations).shift() ?? { status: 500, body: {} }
		return new Response(JSON.stringify(answer.body), { status: answer.status, headers: { "Content-Type": "application/json" } })
	})
	vi.stubGlobal("fetch", fetcher)
	return { calls, fetcher }
}

const refused: Answer = { status: 401, body: { error: { code: "session_required" } } }
const token = (csrf: string, next?: string): Answer => ({ status: 200, body: { csrf, profile: "live", ...(next ? { next } : {}) } })
const strategyPage = `/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`

describe("page token", () => {
	beforeEach(() => {
		setSessionForTests(null)
		window.history.replaceState(null, "", "/")
	})

	afterEach(() => {
		vi.unstubAllGlobals()
	})

	it("a link of the assistant opens its own page without asking for another", async () => {
		const { calls } = host([token("c1")])
		window.history.replaceState(null, "", `/#${strategyPage}`)
		await startSession()
		expect(calls[0].body).toEqual({})
		expect(csrfToken()).toBe("c1")
		expect(window.location.hash).toBe(`#${strategyPage}`)
	})

	it("a bare address opens the page the assistant last asked for", async () => {
		const { calls } = host([token("c2", strategyPage)])
		await startSession()
		expect(calls[0].body).toEqual({ open: true })
		expect(window.location.hash).toBe(`#${strategyPage}`)
	})

	it("a typed or bookmarked page keeps its page", async () => {
		const { calls } = host([token("c3")])
		window.history.replaceState(null, "", "/#/live")
		await startSession()
		expect(calls[0].body).toEqual({})
		expect(window.location.hash).toBe("#/live")
	})

	it("says the local service is unavailable when it does not answer", async () => {
		vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch") }))
		await expect(startSession()).rejects.toBeInstanceOf(HostUnavailableError)
		host([{ status: 403, body: { error: { code: "invalid_origin" } } }])
		await expect(startSession()).rejects.toBeInstanceOf(HostUnavailableError)
	})

	it("takes up the token of a restarted Host once, then retries the refused request", async () => {
		setSessionForTests("old")
		const { calls } = host([token("new")], [refused, { status: 200, body: { status: "completed", output: { ok: true } } }])
		await expect(callOperation("app.config.get")).resolves.toEqual({ ok: true })
		expect(calls.map((call) => [call.path, call.body, call.csrf])).toEqual([
			["/app/api/operations/app.config.get", {}, "old"], ["/app/api/session", {}, null], ["/app/api/operations/app.config.get", {}, "new"],
		])
	})

	it("a request refused again did nothing and says so", async () => {
		setSessionForTests("old")
		host([token("new")], [refused, refused])
		const error = await callOperation("app.config.get").catch((value: unknown) => value)
		expect(error).toBeInstanceOf(OperationError)
		expect((error as OperationError).code).toBe("session_required")
		expect((error as OperationError).effectUnknown).toBe(false)
	})
})
