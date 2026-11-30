import { answerKeys, isLocale, isProfile, type Answers, type Locale, type Profile } from "./onboarding.js";
import { parseRecommendation, type Recommendation } from "./recommendation.js";

/**
 * The Host-owned onboarding view (ADR 0020): `algorover_view_get` / `algorover_view_act` answer
 * with the whole view; the card renders exactly that and keeps nothing of its own.
 */
export type ViewStatus = "answering" | "review" | "recommending" | "recommended" | "failed";
export type OnboardingView = {
  view_id: string;
  revision: number;
  status: ViewStatus;
  access: "owner" | "read_only";
  conflict: boolean;
  locale: Locale;
  profile: Profile;
  step: number;
  answers: Answers;
  recommendation: Recommendation | null;
  failure: { code: string; retry_safe: boolean } | null;
  model_summary: string;
};

type Row = Record<string, unknown>;
const VIEW_ID = /^view_[0-9a-f]{32}$/;
const STATUSES = new Set(["answering", "review", "recommending", "recommended", "failed"]);

function row(value: unknown): Row {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : {};
}

export function viewIdOf(structuredContent: unknown, meta: unknown): string | null {
  for (const candidate of [row(structuredContent).view_id, row(row(meta)["algorover/view"]).view_id]) {
    if (typeof candidate === "string" && VIEW_ID.test(candidate)) return candidate;
  }
  return null;
}

export function parseOnboardingView(value: unknown): OnboardingView | null {
  const view = row(value);
  const state = row(view.state);
  if (typeof view.view_id !== "string" || !VIEW_ID.test(view.view_id) || view.kind !== "onboarding"
      || !Number.isInteger(view.revision) || typeof view.status !== "string" || !STATUSES.has(view.status)
      || (view.access !== "owner" && view.access !== "read_only") || typeof view.conflict !== "boolean"
      || typeof view.model_summary !== "string") return null;
  const step = state.step;
  const answers = row(state.answers);
  if (!isLocale(state.locale) || !isProfile(state.profile) || !Number.isInteger(step) || (step as number) < 0 || (step as number) > answerKeys.length
      || Object.keys(answers).some((key) => !answerKeys.includes(key as never))) return null;
  const raw = row(state.recommendation);
  const recommendation = raw.status === "ok" ? parseRecommendation(raw) : null;
  if (view.status === "recommended" && recommendation === null) return null;
  return {
    view_id: view.view_id,
    revision: view.revision as number,
    status: view.status as ViewStatus,
    access: view.access,
    conflict: view.conflict,
    locale: state.locale,
    profile: state.profile,
    step: step as number,
    answers: answers as Answers,
    recommendation,
    failure: raw.status === "failed" && typeof raw.code === "string" ? { code: raw.code, retry_safe: raw.retry_safe === true } : null,
    model_summary: view.model_summary,
  };
}

export function actionId(): string {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return `act_${Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("")}`;
}
