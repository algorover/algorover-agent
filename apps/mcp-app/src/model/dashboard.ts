import type { UiLocale } from "@algorover/ui-kit";

export type DashboardLocale = UiLocale;

export type DashboardStrategyTarget = {
  kind: "strategy";
  slug: string;
  version: string;
  content_sha256: string;
};
/** A Live page, which presented cards hand over to (ADR 0022). */
export type DashboardPageTarget = { kind: "page"; page: "strategies" | "live" };
/** The Live page at one trading account, and one instance when given. */
export type DashboardTradingAccountTarget = { kind: "trading_account"; venue: string; mode: "demo" | "live"; instance_id?: string };
export type DashboardTarget = DashboardStrategyTarget | DashboardPageTarget | DashboardTradingAccountTarget;

export type DashboardNavigationResult = {
  code: "ok" | "dashboard_result_invalid";
  url: string | null;
  profile: "live" | null;
};

const slugPattern = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const versionPattern = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$/;

const targetPattern = /^#\/_target\/v1\/strategy\/([^/]+)\/([^/]+)\/[0-9a-f]{64}$/;
const pagePattern = /^#\/(?:strategies|live)$/;
const venuePattern = /^[A-Z][A-Z0-9_]{1,31}$/;
const instancePattern = /^si_[0-9a-z]{1,61}$/;
const accountPattern = /^#\/_target\/v1\/trading-account\/[A-Z][A-Z0-9_]{1,31}\/(?:demo|live)(?:\/si_[0-9a-z]{1,61})?$/;

export function tradingAccountTarget(venue: string, mode: string, instanceId = ""): DashboardTradingAccountTarget | null {
  if (!venuePattern.test(venue) || (mode !== "demo" && mode !== "live")) return null;
  return { kind: "trading_account", venue, mode, ...(instancePattern.test(instanceId) ? { instance_id: instanceId } : {}) };
}

function row(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

export function parseDashboardOpenUrl(value: unknown): string | null {
  const content = row(value);
  const outcomes = content?.outcomes;
  if (!Array.isArray(outcomes) || outcomes.length !== 1) return null;
  const outcome = row(outcomes[0]);
  const output = row(outcome?.output);
  if (outcome?.operation_id !== "dashboard.open" || outcome.status !== "completed" || typeof output?.url !== "string") return null;
  try {
    const url = new URL(output.url);
    const target = targetPattern.exec(url.hash);
    const strategy = target !== null && slugPattern.test(decodeURIComponent(target[1])) && versionPattern.test(decodeURIComponent(target[2]));
    if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port
      || url.username || url.password || url.pathname !== "/" || url.search
      || !(strategy || pagePattern.test(url.hash) || accountPattern.test(url.hash))) return null;
    return url.toString();
  } catch {
    return null;
  }
}

export function dashboardNavigationResult(value: unknown): DashboardNavigationResult {
  const content = row(value);
  const outcomes = content?.outcomes;
  const outcome = Array.isArray(outcomes) ? row(outcomes[0]) : null;
  const output = row(outcome?.output);
  const opened = parseDashboardOpenUrl(value);
  const profile = output?.profile === "live" ? output.profile : null;
  if (!opened) return { code: "dashboard_result_invalid", url: null, profile };
  return { code: "ok", url: opened, profile };
}

export function dashboardNavigationUrl(value: unknown): string | null {
  return dashboardNavigationResult(value).url;
}
