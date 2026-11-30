// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from "vitest"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { initializeI18n, supportedLocales } from "../../i18n"
import { blockedOrderText, instanceNoticeLines, reasonLabel, reasonText, reconcileProblemHint, reconcileProblemText, riskActivityText } from "./statusText"
import { activityTypes, applyEvent, applySnapshot, emptyTradingState } from "./store"
import type { Instance, Intent, Snapshot } from "./store"
import { InstanceCard } from "./TradingPage"

const BTC = "BTCUSDT-PERP.BINANCE"
const SOL = "SOLUSDT-PERP.BINANCE"
const instance = (): Instance => ({
  instance_id: "si_notice", strategy: { slug: "probe", version: "1" }, mode: "demo",
  desired: { state: "running" }, instruments: [BTC, SOL],
  actual: { state: "running", reason: null, since: "", actions: [] },
  risk: { mode: "normal", reasons: [], restrictions: [] },
})

beforeEach(async () => { await initializeI18n("zh-CN") })

describe("reason texts", () => {
  it("explains an expired close in Chinese without claiming the account is flat", () => {
    const text = reasonText("flatten_wait_timeout")
    const markup = renderToStaticMarkup(createElement("p", null, text))
    expect(markup).toContain("本次请求已停止，不会自动补发平仓单")
    expect(markup).toContain("账户仍待核对")
    expect(markup).toContain("确认空仓且无挂单和未决订单后")
    expect(markup).not.toContain("flatten_wait_timeout")
  })

})

describe("the existing instance notice", () => {
  it("says why a connect failed and that an empty futures account needs funds", () => {
    expect(reasonText("connection_failed", { cause: "authentication_failed" }))
      .toBe("无法连接交易所。 交易所拒绝了 API Key（Key 无效、IP 不在白名单或缺少合约权限），请做一次凭证检查确认是哪一项。");
    expect(reasonText("connection_failed", { cause: "no_answer" })).toContain("没有响应");
    expect(reasonText("connection_failed")).toBe("无法连接交易所。");
    expect(reasonText("connection_failed", { cause: "network_unreachable" })).toContain("VPN");
    expect(reasonText("connection_failed", { cause: "network_unreachable", via_company_proxy: true })).toContain("可在个人中心关闭开发模式");
    expect(reasonText("connection_failed", { cause: "no_answer", via_company_proxy: true })).toContain("可在个人中心关闭开发模式");
    expect(reasonText("connection_failed", { cause: "authentication_failed", via_company_proxy: true })).toContain("API Key");
    expect(reasonText("starting_capital_insufficient", { currency: "USDT", venue: "BINANCE", reason: "balance_empty" }))
      .toBe("交易所合约账户里没有可用的 USDT，策略未启动。请先把资金划转到合约账户，再点重试。");
  });

  it("does not send a spot account to a futures transfer when its balance is empty", () => {
    const spot = reasonText("starting_capital_insufficient",
      { currency: "USDT", venue: "UPBIT", reason: "balance_empty", account_type: "CASH" });
    expect(spot).toBe("交易所现货账户里没有可用的 USDT，策略未启动。请确认现货账户里有所选交易对计价币 USDT 的可用余额，再点重试。");
    expect(spot).not.toContain("合约");
    expect(reasonText("starting_capital_insufficient",
      { currency: "USDT", venue: "BINANCE", reason: "balance_empty", account_type: "MARGIN" })).toContain("合约账户");
  });

  it("renders multiple reasons in one existing notice and keeps backend actions", () => {
    const current = instance()
    current.risk = { mode: "reduce_only", restrictions: [{ scope: BTC, mode: "reduce_only" }],
      reasons: [{ code: "market_data_stale", scope: BTC }, { code: "order_unresolved", scope: BTC }] }
    current.actual.actions = [{ action: "stop", operation: "trading.instance.stop", arguments: {},
      requires_confirmation: true, danger: "normal" }]
    const snapshot: Snapshot = { trading_account_key: "account", venue: "BINANCE", mode: "demo", seq: 1,
      engine: { state: "ready", reason: null, since: "", actions: [] }, instances: [current], exposures: [], open_intents: [] }
    const account = applySnapshot(emptyTradingState, snapshot).accounts.account
    const markup = renderToStaticMarkup(createElement(InstanceCard, { instance: current, account,
      name: "probe", names: () => "probe", busy: "", onRun: () => { throw new Error("Static rendering cannot execute actions") } }))
    const document = new DOMParser().parseFromString(markup, "text/html")
    expect(document.querySelectorAll(".runtime-warning")).toHaveLength(1)
    expect(document.querySelector(".runtime-warning")?.textContent).not.toContain("已有开仓挂单仍可能成交")
    expect(document.querySelector(".runtime-warning")?.textContent).toContain("行情数据延迟")
    expect(document.querySelector(".runtime-warning")?.textContent).toContain("订单结果仍未知")
    expect([...document.querySelectorAll("button")].map((button) => button.textContent)).toEqual(["停止（保留持仓）", "运行日志"])
  })

  it("stays quiet for a running strategy without a current restriction", () => {
    expect(instanceNoticeLines(instance())).toEqual([])
  })

  it("says what a waiting strategy waits for once, while the engine's header explains the failed connect", () => {
    const current = instance()
    current.actual = { state: "pending", reason: null, since: "", actions: [] }
    const connecting = { state: "connecting", since: "", actions: [], reason: { code: "connection_failed",
      parameters: { cause: "permission_missing", startup_attempts: 2, startup_limit: 3 } } }
    expect(instanceNoticeLines(current, connecting)).toEqual(["等待交易所连接恢复后启动。"])
    expect(instanceNoticeLines(current, { ...connecting, state: "connecting", reason: null })).toEqual(["策略正在等待启动或恢复，暂未进行策略交易。"])
    expect(instanceNoticeLines(current, { ...connecting, state: "ready" })).toEqual(["策略正在等待启动或恢复，暂未进行策略交易。"])
    expect(instanceNoticeLines(current)).toEqual(["策略正在等待启动或恢复，暂未进行策略交易。"])
  })
})

