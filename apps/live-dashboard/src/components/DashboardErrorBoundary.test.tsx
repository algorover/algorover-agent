// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { DashboardErrorBoundary } from "./DashboardErrorBoundary"
import { initializeI18n } from "../i18n"

function Broken({ fail }: { fail: boolean }) {
  if (fail) throw new Error("unsafe payload")
  return <span>Recovered content</span>
}

describe("DashboardErrorBoundary", () => {
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  it("contains a render failure and can recover without blanking the app", async () => {
    await initializeI18n("en")
    vi.spyOn(console, "error").mockImplementation(() => undefined)
    let fail = true
    const view = render(<DashboardErrorBoundary scope="section"><Broken fail={fail} /></DashboardErrorBoundary>)
    expect(screen.getByRole("alert").textContent).toContain("section could not be displayed")
    fail = false
    view.rerender(<DashboardErrorBoundary scope="section"><Broken fail={fail} /></DashboardErrorBoundary>)
    fireEvent.click(screen.getByRole("button", { name: "Retry view" }))
    expect(screen.getByText("Recovered content")).toBeTruthy()
  })
})
