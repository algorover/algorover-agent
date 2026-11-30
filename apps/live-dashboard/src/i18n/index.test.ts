import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { describe, expect, it } from "vitest"
import en from "./locales/en.json"
import ko from "./locales/ko.json"
import zhCN from "./locales/zh-CN.json"
import zhTW from "./locales/zh-TW.json"
import { initializeI18n, normalizeSupportedLocale, resolveLocale } from "./index"

const leafKeys = (value: unknown, prefix = ""): string[] => Object.entries(value as Record<string, unknown>).flatMap(([key, item]) => {
  const path = prefix ? `${prefix}.${key}` : key
  return item && typeof item === "object" ? leafKeys(item, path) : [path]
})

describe("locale contract", () => {
  it("matches the repository-wide normalization fixture", () => {
    const cases = JSON.parse(readFileSync(resolve(process.cwd(), "../../contracts/fixtures/i18n/locale-cases.json"), "utf8")) as Array<{ input: unknown; normalized: string | null }>
    for (const item of cases) expect(normalizeSupportedLocale(item.input)).toBe(item.normalized)
  })

  it("uses query, server, saved, browser, then English and skips stale server for present invalid query", () => {
    expect(resolveLocale({ queryLanguage: "zh-HK", queryLanguagePresent: true, serverLanguage: "ko", savedLanguage: "en", browserLanguages: [] })).toBe("zh-TW")
    expect(resolveLocale({ queryLanguage: "ja-JP", queryLanguagePresent: true, serverLanguage: "ko", savedLanguage: "zh-CN", browserLanguages: [] })).toBe("zh-CN")
    expect(resolveLocale({ queryLanguage: null, queryLanguagePresent: false, serverLanguage: "ko", savedLanguage: "zh-CN", browserLanguages: [] })).toBe("ko")
    expect(resolveLocale({ queryLanguage: "auto", queryLanguagePresent: true, serverLanguage: "ko", savedLanguage: null, browserLanguages: ["zh-Hant"] })).toBe("zh-TW")
    expect(resolveLocale({ queryLanguage: "fr", queryLanguagePresent: true, serverLanguage: "ko", savedLanguage: null, browserLanguages: ["ja"] })).toBe("en")
  })

  it("keeps every translation resource complete and non-empty", () => {
    const baseline = leafKeys(en).sort()
    for (const resource of [ko, zhCN, zhTW]) {
      expect(leafKeys(resource).sort()).toEqual(baseline)
      for (const key of baseline) {
        const value = key.split(".").reduce<unknown>((current, part) => (current as Record<string, unknown>)[part], resource)
        expect(typeof value === "string" && value.length > 0).toBe(true)
      }
    }
  })

  it("formats the strategy name and Pro Trader in each redemption locale", async () => {
    const i18n = await initializeI18n("en")
    const names = { name: "Alpha", agent: "Emma" }
    expect(i18n.getFixedT("en")("marketplace.redeem.strategyLine", names)).toBe("Alpha · Pro Trader: Emma")
    expect(i18n.getFixedT("zh-CN")("marketplace.redeem.strategyLine", names)).toBe("「Alpha」· 策略达人：Emma")
    expect(i18n.getFixedT("zh-TW")("marketplace.redeem.strategyLine", names)).toBe("「Alpha」· 策略達人：Emma")
    expect(i18n.getFixedT("ko")("marketplace.redeem.strategyLine", names)).toBe("Alpha · 전략 전문가: Emma")
  })

  it("provides localized download quota copy for every supported locale", () => {
    for (const resource of [en, ko, zhCN, zhTW]) {
      expect(resource.errors.codes.DOWNLOAD_QUOTA_EXCEEDED.length).toBeGreaterThan(0)
      expect(resource.errors.codes.DOWNLOAD_QUOTA_UNAVAILABLE.length).toBeGreaterThan(0)
      expect(resource.errors.quota.usage).toContain("{{dailyReset}}")
      expect(resource.errors.quota.usage).toContain("{{monthlyReset}}")
      expect(resource.errors.quota.scopes.network.length).toBeGreaterThan(0)
      expect(resource.errors.quota.scopes.live_user.length).toBeGreaterThan(0)
    }
  })

  it("explains every failure code a Live operation can return", () => {
    // Faults of AlgoRover itself: the user sees the generic message and the diagnostic reference.
    const internal = new Set([
      "arguments_invalid", "command_not_found", "idempotency_key_invalid", "idempotency_key_required",
      "job_kind_invalid", "job_owner_scope_invalid", "job_progress_invalid",
      "job_result_invalid", "job_store_corrupt", "job_store_invalid", "owner_output_contract_violation",
      "protocol_invalid_message", "read_only_connection", "runtime_identity_invalid",
      "unknown_request",
    ])
    const inventory = JSON.parse(readFileSync(resolve(process.cwd(), "../../contracts/mcp-operation/v1/examples/operation-inventory.json"), "utf8")) as {
      payload: { operations: Array<{ profiles: string[]; failure_codes: string[] }> }
    }
    const codes = new Set(inventory.payload.operations.filter((operation) => operation.profiles.includes("live"))
      .flatMap((operation) => operation.failure_codes).filter((code) => !internal.has(code)))
    for (const resource of [en, ko, zhCN, zhTW]) {
      const translated = resource.errors.codes as Record<string, string>
      for (const code of codes) expect(translated[code] ?? translated[code.toUpperCase()], code).toBeTruthy()
    }
  })
})
