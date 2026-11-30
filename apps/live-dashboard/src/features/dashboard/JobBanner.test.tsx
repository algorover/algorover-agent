// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { stubOperations } from "../../test/operations"
import type { FailureEnvelope } from "../../model/types"
import { JobBanner } from "./JobBanner"
import { jobView } from "./jobs"

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const failure = (code: string, diagnosticId: string | null = null): FailureEnvelope => ({
  schema: "algorover-failure-v2", code, owner: "algorover-live", category: "internal", phase: "task", effect: "known_no_effect",
  retry: { safe: false, advised: false, automatic: false }, recovery: null, request_id: "req_job_banner", diagnostic_id: diagnosticId, parameters: {},
})

describe("job banner", () => {
  it("shows the running stage with its market and counts, the percent and the downloaded size", async () => {
    await initializeI18n("zh-CN")
    const job = jobView({ job_ref: "job_stage", state: "running", kind: "backtest.start", progress: {
      completed_units: 1, total_units: 4, stage: "downloading_data",
      parameters: { instrument: "BTCUSDT-PERP.BINANCE", done: 3, total: 12 }, downloaded_bytes: 3 * 1048576, total_bytes: 12 * 1048576 } })
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={job} /></LocaleProvider>)
    expect(screen.getByText("正在下载行情数据 BTCUSDT Perp 3/12 · 25% · 3.0 / 12.0 MiB")).toBeTruthy()
  })

  it("shows a finished backtest at 100% and says when the account reached zero", async () => {
    await initializeI18n("zh-CN")
    const done = (metrics: Record<string, unknown>) => jobView({ job_ref: "job_done", state: "completed", kind: "backtest.start",
      progress: { completed_units: 4, total_units: 4, stage: "writing_report" }, result: { run_id: "run-1", metrics } })
    const view = render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={done({})} /></LocaleProvider>)
    expect(screen.getByText("· 100%")).toBeTruthy()
    expect(screen.queryByText(/正在生成回测报告/)).toBeNull()
    view.rerender(<LocaleProvider initialLocale="zh-CN"><JobBanner job={done({ result_status: "insolvent" })} /></LocaleProvider>)
    expect(screen.getByText("回测完成，账户已归零 · 100%")).toBeTruthy()
  })

  it("does not show a finished job as loading", async () => {
    await initializeI18n("zh-CN")
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "done-backtest", kind: "backtest", status: "COMPLETE" }} /></LocaleProvider>)
    expect(screen.getByText(/已完成/)).toBeTruthy()
    expect(screen.queryByText("加载中…")).toBeNull()
  })

  it("tells the user to check the network and VPN when the exchange refused the location, without offering stop", async () => {
    await initializeI18n("zh-CN")
    const restricted = { ...failure("market_data_access_restricted"), parameters: { venue: "BINANCE" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "restricted-backtest", kind: "backtest", status: "FAILED", error: "market_data_access_restricted", failure: restricted }} /></LocaleProvider>)
    expect(screen.getByText("Binance 行情访问受限，请检查网络和 VPN 设置（VPN 节点请避开美国等受限地区）。")).toBeTruthy()
    expect(screen.queryByRole("button", { name: "停止" })).toBeNull()
    expect(screen.queryByText(/market_data_access_restricted/)).toBeNull()
  })

  it("names the unreachable exchange and asks to check the network and VPN", async () => {
    await initializeI18n("en")
    const unreachable = { ...failure("market_data_network_unreachable"), parameters: { venue: "OKX" } }
    const view = render(<LocaleProvider initialLocale="en"><JobBanner job={{ job_id: "offline-backtest", kind: "backtest", status: "FAILED", error: "market_data_network_unreachable", failure: unreachable }} /></LocaleProvider>)
    expect(screen.getByText("Could not connect to OKX market data. Please check your network and VPN settings.")).toBeTruthy()
    // Through the test proxy (account center switch) the proxy is named, not the user's VPN.
    const proxied = { ...failure("market_data_network_unreachable"), parameters: { venue: "BINANCE", via_company_proxy: true } }
    view.rerender(<LocaleProvider initialLocale="en"><JobBanner job={{ job_id: "proxied-backtest", kind: "backtest", status: "FAILED", error: "market_data_network_unreachable", failure: proxied }} /></LocaleProvider>)
    expect(screen.getByText("Could not connect to Binance market data through the test proxy. You can turn off Developer Mode in your profile and try again, or try again later.")).toBeTruthy()
    // A failure recorded without its exchange still gives the action.
    view.rerender(<LocaleProvider initialLocale="en"><JobBanner job={{ job_id: "old-backtest", kind: "backtest", status: "FAILED", error: "market_data_access_restricted" }} /></LocaleProvider>)
    expect(screen.getByText(/^Exchange market data access was restricted\. Please check your network and VPN settings/)).toBeTruthy()
  })

  it("names Lighter in a public market-data failure", async () => {
    await initializeI18n("zh-CN")
    const unreachable = { ...failure("market_data_network_unreachable"), parameters: { venue: "LIGHTER" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "lighter-backtest", kind: "backtest", status: "FAILED", error: "market_data_network_unreachable", failure: unreachable }} /></LocaleProvider>)
    expect(screen.getByText("无法连接 Lighter 行情服务，请检查网络和 VPN 设置。")).toBeTruthy()
  })

  it("says which date the exchange history starts and asks for another backtest exchange", async () => {
    await initializeI18n("en")
    const late = { ...failure("market_data_insufficient"), parameters: {
      venue: "HYPERLIQUID", instrument_id: "BTC-USD-PERP.HYPERLIQUID", earliest_bar: "2026-08-13T00:00:00+00:00" } }
    const view = render(<LocaleProvider initialLocale="en"><JobBanner job={{ job_id: "late-backtest", kind: "backtest", status: "FAILED", error: "market_data_insufficient", failure: late }} /></LocaleProvider>)
    expect(screen.getByText(/^Hyperliquid only has .* history from 2026-08-13, which is later than the start of the backtest period\. Choose another backtest exchange or a shorter period\.$/)).toBeTruthy()
    const none = { ...failure("market_data_insufficient"), parameters: { venue: "OKX", instrument_id: "BTC-USD-PERP.OKX" } }
    view.rerender(<LocaleProvider initialLocale="en"><JobBanner job={{ job_id: "none-backtest", kind: "backtest", status: "FAILED", error: "market_data_insufficient", failure: none }} /></LocaleProvider>)
    expect(screen.getByText(/^OKX has no .* history for the backtest period\./)).toBeTruthy()
  })

  it("says Hyperliquid only keeps about the latest candles of that interval", async () => {
    await initializeI18n("zh-CN")
    const capped = { ...failure("market_data_insufficient"), parameters: {
      venue: "HYPERLIQUID", instrument_id: "BTC-USD-PERP.HYPERLIQUID", history_bars: "5074", interval: "1-MINUTE",
      earliest_bar: "2026-10-21T00:00:00+00:00" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "capped-backtest", kind: "backtest", status: "FAILED", error: "market_data_insufficient", failure: capped }} /></LocaleProvider>)
    expect(screen.getByText("Hyperliquid 只提供最近约 5074 根 1 分钟 K 线，请缩短区间或改用其他回测交易所。")).toBeTruthy()
  })

  it("names the exchange that does not list the market", async () => {
    await initializeI18n("zh-CN")
    const unlisted = { ...failure("market_instrument_not_listed"), parameters: { venue: "OKX", instrument_id: "HYPE-USDT-SWAP.OKX" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "unlisted-backtest", kind: "backtest", status: "FAILED", error: "market_instrument_not_listed", failure: unlisted }} /></LocaleProvider>)
    expect(screen.getByText(/^OKX 没有上线 .*。请改选其他回测交易所。$/)).toBeTruthy()
  })

  it("sends refused market-data credentials to the credentials page, not to the period", async () => {
    await initializeI18n("zh-CN")
    // QA 2026-11-18: an Alpaca 401 read as a general preparation failure.
    const refused = { ...failure("market_data_authentication_failed"), parameters: {
      venue: "ALPACA", instrument_id: "SPY.ALPACA", error_type: "AlpacaHttpError", http_status: "401", mode: "demo" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "refused-backtest", kind: "backtest", status: "FAILED", error: "market_data_authentication_failed", failure: refused }} /></LocaleProvider>)
    expect(screen.getByText(/^Alpaca 拒绝了下载行情所用的 API 凭证.*凭证页.*重新回测。$/)).toBeTruthy()
    expect(screen.queryByText(/缩短|AlpacaHttpError/)).toBeNull()
  })

  it("names the exchange and the market of a data preparation failure, without its technical details", async () => {
    await initializeI18n("zh-CN")
    // EP-398: newer Runtimes say which market failed; the error type and HTTP status stay for diagnosis.
    const generic = { ...failure("backtest_data_preparation_failed"), parameters: {
      venue: "ASTER", instrument_id: "ETHUSDT-PERP.ASTER", error_type: "HTTPError", http_status: "403" } }
    const view = render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "generic-backtest", kind: "backtest", status: "FAILED", error: "backtest_data_preparation_failed", failure: generic }} /></LocaleProvider>)
    expect(screen.getByText(/^Aster 的 ETH.* 行情准备失败。$/)).toBeTruthy()
    expect(screen.queryByText(/403|HTTPError/)).toBeNull()
    // A failure recorded without its market keeps the general text.
    const old = { ...failure("backtest_data_preparation_failed"), parameters: { venue: "ASTER" } }
    view.rerender(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "old-backtest", kind: "backtest", status: "FAILED", error: "backtest_data_preparation_failed", failure: old }} /></LocaleProvider>)
    expect(screen.getByText("回测所需行情准备失败。")).toBeTruthy()
  })

  it.each([
    ["backtest_data_preparation_failed", "回测所需行情准备失败。"],
    ["public_data_download_failed", "回测所需行情准备失败。"],
    ["backtest_execution_failed", "回测计算阶段失败。"],
    ["backtest_report_failed", "回测结果生成失败。"],
    ["task_process_lost", "操作意外中止，结果未知。重试前请先检查结果。"],
    ["backtest_configuration_invalid", "回测配置无效。请修正后重新开始。"],
    ["account_required", "请登录后继续。"],
    ["unrecognized_old_code", "回测未能完成，未知错误。"],
  ])("shows a backtest reason without exposing %s", async (code, expected) => {
    await initializeI18n("zh-CN")
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: code, kind: "backtest", status: "FAILED", error: code, error_code: code }} /></LocaleProvider>)
    expect(screen.getByText(expected)).toBeTruthy()
    expect(screen.queryByText(code)).toBeNull()
  })

  it("explains a failed install by its code and shows the diagnostic reference", async () => {
    await initializeI18n("en")
    const diagnostic = "diag_0123456789abcdef0123456789abcdef"
    render(<LocaleProvider initialLocale="en"><JobBanner job={jobView({ job_ref: "job_install", kind: "strategy.install", state: "failed",
      failure: failure("strategy_install_unsafe", diagnostic) })} /></LocaleProvider>)
    expect(screen.getByText(/The strategy package failed safety checks and was not installed\./)).toBeTruthy()
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal("navigator", { clipboard: { writeText } })
    fireEvent.click(screen.getByRole("button", { name: "Copy error" }))
    await waitFor(() => expect(writeText).toHaveBeenCalledOnce())
    expect(writeText.mock.calls[0][0]).toContain(diagnostic)
  })

  it("shows a failed backtest as the red error notice with a copyable report", async () => {
    await initializeI18n("zh-CN")
    const restricted = { ...failure("market_data_access_restricted"), parameters: { venue: "BINANCE" } }
    render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "red-backtest", kind: "backtest", status: "FAILED", error: "market_data_access_restricted", failure: restricted }}
      context={{ page: "已下载策略", version: "生产环境" }} /></LocaleProvider>)
    expect(screen.getByRole("alert").getAttribute("class")).toMatch(/destructive|danger/)
    expect(screen.getByText("回测 · 失败")).toBeTruthy()
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal("navigator", { clipboard: { writeText } })
    fireEvent.click(screen.getByRole("button", { name: "复制报错" }))
    await waitFor(() => expect(writeText).toHaveBeenCalledOnce())
    const report = String(writeText.mock.calls[0][0])
    expect(report).toContain("Binance 行情访问受限")
    expect(report).toContain("market_data_access_restricted")
    expect(report).toContain("req_job_banner")
    expect(report).toContain("已下载策略")
  })

  it("lets users dismiss a finished job without deleting its state", async () => {
    await initializeI18n("en")
    const job = { job_id: "failed-backtest", kind: "backtest", status: "FAILED", error: "market data unavailable" }
    const view = render(<LocaleProvider initialLocale="en"><JobBanner job={job} /></LocaleProvider>)
    expect(screen.getByText("The backtest could not finish due to an unknown error.")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }))
    expect(screen.queryByText("The backtest could not finish due to an unknown error.")).toBeNull()
    view.rerender(<LocaleProvider initialLocale="en"><JobBanner job={{ ...job, job_id: "next-backtest" }} /></LocaleProvider>)
    expect(screen.getByText("The backtest could not finish due to an unknown error.")).toBeTruthy()
  })

  it("cancels an active job through the Host and disables stop while it stops", async () => {
    await initializeI18n("en")
    const host = stubOperations({ "job.cancel": () => ({ job_ref: "job_running", state: "cancelling" }) })
    const view = render(<LocaleProvider initialLocale="en"><JobBanner job={jobView({ job_ref: "job_running", kind: "backtest.start", state: "running",
      progress: { completed_units: 1, total_units: 4 } })} /></LocaleProvider>)
    expect(screen.getByText(/25%/)).toBeTruthy()
    expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "Stop" }))
    await waitFor(() => expect(host.operations()).toEqual(["job.cancel"]))
    expect(host.calls[0].args.job_ref).toBe("job_running")
    expect(String(host.calls[0].args.idempotency_key)).toMatch(/^cancel-/)
    view.rerender(<LocaleProvider initialLocale="en"><JobBanner job={jobView({ job_ref: "job_running", kind: "backtest.start", state: "cancelling" })} /></LocaleProvider>)
    expect((screen.getByRole("button", { name: "Stop" }) as HTMLButtonElement).disabled).toBe(true)
  })

  it("shows why a cancel request failed", async () => {
    await initializeI18n("en")
    stubOperations({ "job.cancel": () => { throw new Error("job_not_found") } })
    render(<LocaleProvider initialLocale="en"><JobBanner job={jobView({ job_ref: "job_gone", kind: "data.prepare", state: "running" })} /></LocaleProvider>)
    fireEvent.click(screen.getByRole("button", { name: "Stop" }))
    expect(await screen.findByRole("alert")).toBeTruthy()
  })
})

