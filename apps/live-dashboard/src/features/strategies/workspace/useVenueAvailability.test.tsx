// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { stubOperations } from "../../../test/operations"
import { useVenueAvailability } from "./useVenueAvailability"

afterEach(() => {
	cleanup()
	vi.useRealTimers()
	vi.unstubAllGlobals()
})

const identity = { slug: "sample", version: "1.0.0", preset: "default" }
const answer = (status: "pending" | "fresh") => ({
	strategy: "sample", version: "1.0.0", preset: "default", venues: [],
	listings: [{ venue: "OKX", mode: "live", status, fetched_at: null, error_code: null }],
})

it("asks nothing until a selector opens, then once", async () => {
	const host = stubOperations({ "strategy.venue.availability": () => answer("fresh") })
	const hook = renderHook(() => useVenueAvailability(identity))
	expect(hook.result.current.state.status).toBe("idle")
	expect(host.calls).toHaveLength(0)
	act(() => { hook.result.current.load(); hook.result.current.load() })
	await waitFor(() => expect(hook.result.current.state.status).toBe("ready"))
	expect(host.calls).toHaveLength(1)
})

it("reads a pending market list again every 2 seconds, at most 6 times", async () => {
	vi.useFakeTimers({ shouldAdvanceTime: false })
	const host = stubOperations({ "strategy.venue.availability": () => answer("pending") })
	const hook = renderHook(() => useVenueAvailability(identity))
	await act(async () => { hook.result.current.load() })
	for (let i = 0; i < 10; i++) await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
	expect(host.calls).toHaveLength(7)
})

it("stops polling once every list is settled", async () => {
	vi.useFakeTimers({ shouldAdvanceTime: false })
	const answers = [answer("pending"), answer("fresh")]
	const host = stubOperations({ "strategy.venue.availability": () => answers.shift() })
	const hook = renderHook(() => useVenueAvailability(identity))
	await act(async () => { hook.result.current.load() })
	for (let i = 0; i < 4; i++) await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
	expect(host.calls).toHaveLength(2)
})

it("is unavailable when the Host cannot answer or the strategy has no installed identity", async () => {
	stubOperations({})
	const old = renderHook(() => useVenueAvailability(identity))
	act(() => old.result.current.load())
	await waitFor(() => expect(old.result.current.state.status).toBe("unavailable"))
	const custom = renderHook(() => useVenueAvailability({ preset: "default" }))
	act(() => custom.result.current.load())
	await waitFor(() => expect(custom.result.current.state.status).toBe("unavailable"))
})
