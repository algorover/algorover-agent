/** Display formatting of trading values (market names, amounts, prices, P&L, times). */

import { formatQuantity, normalizeLocale } from "@algorover/ui-kit"
import i18n from "../i18n"


const number = (value: string | number | null | undefined): number | null => {
	if (value === null || value === undefined || value === "") return null
	const parsed = Number(value)
	return Number.isFinite(parsed) ? parsed : null
}

export function amount(value: string | number | null | undefined, digits = 8): string {
	const parsed = number(value)
	return parsed === null ? "—" : parsed.toLocaleString(i18n.language, { maximumFractionDigits: digits })
}

/**
 * An order, fill or position quantity with what it counts: `130,835.9 SUI`, and for an exchange that
 * trades in contracts the coins first, `51.475 ETH (514.75 contracts)`. `unit` is the instrument's entry of
 * `market.quantity_units` or a backtest fill's `quantity_unit`; without one the plain number is shown.
 */
export function quantity(value: string | number | null | undefined, unit: unknown, digits = 8): string {
	return formatQuantity(value, unit, { locale: normalizeLocale(i18n.language),
		format: (item) => amount(item as string | number | null | undefined, digits) })
}

export function price(value: string | number | null | undefined): string {
	const parsed = number(value)
	if (parsed === null) return "—"
	return Math.abs(parsed) >= 1 || parsed === 0
		? parsed.toLocaleString(i18n.language, { maximumFractionDigits: 4 })
		: parsed.toLocaleString(i18n.language, { maximumSignificantDigits: 6 })
}

export function money(value: string | null | undefined): string {
	if (!value) return "—"
	const [figure, currency] = value.trim().split(/\s+/)
	const text = price(figure)
	return text === "—" ? value : currency ? `${text} ${currency}` : text
}

export function signedMoney(value: string | number | null | undefined, currency?: string | null): string {
	const parsed = number(value)
	if (parsed === null) return "—"
	// Two decimals, or 4 significant digits for small amounts (BTC P&L, a few cents).
	const size = Math.abs(parsed)
	const text = new Intl.NumberFormat(i18n.language, size >= 1 || size === 0 ? { maximumFractionDigits: 2 } : { maximumSignificantDigits: 4 }).format(size)
	return `${parsed < 0 ? "-" : parsed > 0 ? "+" : ""}${text}${currency ? ` ${currency}` : ""}`
}

export function tone(value: string | number | null | undefined): "positive" | "negative" | undefined {
	const parsed = number(value)
	return parsed === null || parsed === 0 ? undefined : parsed > 0 ? "positive" : "negative"
}

export function totals(items: Array<{ amount: string | null | undefined; currency: string | null | undefined }>): Array<[string, number]> {
	const sums = new Map<string, number>()
	for (const item of items) {
		const parsed = number(item.amount)
		if (parsed !== null && item.currency) sums.set(item.currency, (sums.get(item.currency) ?? 0) + parsed)
	}
	return [...sums.entries()]
}

export function time(value: string | null | undefined): string {
	if (!value) return "—"
	const date = new Date(value)
	return Number.isNaN(date.getTime()) ? "—" : date.toLocaleTimeString(i18n.language, { hour: "2-digit", minute: "2-digit", second: "2-digit" })
}

export function ago(value: string | null | undefined): string {
	if (!value) return "—"
	const seconds = Math.round((new Date(value).getTime() - Date.now()) / 1000)
	if (Number.isNaN(seconds)) return "—"
	const format = new Intl.RelativeTimeFormat(i18n.language, { numeric: "auto" })
	if (Math.abs(seconds) < 60) return format.format(Math.min(seconds, 0), "second")
	if (Math.abs(seconds) < 3600) return format.format(Math.round(seconds / 60), "minute")
	return format.format(Math.round(seconds / 3600), "hour")
}

export function dayLabel(value: string): string {
	const date = new Date(value)
	const today = new Date()
	const midnight = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime()
	const days = Math.round((midnight(date) - midnight(today)) / 86_400_000)
	if (days === 0 || days === -1) {
		const text = new Intl.RelativeTimeFormat(i18n.language, { numeric: "auto" }).format(days, "day")
		return text.charAt(0).toLocaleUpperCase(i18n.language) + text.slice(1)
	}
	return date.toLocaleDateString(i18n.language, { month: "long", day: "numeric",
		...(date.getFullYear() === today.getFullYear() ? {} : { year: "numeric" }) })
}

export function dateTime(value: string | null | undefined): string {
	if (!value) return "—"
	const date = new Date(value)
	return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString(i18n.language)
}