describe("jobView", () => {
  it("maps Host job states and kinds onto the banner", () => {
    expect(jobView({ job_ref: "a", kind: "backtest.start", state: "completed", result: { run_id: "run-1" } }))
      .toMatchObject({ job_id: "a", kind: "backtest", status: "COMPLETE", run_id: "run-1" })
    expect(jobView({ job_ref: "b", kind: "strategy.install", state: "unknown", failure: failure("task_process_lost") }))
      .toMatchObject({ kind: "install", status: "FAILED", error: "task_process_lost" })
    expect(jobView({ job_ref: "c", state: "cancelled" }, "data")).toMatchObject({ kind: "data", status: "STOPPED" })
  })
})

it("shows Kalshi coverage with the existing failure classification", async () => {
  await initializeI18n("zh-CN")
  const shortage = { ...failure("market_data_insufficient"), parameters: {
    venue: "KALSHI", instrument_id: "UNI-USD-PERP.KALSHI", earliest_bar: "2026-09-30T15:39:00Z",
    requested_start: "2026-08-13T00:00:00Z", requested_end: "2026-11-11T00:00:00Z",
    available_start: "2026-09-30T15:39:00Z", available_end: "2026-11-11T00:00:00Z",
    missing_intervals: [{ start: "2026-08-13T00:03:00Z", end: "2026-09-30T15:36:00Z" }],
    missing_interval_count: "1", suggested_days: "41",
  } }
  render(<LocaleProvider initialLocale="zh-CN"><JobBanner job={{ job_id: "kalshi-coverage", kind: "backtest", status: "FAILED", error: shortage.code, failure: shortage }} /></LocaleProvider>)
  expect(screen.getByText(/Kalshi 的 UNI.*2026-09-30/)).toBeTruthy()
  expect(screen.getByRole("region", { name: "本次请求的行情覆盖详情" }).textContent).toContain("41 个完整天")
  fireEvent.click(screen.getByRole("button", { name: "关闭" }))
  expect(screen.queryByRole("region")).toBeNull()
})
