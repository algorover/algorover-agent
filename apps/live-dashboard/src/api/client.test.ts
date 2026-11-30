import { beforeAll, describe, expect, it, vi } from "vitest"
import { errorMessage, failureMessage } from "./client"
import { callOperation, OperationCancelled, OperationError } from "./operations"
import { initializeI18n } from "@/i18n"

describe("failure messages", () => {
  beforeAll(async () => { await initializeI18n("zh-CN") })

  it("distinguishes a missing live instrument lookup from other capability failures", () => {
    const parameters = { capability: "live_instrument_lookup" }
    expect(failureMessage({ code: "venue_capability_insufficient", parameters }, "无法部署"))
      .toBe("当前 Runtime 无法核验该交易所的实盘合约。")
    expect(failureMessage({ code: "venue_capability_insufficient", parameters: { capability: "order_type" } }, "无法部署"))
      .toBe("该交易所账户不支持此策略所需的功能。")
    expect(failureMessage({ code: "venue_listing_unavailable", parameters }, "无法部署"))
      .toBe("无法读取该交易所的交易对列表。请检查网络后重试。")
  })

  it("names who holds the account's slot and its real state", () => {
    const refused = (holders?: Array<{ instance_id: string; strategy: string; state: string }>) => failureMessage(
      { code: "instance_limit_reached", parameters: { limit: 1, instance_ids: (holders ?? []).map((item) => item.instance_id), ...(holders ? { holders } : {}) } }, "失败")
    const failed = refused([{ instance_id: "si_1", strategy: "powerx", state: "failed" }])
    expect(failed).toContain("「powerx」已失败但仍占用名额")
    expect(failed).toContain("停止这个失败的策略")
    expect(failed).not.toContain("正在运行")
    expect(refused([{ instance_id: "si_1", strategy: "powerx", state: "running" }])).toContain("「powerx」仍在运行或尚未停止")
    expect(refused([{ instance_id: "si_1", strategy: "a", state: "failed" }, { instance_id: "si_2", strategy: "b", state: "running" }])).toContain("「a、b」仍在运行")
    // An older engine sends no holders.
    expect(refused()).toContain("停止占用名额的策略")
  })

  it("translates operation failure codes and falls back to the upper-case Marketplace copy", () => {
    expect(errorMessage(new OperationError("strategy_in_use"), "失败")).toBe("删除前请先停止该策略正在运行的实例。")
    expect(errorMessage(new OperationError("strategy_has_exposure"), "失败")).toBe("该策略已停止的实例在交易所仍有持仓或挂单。请先在实盘监控中平掉或接管，再删除策略。")
    expect(errorMessage(new OperationError("version_unavailable"), "失败")).toBe("该版本已不可用，请刷新目录并选择当前版本。已安装策略未被更改。")
    // An internal fault has no text of its own but still names its code.
    expect(errorMessage(new OperationError("job_store_corrupt"), "失败")).toBe("失败 （错误码：job_store_corrupt）")
    expect(errorMessage(new Error("plain"), "失败")).toBe("失败")
    expect(errorMessage(new OperationCancelled(), "失败")).toBe("已取消。")
  })

  it("says what blocks a strategy update: the instances still using it, or the account that could not be read", () => {
    const inUse = failureMessage({ code: "strategy_in_use", parameters: { action: "update", count: 2, instances: [
      { venue: "BINANCE", mode: "demo", state: "failed" }, { venue: "OKX", mode: "live", state: "stopping" }] } }, "安装失败")
    expect(inUse).toBe("该策略还有 2 个实例未停止：BINANCE 模拟盘（失败）、OKX 实盘（停止中）。请先在实盘监控中停止它们，再更新策略；显示“失败”的实例仍在占用，同样需要停止。")
    expect(failureMessage({ code: "trading_service_unavailable", parameters: { action: "update", venue: "DYDX", mode: "live", process: "running" } }, "安装失败"))
      .toBe("暂时无法确认该策略是否在使用：读不到 DYDX 实盘 交易账户的状态。请稍后重试；如果实盘监控显示该账户的引擎异常，请先重启引擎。")
    expect(failureMessage({ code: "trading_service_unavailable", parameters: { action: "update" } }, "安装失败"))
      .toBe("暂时无法确认该策略是否在使用：交易服务没有应答。请稍后重试。")
    // Without the update parameters both codes keep their own text (removal, and a service that is down).
    expect(failureMessage({ code: "strategy_in_use", parameters: {} }, "失败")).toBe("删除前请先停止该策略正在运行的实例。")
    expect(failureMessage({ code: "trading_service_unavailable" }, "失败")).toBe("交易服务未运行。")
    // What is left of the local refusal is a name conflict: it no longer blames the Marketplace.
    expect(failureMessage({ code: "strategy_install_rejected" }, "安装失败")).toBe("未安装：本机已有同名的其他策略。请先删除或重命名它，再重新安装。")
  })

  it("words a saved key that failed the deploy preflight with what the check found", () => {
    expect(failureMessage({ code: "credential_check_failed", parameters: { venue: "GATEIO", mode: "demo", result: "permission_missing",
      venue_code: "FORBIDDEN", missing: ["futures"] } }, "无法部署"))
      .toBe("已保存的凭证未通过检查：API Key 缺少所需权限 (GATEIO FORBIDDEN)。请在凭证页修正后重新部署。")
    expect(failureMessage({ code: "credential_check_failed", parameters: { venue: "OKX", mode: "live", result: "authentication_failed" } }, "无法部署"))
      .toBe("已保存的凭证未通过检查：交易所拒绝了该 API Key。请在凭证页修正后重新部署。")
    expect(failureMessage({ code: "credential_check_failed", parameters: {} }, "无法部署")).toContain("已保存的凭证未通过检查：")
  })

  it("shows market resolution instead of the generic start fallback", () => {
    const message = failureMessage({ code: "market_resolution", parameters: {}, diagnostic_id: null }, "无法启动操作")
    expect(message).toContain("市场解析失败")
    expect(message).not.toContain("诊断编号")
  })

  it("keeps the fallback for unknown codes and adds the diagnostic reference", () => {
    const diagnosticId = "diag_0123456789abcdef0123456789abcdef"
    const message = errorMessage(new OperationError("new_owner_failure", { code: "new_owner_failure", diagnostic_id: diagnosticId }), "操作失败")
    expect(message).toContain("操作失败")
    expect(message).toContain("错误码：new_owner_failure")
    expect(message).toContain(`诊断编号：${diagnosticId}`)
  })

  it("shows the diagnostic reference of a request the Host refused", async () => {
    const diagnosticId = "diag_0123456789abcdef0123456789abcdef"
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: { code: "schema_validation", diagnostic_id: diagnosticId } }), { status: 400 })))
    const failure = await callOperation("trading.instance.start", {}).catch((error: unknown) => error)
    const message = errorMessage(failure, "无法部署策略")
    expect(message).toContain("错误码：schema_validation")
    expect(message).toContain(`诊断编号：${diagnosticId}`)
    vi.unstubAllGlobals()
  })

  it("names a request that never reached the Host instead of the browser's English error", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch") }))
    const failure = await callOperation("backtest.run.start", {}).catch((error: unknown) => error)
    expect(failure).toBeInstanceOf(OperationError)
    expect(errorMessage(failure, "无法启动回测")).toBe("无法连接本机 AlgoRover 服务，请确认它仍在运行后重试。")
    vi.unstubAllGlobals()
  })

  it("names the account position mode when it does not match the strategy", () => {
    const message = failureMessage({
      code: "position_mode_mismatch",
      parameters: { venue: "OKX", required: "hedge", actual: "one_way", mode: "demo" },
    }, "失败")
    expect(message).toBe("OKX 账户当前是单向持仓，该策略需要双向持仓。")
  })

  it("tells the user what to do for each reason the position mode cannot be read", () => {
    const message = (code: string) => failureMessage({ code, parameters: { venue: "BITGET", mode: "demo", detail: "bitget_error_25620" } }, "失败")
    expect(message("position_mode_permission_denied")).toContain("BITGET API Key 没有读取账户设置的权限")
    expect(message("position_mode_account_unsupported")).toContain("统一账户")
    expect(message("position_mode_account_switching")).toContain("切换完成后")
    expect(message("position_mode_permission_denied")).not.toContain("bitget_error")
    expect(message("position_mode_permission_denied")).not.toContain("稍后重试")
  })

  it("names a netting-only venue when a hedging preset is refused", () => {
    const message = failureMessage({
      code: "venue_capability_insufficient",
      parameters: { venue: "BITGET", capability: "oms_type", required: "HEDGING", available: "NETTING", mode: "demo" },
    }, "失败")
    expect(message).toBe("BITGET 只支持净仓，不能按该策略要求的独立多空仓位运行。")
  })

  it("shows the download quota usage and reset times carried by a failed install", () => {
    const period = (limit: number, used: number, resets_at: string) => ({ limit, used, resets_at })
    const message = failureMessage({ code: "download_quota_exceeded", parameters: {
      retry_after: 3600,
      limiting_scopes: ["network", "live_user"],
      quotas: {
        network: { daily: period(20, 20, "2026-08-21T00:00:00Z"), monthly: period(100, 42, "2026-09-01T00:00:00Z") },
        live_user: { daily: period(20, 19, "2026-08-21T00:00:00Z"), monthly: period(100, 100, "2026-09-01T00:00:00Z") },
      },
    } }, "安装失败")
    expect(message).toContain("20/20")
    expect(message).toContain("19/20")
    expect(message).toContain("2026-09-01T00:00:00Z")
    expect(message).toContain("3600")
    expect(failureMessage({ code: "download_quota_exceeded" }, "安装失败")).toBe("策略下载额度已用尽。")
  })

  it("names the wait a rate limit carries, and says later only without one", () => {
    expect(failureMessage({ code: "rate_limited", parameters: { retry_after: 41 } }, "失败"))
      .toBe("请求过于频繁。 请在 41 秒后重试。")
    expect(failureMessage({ code: "rate_limited" }, "失败")).toBe("请求过于频繁，请稍后再试。")
    expect(failureMessage({ code: "rate_limited", parameters: { retry_after: "41" } }, "失败")).toBe("请求过于频繁，请稍后再试。")
  })
})
