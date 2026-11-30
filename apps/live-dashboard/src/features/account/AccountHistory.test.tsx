// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { ConfirmProvider } from "../../components/confirm/ConfirmProvider"
import { initializeI18n } from "../../i18n"
import { stubOperations } from "../../test/operations"
import { AccountHistory } from "./AccountHistory"

describe("AccountHistory", () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("shows installation history without loading or rendering the legacy-data claim", async () => {
    const host = stubOperations({
      "marketplace.history.list": () => ({ installations: [{ strategy_slug: "polar", last_installed_version: "1.0.5", last_recorded_at: "2026-09-06T03:39:26Z", last_client_installed_at: "2026-09-06T03:39:26Z" }] }),
      "network.proxy.get": () => ({ enabled: false, allowed: false, active: false, proxy_host: null, checked_at: null }),
      "backtest.retention.get": () => ({ max_age_days: 30, max_runs_per_strategy: 50 }),
      "account.referral.get": () => ({ enabled: true, code: "AR-7K3M-9QX2", invited_count: 0, inviter_validity_days: 20, invitee_validity_days: 20, invited: false, rewards: [] }),
    })
    await initializeI18n("en")

    render(<ConfirmProvider><AccountHistory user={{ id: "user-1", email: "emma@example.com", display_name: "Emma Jin" }} /></ConfirmProvider>)

    expect(screen.getByText("Emma Jin")).toBeTruthy()
    expect(screen.getByText("emma@example.com")).toBeTruthy()
    expect(await screen.findByText("Installation history")).toBeTruthy()
    expect(screen.getByText("polar")).toBeTruthy()
    expect(screen.getByText("1.0.5")).toBeTruthy()
    expect(screen.queryByText("Unassigned local data found")).toBeNull()
    expect(await screen.findByText("Backtest results")).toBeTruthy()
    expect(await screen.findByText("AR-7K3M-9QX2")).toBeTruthy()
    expect(screen.getByRole("heading", { name: "My invites" })).toBeTruthy()
    expect([...host.operations()].sort()).toEqual(["account.referral.get", "backtest.retention.get", "marketplace.history.list", "network.proxy.get"])
    expect(screen.queryByRole("switch")).toBeNull()
  })

  it("names an installed strategy in the page language and keeps the slug beside it", async () => {
    const row = { last_installed_version: "1.0.5", last_recorded_at: "2026-09-06T03:39:26Z", last_client_installed_at: "2026-09-06T03:39:26Z" }
    stubOperations({
      "marketplace.history.list": () => ({ installations: [
        { ...row, strategy_slug: "dual-linreg-trend", display_names: { en: "Dual Linreg Trend", "zh-CN": "双线性回归趋势跟随" } },
        { ...row, strategy_slug: "english-only", display_names: { en: "English Only" } },
        { ...row, strategy_slug: "removed-strategy", display_names: {} },
      ] }),
      "network.proxy.get": () => ({ enabled: false, allowed: false, active: false, proxy_host: null, checked_at: null }),
      "backtest.retention.get": () => ({ max_age_days: 30, max_runs_per_strategy: 50 }),
      "account.referral.get": () => ({ enabled: false }),
    })
    await initializeI18n("zh-CN")

    render(<ConfirmProvider><AccountHistory user={{ id: "user-1" }} /></ConfirmProvider>)

    expect(await screen.findByText("双线性回归趋势跟随")).toBeTruthy()
    expect(screen.getByText("dual-linreg-trend")).toBeTruthy()  // the identifier stays readable beside the name
    expect(screen.getByText("English Only")).toBeTruthy()
    // No longer installed here: only the slug, once.
    expect(screen.getAllByText("removed-strategy")).toHaveLength(1)
    expect(screen.getByRole("button", { name: /双线性回归趋势跟随/ })).toBeTruthy()
  })

  it("tells where AlgoRover runs and which chat sentence moves it, in every language", async () => {
    stubOperations({
      "marketplace.history.list": () => ({ installations: [] }),
      "network.proxy.get": () => ({ enabled: false, allowed: false, active: false, proxy_host: null, checked_at: null }),
      "backtest.retention.get": () => ({ max_age_days: 30, max_runs_per_strategy: 50 }),
      "account.referral.get": () => ({ enabled: false }),
    })
    const user = { id: "user-1", email: "emma@example.com", display_name: "Emma Jin" }
    const phrases: Record<"en" | "ko" | "zh-CN" | "zh-TW", [string, string]> = {
      en: ["Deploy AlgoRover to my VPS", "Move AlgoRover back to this computer"],
      "zh-CN": ["帮我把 AlgoRover 部署到 VPS", "把 AlgoRover 切回本机"],
      "zh-TW": ["幫我把 AlgoRover 部署到 VPS", "把 AlgoRover 切回本機"],
      ko: ["AlgoRover를 내 VPS에 배포해 줘", "AlgoRover를 이 컴퓨터로 다시 옮겨 줘"],
    }
    for (const locale of ["en", "ko", "zh-CN", "zh-TW"] as const) {
      const [local, remote] = phrases[locale]
      await initializeI18n(locale)
      const view = render(<ConfirmProvider><AccountHistory user={user} placement="local" /></ConfirmProvider>)
      expect(screen.getByText(local)).toBeTruthy()
      view.rerender(<ConfirmProvider><AccountHistory user={user} placement="remote" /></ConfirmProvider>)
      expect(screen.getByText(remote)).toBeTruthy()
      expect(screen.queryByText(local)).toBeNull()
      view.rerender(<ConfirmProvider><AccountHistory user={user} /></ConfirmProvider>)
      expect(screen.queryByTestId("placement-hint")).toBeNull()
      view.unmount()
    }
  })
})
