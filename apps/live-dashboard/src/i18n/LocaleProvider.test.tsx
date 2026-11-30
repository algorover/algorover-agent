// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import i18n, { initializeI18n } from "./index"
import { LocaleProvider, useLocale } from "./LocaleProvider"

function Probe() {
  const { resolvedLocale, applyLocale, applyAutomatic } = useLocale()
  return <><output>{resolvedLocale}</output><button onClick={() => void applyLocale("zh-TW", "manual")}>manual</button><button onClick={() => void applyAutomatic()}>automatic</button></>
}

describe("LocaleProvider", () => {
  afterEach(cleanup)
  beforeEach(async () => {
    window.history.replaceState(null, "", "/dashboard?keep=1#section")
    localStorage.clear()
    await initializeI18n("en")
    document.documentElement.lang = "en"
  })

  it("applies a manual language atomically and preserves other URL parts", async () => {
    render(<LocaleProvider initialLocale="en"><Probe /></LocaleProvider>)
    fireEvent.click(screen.getByText("manual"))
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("zh-TW"))
    expect(i18n.language).toBe("zh-TW")
    expect(document.documentElement.lang).toBe("zh-TW")
    expect(localStorage.getItem("algorover.language")).toBe("zh-TW")
    expect(window.location.search).toBe("?keep=1&lang=zh-TW")
    expect(window.location.hash).toBe("#section")
  })

  it("keeps the prior complete state when i18next rejects the switch", async () => {
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined)
    const change = vi.spyOn(i18n, "changeLanguage").mockRejectedValueOnce(new Error("failed"))
    render(<LocaleProvider initialLocale="en"><Probe /></LocaleProvider>)
    fireEvent.click(screen.getByText("manual"))
    await waitFor(() => expect(change).toHaveBeenCalled())
    expect(screen.getByRole("status").textContent).toBe("en")
    expect(document.documentElement.lang).toBe("en")
    expect(localStorage.getItem("algorover.language")).toBeNull()
    expect(window.location.search).toBe("?keep=1")
    change.mockRestore()
    consoleError.mockRestore()
  })

  it("uses browser fallback for Automatic and clears a saved preference", async () => {
    Object.defineProperty(navigator, "languages", { configurable: true, value: ["ko-KR"] })
    localStorage.setItem("algorover.language", "zh-CN")
    render(<LocaleProvider initialLocale="en"><Probe /></LocaleProvider>)
    fireEvent.click(screen.getByText("automatic"))
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("ko"))
    expect(localStorage.getItem("algorover.language")).toBeNull()
    expect(window.location.search).toBe("?keep=1&lang=auto")
  })

  it("still changes the current URL when persistent storage is unavailable", async () => {
    const storage = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("disabled", "SecurityError") })
    render(<LocaleProvider initialLocale="en"><Probe /></LocaleProvider>)
    fireEvent.click(screen.getByText("manual"))
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("zh-TW"))
    expect(window.location.search).toBe("?keep=1&lang=zh-TW")
    storage.mockRestore()
  })
})
