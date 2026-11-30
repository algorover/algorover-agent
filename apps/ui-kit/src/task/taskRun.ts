import { fill, type UiLocale } from "../locale";

/**
 * Which backtest a task's "latest backtest" is and when the task last asked for it (ADR 0023), in
 * the same words on the in-chat task card and the Dashboard's task page: a 90-day result must
 * never pass for the newest 30-day one.
 */
const words: Record<UiLocale, { days: string; completed: string; readAt: string; none: string }> = {
  en: { days: "{{days}}-day backtest", completed: "finished {{time}}", readAt: "Read {{time}}", none: "No local backtest of {{version}} yet" },
  "zh-CN": { days: "{{days}} 天回测", completed: "{{time}} 完成", readAt: "读取于 {{time}}", none: "{{version}} 还没有本地回测" },
  "zh-TW": { days: "{{days}} 天回測", completed: "{{time}} 完成", readAt: "讀取於 {{time}}", none: "{{version}} 還沒有本機回測" },
  ko: { days: "{{days}}일 백테스트", completed: "{{time}} 완료", readAt: "{{time}} 조회", none: "{{version}}의 로컬 백테스트가 아직 없습니다" },
};

function shortTime(value: unknown, locale: UiLocale): string {
  if (typeof value !== "string" || !value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString(locale, { dateStyle: "short", timeStyle: "short" });
}

export function taskRunDetail(run: Record<string, unknown>, locale: UiLocale): string {
  const days = typeof run.period_days === "number" && Number.isInteger(run.period_days) && run.period_days > 0 ? run.period_days : null;
  const finished = shortTime(run.completed_at, locale);
  return [
    days === null ? "" : fill(words[locale].days, { days }),
    finished ? fill(words[locale].completed, { time: finished }) : "",
  ].filter(Boolean).join(" · ");
}

export function taskReadAt(value: unknown, locale: UiLocale): string {
  const time = shortTime(value, locale);
  return time ? fill(words[locale].readAt, { time }) : "";
}

export function taskNoRun(projection: Record<string, unknown>, version: unknown, locale: UiLocale): string {
  if (!("latest_run" in projection) || projection.latest_run !== null) return "";
  return fill(words[locale].none, { version: typeof version === "string" && version ? version : "" }).trim();
}
