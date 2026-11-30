// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { claimViewMemory, clearViewMemory, forgetViews, isText, oneOf, recallView, rememberView, useRemembered } from "./viewMemory"

const STORAGE_KEY = "algorover.dashboard.viewMemory.v1"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.resetModules()
  window.sessionStorage.clear()
})

function Probe({ explicit }: { explicit?: string }) {
  const [tab, setTab] = useRemembered("live.tab", "positions", oneOf("positions", "orders"), explicit)
  return <button onClick={() => setTab("orders")}>{tab}</button>
}

describe("view memory", () => {
  it("remembers values and forgets a section by its prefix", () => {
    rememberView("strategies.opened", "grid")
    rememberView("strategies.workspace.grid.configuration", "fast")
    rememberView("custom.opened", "abc123")
    forgetViews("strategies.")
    expect(recallView("strategies.opened")).toBeUndefined()
    expect(recallView("strategies.workspace.grid.configuration")).toBeUndefined()
    expect(recallView("custom.opened")).toBe("abc123")
  })

  it("reads the positions again after a reload of the same tab", async () => {
    rememberView("strategies.opened", "grid")
    vi.resetModules()
    const reloaded = await import("./viewMemory")
    expect(reloaded.recallView("strategies.opened")).toBe("grid")
  })

  it("keeps what was browsed before sign-in and drops what another account left", () => {
    rememberView("marketplace.list.page", 3)
    claimViewMemory("account-a")
    expect(recallView("marketplace.list.page")).toBe(3)
    rememberView("strategies.opened", "grid")
    claimViewMemory("account-a")
    expect(recallView("strategies.opened")).toBe("grid")
    claimViewMemory("account-b")
    expect(recallView("strategies.opened")).toBeUndefined()
    expect(recallView("marketplace.list.page")).toBeUndefined()
  })

  it("forgets everything on sign-out", () => {
    claimViewMemory("account-a")
    rememberView("strategies.opened", "grid")
    clearViewMemory()
    expect(recallView("strategies.opened")).toBeUndefined()
    expect(window.sessionStorage.getItem(STORAGE_KEY)).toBeNull()
  })

  it("still remembers within the page load when the browser storage is blocked", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked") })
    rememberView("custom.opened", "abc123")
    expect(recallView("custom.opened")).toBe("abc123")
  })

  it("starts empty when the stored record is unreadable", async () => {
    window.sessionStorage.setItem(STORAGE_KEY, "{not json")
    vi.resetModules()
    const reloaded = await import("./viewMemory")
    expect(reloaded.recallView("strategies.opened")).toBeUndefined()
  })
})

describe("useRemembered", () => {
  it("starts where the last mount left off", () => {
    render(<Probe />)
    act(() => screen.getByRole("button").click())
    cleanup()
    render(<Probe />)
    expect(screen.getByRole("button").textContent).toBe("orders")
  })

  it("ignores a remembered value this version does not accept", () => {
    rememberView("live.tab", "funding")
    render(<Probe />)
    expect(screen.getByRole("button").textContent).toBe("positions")
    expect(isText(recallView("live.tab"))).toBe(true)
  })

  it("lets an explicit target win over the remembered value and remembers it", () => {
    rememberView("live.tab", "positions")
    render(<Probe explicit="orders" />)
    expect(screen.getByRole("button").textContent).toBe("orders")
    expect(recallView("live.tab")).toBe("orders")
  })
})
