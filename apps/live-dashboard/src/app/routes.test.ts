// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { credentialTargetFromHash, credentialsHash, type LeaveGuard, requestLeave, routeFromHash, useDashboardRoute, useLeaveGuard } from "./routes"

describe("dashboard routes", () => {
  afterEach(() => {
    // Each test has its own route hook: one left mounted would answer the next test's address changes too.
    cleanup()
    window.history.replaceState({}, "", "/")
  })

  it("uses Marketplace for missing and unknown hashes", () => {
    expect(routeFromHash("")).toBe("marketplace")
    expect(routeFromHash("#/unknown")).toBe("marketplace")
    expect(routeFromHash("#/custom")).toBe("custom")
  })

  it("persists navigation in the URL and follows browser hash changes", () => {
    const { result } = renderHook(() => useDashboardRoute())
    act(() => result.current.navigate("live"))
    expect(window.location.hash).toBe("#/live")
    act(() => { window.location.hash = "#/account"; window.dispatchEvent(new HashChangeEvent("hashchange")) })
    expect(result.current.route).toBe("account")
  })

  it("carries the exchange and mode a credentials link was opened for", () => {
    const { result } = renderHook(() => useDashboardRoute())
    act(() => result.current.navigate("credentials", { venue: "BITGET", mode: "live" }))
    expect(window.location.hash).toBe("#/credentials/BITGET/live")
    act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")) })
    expect(result.current.route).toBe("credentials")
    expect(credentialTargetFromHash()).toEqual({ venue: "BITGET", mode: "live" })
    act(() => result.current.navigate("credentials"))
    expect(window.location.hash).toBe("#/credentials")
  })

  it("asks a page with unsaved edits before navigating away and leaves once it agrees", () => {
    const { result } = renderHook(() => useDashboardRoute())
    act(() => result.current.navigate("strategies"))
    act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")) })
    let proceed: (() => void) | null = null
    const guard: LeaveGuard = (next) => { proceed = next }
    const page = renderHook(({ dirty }: { dirty: boolean }) => useLeaveGuard(dirty ? guard : null), { initialProps: { dirty: true } })

    act(() => result.current.navigate("credentials"))
    expect(proceed).not.toBeNull()
    expect(window.location.hash).toBe("#/strategies")
    expect(result.current.route).toBe("strategies")
    // The same page is not a departure.
    proceed = null
    act(() => result.current.navigate("strategies"))
    expect(proceed).toBeNull()

    act(() => result.current.navigate("credentials"))
    act(() => { proceed!(); window.dispatchEvent(new HashChangeEvent("hashchange")) })
    expect(window.location.hash).toBe("#/credentials")
    expect(result.current.route).toBe("credentials")

    // Saved or discarded edits: nothing asks any more.
    proceed = null
    page.rerender({ dirty: false })
    act(() => result.current.navigate("live"))
    expect(proceed).toBeNull()
    expect(window.location.hash).toBe("#/live")
    const leave = vi.fn()
    requestLeave(leave)
    expect(leave).toHaveBeenCalledTimes(1)
  })

  it("puts the address back and asks when Back or a link leaves a page with unsaved edits", () => {
    const { result } = renderHook(() => useDashboardRoute())
    act(() => result.current.navigate("strategies"))
    act(() => { window.dispatchEvent(new HashChangeEvent("hashchange")) })
    // A listener added later, like the one that opens conversation links.
    const later = vi.fn()
    window.addEventListener("hashchange", later)
    let proceed: (() => void) | null = null
    const page = renderHook(() => useLeaveGuard((next) => { proceed = next }))
    later.mockClear()

    const link = "#/_target/v1/custom/k7m2q9"
    act(() => { window.location.hash = link; window.dispatchEvent(new HashChangeEvent("hashchange")) })
    expect(window.location.hash).toBe("#/strategies")
    expect(result.current.route).toBe("strategies")
    expect(later).not.toHaveBeenCalled()
    expect(proceed).not.toBeNull()

    act(() => { proceed!(); window.dispatchEvent(new HashChangeEvent("hashchange")) })
    expect(window.location.hash).toBe(link)
    expect(result.current.route).toBe("marketplace")
    expect(later).toHaveBeenCalled()
    page.unmount()
    window.removeEventListener("hashchange", later)
  })

  it("round-trips any venue name and ignores malformed credentials links", () => {
    expect(credentialTargetFromHash(credentialsHash({ venue: "A B/C", mode: "demo" }))).toEqual({ venue: "A B/C", mode: "demo" })
    expect(credentialTargetFromHash("#/credentials")).toBeNull()
    expect(credentialTargetFromHash("#/credentials/OKX")).toBeNull()
    expect(credentialTargetFromHash("#/credentials/OKX/paper")).toBeNull()
    expect(credentialTargetFromHash("#/credentials/%E0%A4%A/demo")).toBeNull()
    expect(credentialTargetFromHash("#/live/OKX/demo")).toBeNull()
  })
})
