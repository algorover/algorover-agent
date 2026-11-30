/* oxlint-disable react/only-export-components -- provider and its paired hook form one public module */
import { createContext, useContext, useMemo, useState, type ReactNode } from "react"
import i18n, { normalizeSupportedLocale, type SupportedLocale } from "./index"

const STORAGE_KEY = "algorover.language"
type LocaleContextValue = { resolvedLocale: SupportedLocale; applyLocale: (locale: SupportedLocale, source: "manual" | "automatic") => Promise<boolean>; applyAutomatic: () => Promise<boolean> }
const LocaleContext = createContext<LocaleContextValue | null>(null)

function browserLocale(): SupportedLocale {
  for (const candidate of [...(navigator.languages ?? []), navigator.language]) {
    const locale = normalizeSupportedLocale(candidate)
    if (locale) return locale
  }
  return "en"
}

export function LocaleProvider({ initialLocale, children }: { initialLocale: SupportedLocale; children: ReactNode }) {
  const [resolvedLocale, setResolvedLocale] = useState(initialLocale)
  const applyLocale = async (locale: SupportedLocale, source: "manual" | "automatic") => {
    try { await i18n.changeLanguage(locale) } catch (error) { console.error("language switch failed", error); return false }
    setResolvedLocale(locale)
    document.documentElement.lang = locale
    try {
      if (source === "manual") localStorage.setItem(STORAGE_KEY, locale)
      else localStorage.removeItem(STORAGE_KEY)
    } catch (error) { if (!(error instanceof DOMException && error.name === "SecurityError")) console.warn(error) }
    const url = new URL(window.location.href)
    url.searchParams.set("lang", source === "automatic" ? "auto" : locale)
    window.history.replaceState(window.history.state, "", url)
    return true
  }
  const value = useMemo(() => ({ resolvedLocale, applyLocale, applyAutomatic: () => applyLocale(browserLocale(), "automatic") }), [resolvedLocale])
  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>
}

export function useLocale() {
  const value = useContext(LocaleContext)
  if (!value) throw new Error("useLocale must be used inside LocaleProvider")
  return value
}