describe("a failed connect's retries", () => {
  it("distinguishes Coinbase permissions from synchronization in the startup message", () => {
    expect(reasonText("account_unavailable")).toContain("未能确认交易账户状态")
    expect(reasonText("startup_incomplete", { cause: "permission_missing" })).toContain("缺少交易所需的权限")
    expect(reasonText("startup_incomplete", { cause: "permission_info_unavailable" })).toContain("未确认这把 API Key 的交易权限")
    expect(reasonText("startup_incomplete", { cause: "coinbase_sync_pending" })).toContain("交易权限已确认")
  })

  const engine = (attempts: number, state = "connecting") => ({ state, since: "", actions: [], reason: { code: "connection_failed",
    parameters: { cause: "permission_missing", startup_attempts: attempts, startup_limit: 3, detail: "FORBIDDEN" } } })

  it("counts the attempts beside the reason while retrying, and says when it stopped", () => {
    expect(reasonLabel(engine(2))).toBe("无法连接交易所。 API Key 缺少交易所需的权限，请在交易所开通后重新检测。 · 第 2/3 次连接失败，正在自动重试 (FORBIDDEN)")
    expect(reasonLabel(engine(3, "failed"))).toContain("已停止重试")
    expect(reasonLabel(engine(3))).toContain("正在自动重试")
    expect(reasonLabel(engine(4, "syncing"))).toContain("正在自动重试")
    expect(reasonLabel(engine(4, "syncing"))).not.toContain("4/3")
    const plain = { state: "connecting", since: "", actions: [], reason: { code: "connection_failed", parameters: { cause: "permission_missing" } } }
    expect(reasonLabel(plain)).toBe("无法连接交易所。 API Key 缺少交易所需的权限，请在交易所开通后重新检测。")
  })

  it.each(supportedLocales)("does not claim retries stopped while reconnecting in %s", async (locale) => {
    await initializeI18n(locale)
    const reconnecting = reasonLabel(engine(4, "syncing"))
    expect(reconnecting).not.toBe(reasonLabel(engine(4, "failed")))
    expect(reconnecting).not.toMatch(/trading\.|\{\{|4\/3/)
    // Display functions must not modify the backend state, the recovery action or the retry parameters.
    const state = engine(4)
    const before = JSON.stringify(state)
    reasonLabel(state)
    expect(JSON.stringify(state)).toBe(before)
  })

  it("explains different restrictions per market and keeps unresolved reasons after reconnection", () => {
    const current = instance()
    current.risk = { mode: "halted", restrictions: [{ scope: BTC, mode: "reduce_only" }, { scope: SOL, mode: "halted" }],
      reasons: [{ code: "order_unresolved", scope: BTC }, { code: "instrument_not_trading", scope: SOL }] }
    const order: Intent = { intent_id: "opening", instance_id: current.instance_id, instrument_id: BTC, state: "accepted", reduce_only: 0 }
    const text = instanceNoticeLines(current, undefined, [order]).join("\n")
    expect(text).toContain("BTCUSDT Perp：当前仅允许减仓和撤单")
    expect(text).toContain("SOLUSDT Perp：策略下单、改单和撤单均已暂停")
    expect(text).toContain("已有开仓挂单仍可能成交")
    const others: Intent[] = [
      { ...order, reduce_only: 1 }, { ...order, state: "submitting" }, { ...order, state: "unresolved" },
      { ...order, instance_id: "another" }, { ...order, instrument_id: SOL },
    ]
    for (const excluded of others) {
      expect(instanceNoticeLines(current, undefined, [excluded])).not.toContain("已有开仓挂单仍可能成交。")
    }
    expect(instanceNoticeLines(current, undefined, [{ ...order, state: "partially_filled", reduce_only: false }]))
      .toContain("已有开仓挂单仍可能成交。")
    expect(text).toContain("系统持续核实订单")
    current.risk = { mode: "reduce_only", restrictions: [{ scope: BTC, mode: "reduce_only" }],
      reasons: [{ code: "order_unresolved", scope: BTC }] }
    expect(instanceNoticeLines(current).join("\n")).not.toContain("SOLUSDT")
    expect(instanceNoticeLines(current).join("\n")).toContain("系统持续核实订单")
  })

  it("merges the stopping risk with the actual stop process and retains the blocking reason", () => {
    const current = instance()
    current.desired = { state: "stopped", stop_policy: "flatten" }
    current.actual = { state: "flattening", since: "", actions: [],
      reason: { code: "waiting_for_connection", parameters: { step: "confirm", attempts: 0 } } }
    current.risk = { mode: "halted", restrictions: [{ scope: BTC, mode: "halted" }],
      reasons: [{ code: "strategy_stopping", scope: "*" }] }
    const lines = instanceNoticeLines(current)
    expect(lines[0]).toContain("停止并平仓处理中")
    expect(lines.join("\n")).toContain("等待交易所连接")
    expect(lines.join("\n")).not.toContain("策略正在停止。")
    expect(lines.join("\n")).not.toContain("仅允许减仓")
  })

  it("says that the strategy stopped while the exchange holds its close orders, and names the markets", () => {
    const current = instance()
    current.desired = { state: "stopped", stop_policy: "flatten" }
    current.actual = { state: "stopped", since: "", actions: [],
      reason: { code: "close_pending", parameters: { detail: "IWM:ARCA.ALPACA, SPY:ARCA.ALPACA" } } }
    const lines = instanceNoticeLines(current)
    const text = lines.join("\n")
    expect(text).toContain("平仓单已被交易所接受")
    expect(text).toContain("成交前持仓仍在")
    expect(text).toContain("不会撤单或重发")
    expect(text).toContain("(IWM:ARCA.ALPACA, SPY:ARCA.ALPACA)")
    // It is stopped, not an operation in progress: no stop progress and no retry wording.
    expect(text).not.toContain("停止并平仓处理中")
    expect(text).not.toContain("多次尝试")
  })

  it("uses backend recovery facts for retry exhaustion", () => {
    const current = instance()
    current.actual = { state: "failed", since: "", actions: [],
      reason: { code: "strategy_error", parameters: {} }, recovery: { mode: "manual", exhausted: true } }
    expect(instanceNoticeLines(current).join("\n")).toContain("自动重试已停止")
    current.actual.recovery = { mode: "automatic", exhausted: false }
    expect(instanceNoticeLines(current).join("\n")).toContain("系统会按重试规则尝试恢复")
  })

  it("keeps historical risk changes tied to their event-time state", () => {
    expect(riskActivityText({ mode: "normal", actual_state: "stopped", desired_state: "stopped" }, "策略"))
      .toBe("策略 风控：正常；策略仍已停止。")
    expect(riskActivityText({ mode: "normal" }, "策略")).toContain("不表示策略启动")
    expect(riskActivityText({ mode: "reduce_only", actual_state: "running", desired_state: "running" }, "策略"))
      .toContain("当时状态：运行中")
  })

  it("shows prejournal denials in activity without creating a current restriction", () => {
    expect(activityTypes.has("strategy.order_blocked")).toBe(true)
    expect(blockedOrderText({ instrument_id: BTC, operation: "submit", reason: "exposure_limit" }, "策略"))
      .toContain("下单被拦截：本次下单超过策略敞口上限")
    expect(instanceNoticeLines(instance())).toEqual([])
    // An order on one market refused because another market of the strategy is restricted names that market.
    expect(blockedOrderText({ instrument_id: SOL, operation: "submit", reason: "market_data_stale", blocking_instrument_id: BTC }, "策略"))
      .toContain("SOLUSDT Perp 下单被拦截：BTCUSDT Perp 受限")
    expect(reasonText("signal_instrument_order")).toContain("只用来看行情")
  })

  it("preserves restrictions when applying a risk event", () => {
    const current = instance()
    const snapshot: Snapshot = { trading_account_key: "account", venue: "BINANCE", mode: "demo", seq: 1,
      engine: { state: "ready", reason: null, since: "", actions: [] }, instances: [current], exposures: [], open_intents: [] }
    const state = applySnapshot(emptyTradingState, snapshot)
    const restrictions = [{ scope: BTC, mode: "reduce_only" }]
    const updated = applyEvent(state, { type: "event", trading_account_key: "account", seq: 2, ts: "",
      event_type: "instance.risk_changed", payload: { instance_id: current.instance_id, mode: "reduce_only",
        reasons: [{ code: "order_unresolved", scope: BTC }], restrictions } })
    expect(updated.accounts.account.instances[current.instance_id].risk.restrictions).toEqual(restrictions)
  })

  it("explains lapsed strategy access as reduce-only until a renewal clears it", () => {
    const current = instance()
    current.risk = { mode: "reduce_only", restrictions: [{ scope: "*", mode: "reduce_only" }],
      reasons: [{ code: "entitlement_expired", scope: "*" }] }
    expect(instanceNoticeLines(current)).toContain(
      "本策略全部标的：策略授权已到期，只能减仓或平仓，不能开新仓。 用新兑换码续期或管理员延长后自动解除。")
  })

  it.each(supportedLocales)("renders recovery explanations in %s", async (locale) => {
    await initializeI18n(locale)
    const current = instance()
    current.risk = { mode: "reduce_only", restrictions: [{ scope: BTC, mode: "reduce_only" }],
      reasons: [{ code: "strategy_state_unavailable", scope: "*" }, { code: "entitlement_expired", scope: "*" }] }
    const text = instanceNoticeLines(current).join("\n")
    expect(text).not.toContain("trading.")
    expect(text).not.toContain("strategy_state_unavailable")
    expect(text).not.toContain("entitlement_expired")
    expect(text).not.toContain("{{")
    expect(text).toContain("BTCUSDT")
  })
})

describe("an unhealthy reconciliation", () => {
  const problem = { step: "account_read", stage: "running", code: "network_unreachable", venue_code: null,
    detail: "HttpError: error sending request for url (https://www.okx.com/api/v5/account/balance)", diagnostic_ref: "0a1b2c3d" }

  it("names the step, the class, the exchange code and the reference", () => {
    expect(reconcileProblemText(problem)).toBe(
      "读取账户余额失败：无法连接交易所 · 诊断编号 0a1b2c3d（可在“运行日志 · 整个账户”中查到对应记录）")
    expect(reconcileProblemText({ ...problem, code: "venue_rate_limited", venue_code: "50011" }))
      .toContain("交易所限流 (50011)")
    expect(reconcileProblemText({ step: "connection", code: "execution_disconnected" })).toBe("下单连接失败：下单连接已断开。")
    expect(reconcileProblemHint(problem)).toBe("检查你的网络、VPN 或系统代理。")
    expect(reconcileProblemHint({ ...problem, via_company_proxy: true })).toContain("开发模式")
    expect(reconcileProblemText(undefined)).toBe("")
  })

  it.each(supportedLocales)("is translated in %s", async (locale) => {
    await initializeI18n(locale)
    for (const code of ["network_unreachable", "venue_rate_limited", "venue_unavailable", "authentication_failed"]) {
      for (const step of ["account_read", "report_query"]) {
        const text = reconcileProblemText({ ...problem, step, code })
        expect(text).not.toMatch(/trading\.|credentials\.|\{\{|account_read|report_query/)
        expect(text).not.toContain(code)
        expect(text).toContain("0a1b2c3d")
        expect(reconcileProblemHint({ ...problem, code })).not.toBe("")
      }
    }
  })

  it.each(supportedLocales)("translates the scoped read-only diagnostics in %s", async (locale) => {
    await initializeI18n(locale)
    for (const code of ["readonly_timeout", "readonly_account_unbound", "readonly_account_mismatch", "readonly_invalid_response", "readonly_query_failed"]) {
      const text = reconcileProblemText({ step: "account_snapshot", code, diagnostic_ref: "1234abcd" })
      expect(text).toContain("1234abcd")
      expect(text).not.toMatch(/readonly_|account_snapshot|trading\.|\{\{/)
    }
    // All four languages must distinguish "not verified yet" from "identity confirmed to differ".
    const unbound = reconcileProblemText({ step: "account_snapshot", code: "readonly_account_unbound" })
    const mismatch = reconcileProblemText({ step: "account_snapshot", code: "readonly_account_mismatch" })
    expect(unbound).not.toBe(mismatch)
  })
})
