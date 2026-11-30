import { describe, expect, it } from "vitest"
import { initializeI18n } from "../../../i18n"
import en from "../../../i18n/locales/en.json"
import ko from "../../../i18n/locales/ko.json"
import zhCN from "../../../i18n/locales/zh-CN.json"
import zhTW from "../../../i18n/locales/zh-TW.json"
import type { VenueAvailabilityItem, VenuePurpose } from "../../../model/types"
import { brokerToCryptoBacktest, hardRunReason, runClosed, runClosedText, runModeClosedText } from "./venueReasons"

const locales = [en, ko, zhCN, zhTW]

describe("venue reasons", () => {
  it("translates the session-dependent reason and the broker-to-crypto backtest note", () => {
    for (const locale of locales) {
      expect(locale.strategies.venueReasons.session_dependent_strategy.length).toBeGreaterThan(0)
      expect(locale.strategies.venueReasons.session_hours_mismatch.length).toBeGreaterThan(0)
      expect(locale.strategies.backtestSessionDiffers.length).toBeGreaterThan(0)
    }
    expect(zhCN.strategies.backtestSessionDiffers).toContain("日线收盘时间与交易时段可能不同")
  })

  it("keeps the one-mode hint and the deploy guidance in every locale", () => {
    expect(en.strategies.venueOtherModeOpen).toBe("{{mode}} is still available.")
    expect(zhCN.strategies.venueOtherModeOpen).toBe("{{mode}}仍可用。")
    expect(zhTW.strategies.venueOtherModeOpen).toBe("{{mode}}仍可用。")
    expect(ko.strategies.venueOtherModeOpen).toContain("{{mode}}")
    expect(en.strategies.venueModeBlockedHint).toBe("Choose another exchange, or use {{mode}}.")
    expect(zhCN.strategies.venueModeBlockedHint).toBe("可改选其他交易所，或使用{{mode}}。")
    expect(zhTW.strategies.venueModeBlockedHint).toBe("可改選其他交易所，或使用{{mode}}。")
    expect(ko.strategies.venueModeBlockedHint).toContain("{{mode}}")
    for (const locale of locales) {
      expect(locale.strategies.venueOtherModeOpen.length).toBeGreaterThan(0)
      expect(locale.strategies.venueModeBlockedHint.length).toBeGreaterThan(0)
    }
  })

  const purpose = (code: string, parameters: Record<string, unknown> = {}, ok: boolean | null = false): VenuePurpose =>
    ({ ok, reasons: [{ code, parameters }] })
  const row = (runDemo: VenuePurpose, runLive: VenuePurpose): VenueAvailabilityItem =>
    ({ venue: "OKX", source: "declared", backtest: { ok: true, reasons: [] }, run_demo: runDemo, run_live: runLive })

  it("closes a run mode only for a hard reason and names the instrument", async () => {
    await initializeI18n("zh-CN")
    const missing = purpose("instrument_not_listed", { mode: "demo", instrument_ids: ["HYPE-USDT-SWAP.OKX"] }, null)
    expect(hardRunReason(missing)?.code).toBe("instrument_not_listed")
    expect(runModeClosedText(missing)).toBe("该交易所（模拟盘）没有上线 HYPE-USDT-SWAP.OKX。")
    for (const code of ["known_gap", "oms_hedging_unsupported", "session_dependent_strategy", "session_hours_mismatch", "venue_not_supported"]) {
      expect(hardRunReason(purpose(code, { mode: "live", message: "gap" }))?.code).toBe(code)
    }
    for (const code of ["listing_pending", "listing_unavailable", "order_lookup_unverified"]) {
      expect(hardRunReason(purpose(code, { mode: "demo" }))).toBeUndefined()
      expect(runModeClosedText(purpose(code, { mode: "demo" }, null))).toBeUndefined()
    }
  })

  it("says the other mode is still available when only one run mode is hard-closed", async () => {
    await initializeI18n("zh-CN")
    const demoMissing = row(
      purpose("instrument_not_listed", { mode: "demo", instrument_ids: ["HYPE-USDT-SWAP.OKX"] }, null),
      { ok: true, reasons: [] },
    )
    expect(runClosed(demoMissing)).toBe(false)
    expect(runClosedText(demoMissing)).toBe("该交易所（模拟盘）没有上线 HYPE-USDT-SWAP.OKX。 实盘仍可用。")
    const liveMissing = row(
      { ok: true, reasons: [] },
      purpose("instrument_not_listed", { mode: "live", instrument_ids: ["HYPE-USDT-SWAP.OKX"] }, false),
    )
    expect(runClosed(liveMissing)).toBe(false)
    expect(runClosedText(liveMissing)).toContain("（实盘）")
    expect(runClosedText(liveMissing)).toContain("模拟盘仍可用")
    const both = row(
      purpose("instrument_not_listed", { mode: "demo", instrument_ids: ["HYPE-USDT-SWAP.OKX"] }),
      purpose("known_gap", { mode: "live", message: "无实时 K 线" }),
    )
    expect(runClosed(both)).toBe(true)
    expect(runClosedText(both)).toBe("该交易所（模拟盘）没有上线 HYPE-USDT-SWAP.OKX。")
    const pending = row(purpose("listing_pending", { mode: "demo" }, null), { ok: true, reasons: [] })
    expect(runClosedText(pending)).toBe("正在读取该交易所（模拟盘）的品种清单…")
    expect(runClosedText(pending)).not.toContain("仍可用")
  })

  it("explains the Intel Mac limit while keeping Coinbase backtests available in all four languages", async () => {
    const messages: string[] = []
    for (const locale of ["zh-CN", "zh-TW", "en", "ko"] as const) {
      await initializeI18n(locale)
      const closed = purpose("known_gap", { venue: "COINBASE_INTL", capability: "coinbase_sdk_intel_mac" })
      const text = runModeClosedText(closed)!
      expect(text).toContain("Intel Mac")
      expect(text).not.toContain("known_gap")
      expect(text.length).toBeGreaterThan(10)
      messages.push(text)
    }
    expect(new Set(messages).size).toBe(4)
  })

  it("warns only when a broker benchmark is backtested on a crypto venue", () => {
    expect(brokerToCryptoBacktest({ asset_class: "broker" }, { asset_class: "crypto" })).toBe(true)
    expect(brokerToCryptoBacktest({ asset_class: "broker" }, { asset_class: "broker" })).toBe(false)
    expect(brokerToCryptoBacktest({ asset_class: "crypto" }, { asset_class: "crypto" })).toBe(false)
    expect(brokerToCryptoBacktest(undefined, { asset_class: "crypto" })).toBe(false)
  })
})
