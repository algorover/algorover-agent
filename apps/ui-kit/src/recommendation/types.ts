/** The three roles of a Marketplace recommendation, in the order every surface shows them. */
export const RECOMMENDATION_ROLES = ["safer", "best_fit", "more_aggressive"] as const;
export type RecommendationRole = (typeof RECOMMENDATION_ROLES)[number];

/**
 * What a recommendation card shows. The core fields are always present; the strategy profile
 * and the detailed evidence are optional because older in-chat views stored only the core.
 */
export type RecommendationCardData = {
  role: RecommendationRole;
  slug: string;
  version: string;
  name: string;
  summary: string;
  match_score: number;
  risk_level?: string;
  matched_reasons?: readonly string[];
  tradeoffs?: readonly string[];
  warnings?: readonly string[];
  strategy_profile?: {
    assets?: readonly string[];
    capacity_usd?: number;
    capacity_as_of?: string;
    benchmark_directionality?: string;
    required_leverage?: number;
  };
  evidence: {
    return_pct: number;
    annualized_return_pct?: number | null;
    max_drawdown_pct: number;
    sharpe: number;
    median_holding_minutes?: number;
    trades_per_30d?: number;
    max_consecutive_losses?: number;
    worst_trade_pct?: number;
    closed_positions?: number;
    benchmark_start?: string;
    benchmark_end?: string;
  };
};

export function orderRecommendationCards<T extends { role: RecommendationRole }>(cards: readonly T[]): T[] {
  return [...cards].sort((left, right) => RECOMMENDATION_ROLES.indexOf(left.role) - RECOMMENDATION_ROLES.indexOf(right.role));
}
