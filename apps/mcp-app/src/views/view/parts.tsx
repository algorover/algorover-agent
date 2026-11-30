import type { ReactNode } from "react";
import { EMPTY_VALUE, fill, formatDecimal, type UiLocale } from "@algorover/ui-kit";
import type { HostViewHandle } from "../../bridge/useHostView.js";
import type { CardHost } from "../../bridge/host.js";
import { num, str, type HostView } from "../../model/presented.js";
import type { ViewCopy } from "./copy.js";

/** What every presented card receives from the router. */
export type CardContext = {
  host: CardHost | null;
  locale: UiLocale;
  copy: ViewCopy;
  view: HostView;
  handle: HostViewHandle;
  /** The user may act: this card's conversation owns the view and no action is under way. */
  canAct: boolean;
};

export function Facts({ items }: { items: Array<[string, ReactNode]> }) {
  const shown = items.filter(([, value]) => value !== "" && value !== null && value !== undefined && value !== EMPTY_VALUE);
  if (!shown.length) return null;
  return (
    <dl className="facts">
      {shown.map(([label, value]) => [<dt key={`${label}-t`}>{label}</dt>, <dd key={`${label}-d`}>{value}</dd>])}
    </dl>
  );
}

export function Metrics({ items }: { items: Array<{ label: string; value: string; negative?: boolean }> }) {
  const shown = items.filter((item) => item.value !== EMPTY_VALUE);
  if (!shown.length) return null;
  return (
    <div className="metrics">
      {shown.map((item) => (
        <div key={item.label} className={item.negative ? "metric negative" : "metric"}>
          <span>{item.label}</span><b>{item.value}</b>
        </div>
      ))}
    </div>
  );
}

export function signedAmount(value: unknown, currency: unknown): string {
  const amount = num(value);
  if (amount === null) return EMPTY_VALUE;
  return `${amount > 0 ? "+" : ""}${formatDecimal(amount)} ${str(currency)}`.trim();
}

export function timeText(value: unknown, locale: UiLocale): string {
  const text = str(value);
  if (!text) return "";
  const date = new Date(text);
  return Number.isNaN(date.getTime()) ? text : date.toLocaleString(locale, { dateStyle: "short", timeStyle: "short" });
}

export function dateText(value: unknown, locale: UiLocale): string {
  const text = str(value);
  if (!text) return "";
  const date = new Date(text);
  return Number.isNaN(date.getTime()) ? text.slice(0, 10) : date.toLocaleDateString(locale);
}

export function unavailableText(code: string | null, copy: ViewCopy): string {
  if (code === "auth_required" || code === "account_required") return copy.common.signIn;
  return code ? fill(copy.common.unavailableCode, { code }) : copy.common.unavailable;
}

export function EquitySparkline({ points, label }: { points: unknown; label: string }) {
  const values = Array.isArray(points)
    ? points.map((point) => (Array.isArray(point) ? num(point[1]) : null)).filter((value): value is number => value !== null)
    : [];
  if (values.length < 2) return null;
  const width = 320;
  const height = 72;
  const low = Math.min(...values);
  const high = Math.max(...values);
  const span = high - low || 1;
  const path = values.map((value, index) => {
    const x = (index / (values.length - 1)) * width;
    const y = height - 4 - ((value - low) / span) * (height - 8);
    return `${index === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const rising = values[values.length - 1] >= values[0];
  return (
    <svg className={rising ? "sparkline rising" : "sparkline falling"} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={label}
      preserveAspectRatio="none">
      <path d={path} fill="none" strokeWidth="2" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

export function StatusChip({ status, label }: { status: string; label: string }) {
  return <span className={`chip status-${status}`}>{label}</span>;
}
