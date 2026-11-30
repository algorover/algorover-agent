import type { UiLocale } from "@algorover/ui-kit";

export type Locale = UiLocale;
export type Profile = "live";

export type SearchStrategy = {
  slug: string;
  version: string;
  content_sha256: string;
  name: string;
  summary: string;
  content_locale: Locale;
  metrics: {
    cumulative_return_pct: number | null;
    annualized_return_pct: number | null;
    max_drawdown_pct: number | null;
    sharpe: number | null;
    capacity_usd: number | null;
  };
  compatibility: {
    assets: string[];
    quote_assets: string[];
    venues: string[];
    data_types: string[];
    timeframes: string[];
    strategy_family: string | null;
    profit_styles: string[];
    directionality: string | null;
    risk_profile: string | null;
    required_leverage: number | null;
    shorting_required: boolean | null;
  };
  warnings: string[];
  /** Live only: how the strategy is obtained, and whether this account unlocked it (null when signed out). */
  access?: { mode: "open" | "redeem_code"; entitled: boolean | null };
};

export type SearchEnvelope = {
  schema: "algorover-strategy-search-results-v1";
  profile: Profile;
  request: Record<string, unknown> & { locale: Locale; query?: string; limit?: number };
  result: {
    contract_version: "2.1";
    search_snapshot_id: string;
    candidate_count: number;
    has_more: boolean;
    applied_filters: Record<string, unknown>;
    unsupported_constraints: string[];
    needs_clarification: string[];
    relaxed_filters: string[];
    no_good_match: boolean;
    strategies: SearchStrategy[];
  };
};

const locales = new Set<Locale>(["en", "ko", "zh-CN", "zh-TW"]);

function row(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === "string");
}

function nullableNumber(value: unknown): value is number | null {
  return value === null || (typeof value === "number" && Number.isFinite(value));
}

function parseStrategy(value: unknown): SearchStrategy | null {
  const item = row(value);
  const metrics = row(item?.metrics);
  const compatibility = row(item?.compatibility);
  if (!item || !metrics || !compatibility
      || typeof item.slug !== "string" || typeof item.version !== "string"
      || typeof item.content_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(item.content_sha256)
      || typeof item.name !== "string" || typeof item.summary !== "string"
      || !locales.has(item.content_locale as Locale) || !strings(item.warnings)
      || !nullableNumber(metrics.cumulative_return_pct)
      || !nullableNumber(metrics.annualized_return_pct)
      || !nullableNumber(metrics.max_drawdown_pct) || !nullableNumber(metrics.sharpe)
      || !nullableNumber(metrics.capacity_usd) || !strings(compatibility.assets)
      || !strings(compatibility.quote_assets) || !strings(compatibility.venues)
      || !strings(compatibility.data_types) || !strings(compatibility.timeframes)
      || !strings(compatibility.profit_styles)) return null;
  for (const key of ["strategy_family", "directionality", "risk_profile"] as const) {
    if (compatibility[key] !== null && typeof compatibility[key] !== "string") return null;
  }
  if (!nullableNumber(compatibility.required_leverage)
      || ![true, false, null].includes(compatibility.shorting_required as boolean | null)) return null;
  if (item.access !== undefined) {
    const access = row(item.access);
    if (!access || !["open", "redeem_code"].includes(access.mode as string)
        || ![true, false, null].includes(access.entitled as boolean | null)) return null;
  }
  return item as unknown as SearchStrategy;
}

export function parseSearchEnvelope(value: unknown): SearchEnvelope | null {
  const envelope = row(value);
  const request = row(envelope?.request);
  const result = row(envelope?.result);
  if (!envelope || !request || !result
      || envelope.schema !== "algorover-strategy-search-results-v1"
      || envelope.profile !== "live" || !locales.has(request.locale as Locale)
      || (request.query !== undefined && typeof request.query !== "string")
      || (request.limit !== undefined && (!Number.isInteger(request.limit) || Number(request.limit) < 1 || Number(request.limit) > 25))
      || result.contract_version !== "2.1" || typeof result.search_snapshot_id !== "string"
      || !Number.isInteger(result.candidate_count) || Number(result.candidate_count) < 0
      || typeof result.has_more !== "boolean" || !row(result.applied_filters)
      || !strings(result.unsupported_constraints) || !strings(result.needs_clarification)
      || !strings(result.relaxed_filters) || typeof result.no_good_match !== "boolean"
      || !Array.isArray(result.strategies) || result.strategies.length > 25) return null;
  const strategies = result.strategies.map(parseStrategy);
  if (strategies.some((strategy) => strategy === null)) return null;
  return {
    schema: "algorover-strategy-search-results-v1",
    profile: "live",
    request: request as SearchEnvelope["request"],
    result: { ...result, strategies } as SearchEnvelope["result"],
  };
}
