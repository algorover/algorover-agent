import i18n from "i18next"
import { initReactI18next } from "react-i18next"
import en from "./locales/en.json"
import ko from "./locales/ko.json"
import zhCN from "./locales/zh-CN.json"
import zhTW from "./locales/zh-TW.json"

export const supportedLocales = ["en", "ko", "zh-CN", "zh-TW"] as const
export type SupportedLocale = typeof supportedLocales[number]
const hasControl = (value: string) => Array.from(value).some((character) => {
  const code = character.charCodeAt(0)
  return code <= 0x1f || (code >= 0x7f && code <= 0x9f)
})

export function normalizeSupportedLocale(value: unknown): SupportedLocale | null {
  if (typeof value !== "string") return null
  const candidate = value.trim()
  if (!candidate || candidate.length > 64 || hasControl(candidate)) return null
  const normalized = candidate.replaceAll("_", "-")
  try {
    const locale = new Intl.Locale(normalized)
    const language = locale.language.toLowerCase()
    if (language === "en") return "en"
    if (language === "ko") return "ko"
    if (language !== "zh") return null
    if (locale.script === "Hant" || ["TW", "HK", "MO"].includes(locale.region ?? "")) return "zh-TW"
    return "zh-CN"
  } catch { return null }
}

export function resolveLocale(options: {
  queryLanguage: string | null
  queryLanguagePresent: boolean
  serverLanguage: string | null
  savedLanguage: string | null
  browserLanguages: readonly string[]
}): SupportedLocale {
  if (options.queryLanguagePresent) {
    const query = normalizeSupportedLocale(options.queryLanguage)
    if (query) return query
  }
  const candidates = [
    ...(options.queryLanguagePresent ? [] : [options.serverLanguage]),
    options.savedLanguage,
    ...options.browserLanguages,
  ]
  for (const candidate of candidates) {
    const locale = normalizeSupportedLocale(candidate)
    if (locale) return locale
  }
  return "en"
}

export async function initializeI18n(locale: SupportedLocale) {
  if (i18n.isInitialized) {
    await i18n.changeLanguage(locale)
    return i18n
  }
  await i18n.use(initReactI18next).init({
    resources: { en: { translation: en }, ko: { translation: ko }, "zh-CN": { translation: zhCN }, "zh-TW": { translation: zhTW } },
    fallbackLng: "en",
    supportedLngs: [...supportedLocales],
    lng: locale,
    load: "currentOnly",
    interpolation: { escapeValue: false },
  })
  return i18n
}

export default i18n
