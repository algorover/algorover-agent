/**
 * AlgoRover shared presentation (ADR 0021): the pieces the Live Dashboard and the in-chat
 * cards both show, in the same words. Pure presentation -- no API, no Host or MCP calls, no
 * global i18n; data in through props, user actions out through the caller's own controls.
 */
export { UI_LOCALES, fill, isUiLocale, normalizeLocale, type UiLocale } from "./locale";
export {
  EMPTY_VALUE,
  formatCompactUsd,
  formatDate,
  formatDecimal,
  formatExactDecimal,
  formatFraction,
  formatPercentValue,
  marketList,
  marketName,
} from "./format";
export { baseQuantity, formatQuantity, quantityUnitOf, type QuantityUnit } from "./quantity";
export { RecommendationCard, type RecommendationCardProps } from "./recommendation/RecommendationCard";
export {
  recommendationCardCopy,
  recommendationCodeLabel,
  recommendationDetailLabel,
  recommendationErrorLabel,
  recommendationValueLabel,
} from "./recommendation/copy";
export {
  RECOMMENDATION_ROLES,
  orderRecommendationCards,
  type RecommendationCardData,
  type RecommendationRole,
} from "./recommendation/types";
export {
  preparedConfigurationName,
  preparedIntentFacts,
  preparedIntentOf,
  startEvidenceOf,
  type PreparedFact,
  type PreparedFactKey,
  type PreparedFacts,
  type PreparedIntent,
  type StartEvidence,
} from "./trading/preparedIntent";
export { stopReviewFacts, stopReviewOf, type StopReview, type StopReviewFacts } from "./trading/stopReview";
export {
  TASK_STAGES,
  TaskStages,
  parseTaskStages,
  taskStageLabel,
  type TaskStage,
  type TaskStageRow,
  type TaskStageStatus,
} from "./task/TaskStages";
export { taskNoRun, taskReadAt, taskRunDetail } from "./task/taskRun";

export { BacktestAssumptions, backtestAssumptionCopy } from "./backtest/BacktestAssumptions";
export { venueDisplayName, venueName } from "./venueNames";
