import { RECOMMENDATION_ROLES, type RecommendationCardData } from "@algorover/ui-kit";

/** A recommended strategy as the Host stored it for an onboarding view: the shared card plus its exact package. */
export type RecommendationCard = RecommendationCardData & { content_sha256: string };
export type Recommendation = { recommendation_id: string; cards: RecommendationCard[]; fallbacks: string[] };

type Row = Record<string, unknown>;
const row = (value: unknown): Row | null => (value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : null);
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

function parseCard(value: unknown): RecommendationCard | null {
  const card = row(value);
  const evidence = row(card?.evidence);
  if (!card || !evidence || !(RECOMMENDATION_ROLES as readonly unknown[]).includes(card.role)
      || typeof card.slug !== "string" || typeof card.version !== "string" || typeof card.name !== "string"
      || typeof card.summary !== "string" || typeof card.content_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(card.content_sha256)
      || !finite(card.match_score) || !finite(evidence.return_pct) || !finite(evidence.max_drawdown_pct) || !finite(evidence.sharpe)) return null;
  // Everything else is optional: views stored before the detailed evidence existed carry only the core.
  return card as unknown as RecommendationCard;
}

export function parseRecommendation(value: unknown): Recommendation | null {
  const raw = row(value);
  if (!raw || typeof raw.recommendation_id !== "string" || !Array.isArray(raw.cards) || raw.cards.length !== RECOMMENDATION_ROLES.length) return null;
  const cards = raw.cards.map(parseCard);
  if (cards.some((card) => card === null) || new Set(cards.map((card) => card?.role)).size !== RECOMMENDATION_ROLES.length) return null;
  return {
    recommendation_id: raw.recommendation_id,
    cards: cards as RecommendationCard[],
    fallbacks: Array.isArray(raw.fallbacks) ? raw.fallbacks.filter((item): item is string => typeof item === "string") : [],
  };
}
