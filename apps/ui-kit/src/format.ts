import type { UiLocale } from "./locale";

export const EMPTY_VALUE = "—";

const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

export function formatDecimal(value: number | null | undefined, digits = 2): string {
  return finite(value) ? String(Number(value.toFixed(digits))) : EMPTY_VALUE;
}

export function formatExactDecimal(value: unknown, digits = 2): string {
  if (typeof value === "string" && value.length <= 128 && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(value)) {
    // The exponent is used only to check the range; the original amount is still shown as text and is not converted to a float.
    const [mantissa, exponent = "0"] = value.toLowerCase().split("e");
    const scale = Number(exponent) - (mantissa.split(".")[1]?.length ?? 0);
    if (Number.isFinite(scale) && Math.abs(scale) <= 128) return value;
  }
  return finite(value) ? formatDecimal(value, digits) : EMPTY_VALUE;
}

export function formatPercentValue(value: number | null | undefined, digits = 2): string {
  return finite(value) ? `${formatDecimal(value, digits)}%` : EMPTY_VALUE;
}

export function formatFraction(value: number | null | undefined, locale: UiLocale): string {
  return finite(value) ? new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 2 }).format(value) : "";
}

export function formatCompactUsd(value: number | null | undefined, locale: UiLocale): string {
  return finite(value)
    ? new Intl.NumberFormat(locale, { style: "currency", currency: "USD", notation: "compact" }).format(value)
    : EMPTY_VALUE;
}

export function formatDate(value: string | null | undefined, locale: UiLocale): string {
  if (!value) return EMPTY_VALUE;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString(locale);
}

export function marketList(instrumentIds: readonly (string | null | undefined)[], limit = 6): string {
  const names = [...new Set(instrumentIds.filter((value): value is string => Boolean(value)))].map(marketName);
  if (names.length <= limit) return names.join(" · ");
  return [...names.slice(0, limit), `+${names.length - limit}`].join(" · ");
}

export function marketName(instrumentId: string | null | undefined): string {
  if (!instrumentId) return EMPTY_VALUE;
  return instrumentId
    .replace(/-PERP\.[A-Z0-9_]+$/, " Perp")
    .replace(/-SWAP\.[A-Z0-9_]+$/, " Swap")
    .replace(/\.[A-Z0-9_]+$/, "");
}
