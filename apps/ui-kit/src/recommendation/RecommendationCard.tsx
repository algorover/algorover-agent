import type { ReactNode } from "react";
import { formatCompactUsd, formatDate, formatDecimal, formatPercentValue } from "../format";
import { fill, type UiLocale } from "../locale";
import {
  recommendationCardCopy,
  recommendationCodeLabel,
  recommendationDetailLabel,
  recommendationValueLabel,
} from "./copy";
import type { RecommendationCardData } from "./types";

export type RecommendationCardProps = {
  card: RecommendationCardData;
  locale: UiLocale;
  /** The surface's own action (Dashboard installs, the in-chat card opens Dashboard). */
  actions?: ReactNode;
  /**
   * `page` shows every detail (Dashboard); `compact` folds the detailed evidence away for a
   * narrow in-chat card. Each surface styles the same class names its own way.
   */
  density?: "page" | "compact";
};

type Detail = [key: string, value: string];

function details(card: RecommendationCardData, locale: UiLocale): Detail[] {
  const evidence = card.evidence;
  const profile = card.strategy_profile;
  const rows: Array<Detail | null> = [
    evidence.median_holding_minutes == null ? null
      : ["holding", recommendationDetailLabel(locale, "minutes", formatDecimal(evidence.median_holding_minutes))],
    evidence.trades_per_30d == null ? null : ["trades", formatDecimal(evidence.trades_per_30d)],
    evidence.max_consecutive_losses == null ? null : ["streak", String(evidence.max_consecutive_losses)],
    evidence.worst_trade_pct == null ? null : ["worst", formatPercentValue(evidence.worst_trade_pct)],
    profile?.benchmark_directionality == null ? null
      : ["direction", recommendationValueLabel(locale, profile.benchmark_directionality)],
    profile?.required_leverage == null ? null : ["leverage", `${profile.required_leverage}×`],
    profile?.capacity_usd == null ? null : ["capacity", [
      formatCompactUsd(profile.capacity_usd, locale),
      recommendationDetailLabel(locale, "capacitySource"),
      profile.capacity_as_of,
    ].filter(Boolean).join(" · ")],
    evidence.benchmark_start == null || evidence.benchmark_end == null ? null
      : ["window", `${formatDate(evidence.benchmark_start, locale)} – ${formatDate(evidence.benchmark_end, locale)}`],
    evidence.closed_positions == null ? null : ["sample", String(evidence.closed_positions)],
  ];
  const present = rows.filter((row): row is Detail => row !== null);
  // The evidence status is what a published recommendation implies; say it only beside real evidence.
  return present.length ? [...present, ["evidenceStatus", recommendationDetailLabel(locale, "recommendable")]] : [];
}

export function RecommendationCard({ card, locale, actions, density = "page" }: RecommendationCardProps) {
  const copy = recommendationCardCopy[locale];
  const annualized = card.evidence.annualized_return_pct;
  const meta = [
    `v${card.version}`,
    card.strategy_profile?.assets?.length ? card.strategy_profile.assets.join(" · ") : null,
    card.risk_level ? recommendationValueLabel(locale, card.risk_level) : null,
  ].filter((item): item is string => item !== null);
  const detailRows = details(card, locale);
  const detailList = detailRows.length ? (
    <dl className="recommendation-details">
      {detailRows.map(([key, value]) => (
        <div key={key}>
          <dt>{recommendationDetailLabel(locale, key)}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  ) : null;
  const reasons = (card.matched_reasons ?? []).slice(0, 3);
  const tradeoffs = (card.tradeoffs ?? []).slice(0, 2);
  const warnings = card.warnings ?? [];
  return (
    <article className={`recommendation-card role-${card.role}${density === "compact" ? " recommendation-card-compact" : ""}`}>
      <div className="recommendation-card-head">
        <span className="recommendation-role">{copy.roles[card.role]}</span>
        <b>{fill(copy.score, { score: formatDecimal(card.match_score) })}</b>
      </div>
      <h3>{card.name}</h3>
      <p>{card.summary}</p>
      <div className="marketplace-meta">
        {meta.map((item) => <span key={item}>{item}</span>)}
      </div>
      <dl className="recommendation-evidence">
        <div>
          <dt>{typeof annualized === "number" ? copy.returnAnnualized : copy.returnWindow}</dt>
          <dd>{formatPercentValue(typeof annualized === "number" ? annualized : card.evidence.return_pct)}</dd>
        </div>
        <div>
          <dt>{copy.drawdown}</dt>
          <dd>{formatPercentValue(card.evidence.max_drawdown_pct)}</dd>
        </div>
        <div>
          <dt>{copy.sharpe}</dt>
          <dd>{formatDecimal(card.evidence.sharpe)}</dd>
        </div>
      </dl>
      {detailList && density === "compact" ? (
        <details className="recommendation-more">
          <summary>{copy.moreEvidence}</summary>
          {detailList}
        </details>
      ) : detailList}
      {reasons.length > 0 && (
        <section>
          <h4>{copy.evidence}</h4>
          <ul>{reasons.map((code) => <li key={code}>{recommendationCodeLabel(locale, code)}</li>)}</ul>
        </section>
      )}
      {tradeoffs.length > 0 && (
        <section>
          <h4>{copy.tradeoffs}</h4>
          <ul>{tradeoffs.map((code) => <li key={code}>{recommendationCodeLabel(locale, code)}</li>)}</ul>
        </section>
      )}
      {warnings.length > 0 && (
        <section className="recommendation-warnings">
          <ul>{warnings.map((code) => <li key={code}>{recommendationCodeLabel(locale, code)}</li>)}</ul>
        </section>
      )}
      {card.strategy_profile?.capacity_usd != null && <p className="capacity-note">{copy.capacityDisclaimer}</p>}
      {actions}
    </article>
  );
}
