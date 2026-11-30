import { beforeEach, describe, expect, it, vi } from "vitest"
import { behaviorErrorCode, behaviorTag } from "./behaviorTag"
import { setSessionForTests } from "./session"

describe("behaviorTag", () => {
	beforeEach(() => {
		setSessionForTests("csrf-test")
		vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ status: "completed", output: { accepted: true } }), { status: 200 })))
	})

	it("projects private payload fields before posting", () => {
		behaviorTag({ event: "strategy_search", payload: { query: "private words", preset: "secret", strategy_id: "trend", success: true, error_code: "token at /private/path" } })
		const [path, init] = vi.mocked(fetch).mock.calls[0] ?? []
		expect(path).toBe("/app/api/operations/telemetry.behavior.record")
		const body = JSON.parse(String(init?.body)) as { event: { payload: Record<string, unknown> } }
		expect(body.event.payload).toEqual({ strategy_slug: "trend", query_present: true, query_length: 13, success: true, error_code: "UNKNOWN_ERROR" })
	})

	it("names a custom strategy only as custom", () => {
		behaviorTag({ event: "backtest_started", payload: { strategy_id: "custom_k7m2q9_r3", strategy_version: "0.0.3", mode: "backtest" } })
		behaviorTag({ event: "demo_start_success", payload: { strategy_id: "custom-k7m2q9-r3", strategy_version: "0.0.3", venue: "BINANCE" } })
		const payloads = vi.mocked(fetch).mock.calls.map(([, init]) =>
			(JSON.parse(String(init?.body)) as { event: { payload: Record<string, unknown> } }).event.payload)
		expect(payloads).toEqual([{ strategy_slug: "custom", mode: "backtest" }, { strategy_slug: "custom", venue: "BINANCE" }])
	})

	it("does not turn arbitrary exception text into an error code", () => {
		expect(behaviorErrorCode(new Error("token at /private/path"))).toBe("UNKNOWN_ERROR")
		expect(behaviorErrorCode(new Error("AUTH_REQUIRED"))).toBe("AUTH_REQUIRED")
	})
})
