import { tr } from "../../api/client"

export function HistoryCoverageDetails({ parameters }: { parameters: Record<string, unknown> }) {
  const utc = (value: unknown): string | null => {
    if (typeof value !== "string" || !value) return null
    const date = new Date(value)
    return Number.isNaN(date.getTime()) ? null : `${date.toISOString().slice(0, 19).replace("T", " ")} UTC`
  }
  const start = utc(parameters.requested_start)
  const end = utc(parameters.requested_end)
  if (!start || !end || start > end || !Array.isArray(parameters.missing_intervals)) return null
  const availableStart = utc(parameters.available_start)
  const availableEnd = utc(parameters.available_end)
  const gaps = parameters.missing_intervals.slice(0, 20).flatMap((value: unknown) => {
    if (typeof value !== "object" || value === null) return []
    const item = value as Record<string, unknown>
    const first = utc(item.start), last = utc(item.end)
    return first && last && first <= last ? [{ first, last }] : []
  })
  const positiveInteger = (value: unknown): number | null => {
    if (typeof value !== "string" && typeof value !== "number") return null
    const number = Number(value)
    return Number.isSafeInteger(number) && number > 0 ? number : null
  }
  const days = positiveInteger(parameters.suggested_days)
  const total = positiveInteger(parameters.missing_interval_count) ?? gaps.length
  const more = Math.max(0, total - gaps.length)
  return <section aria-label={tr("backtestFailure.coverage.title")} className="mb-4 rounded-lg border border-border bg-surface p-3 text-xs text-text-secondary">
    <p className="mb-2 font-medium">{tr("backtestFailure.coverage.title")}</p>
    <dl className="space-y-2">
      <div><dt className="font-medium">{tr("backtestFailure.coverage.requested")}</dt><dd>{start} → {end}</dd></div>
      <div><dt className="font-medium">{tr("backtestFailure.coverage.observed")}</dt><dd>{availableStart && availableEnd
        ? `${availableStart} → ${availableEnd}` : tr(parameters.available_start === null && parameters.available_end === null
          ? "backtestFailure.coverage.noData" : "backtestFailure.coverage.unknownAvailable")}</dd></div>
      <div><dt className="font-medium">{tr("backtestFailure.coverage.missing")}</dt><dd>
        {gaps.length ? <ul className="space-y-1">{gaps.map((gap, index) => <li key={`${gap.first}-${index}`}>{gap.first} → {gap.last}</li>)}</ul>
          : tr("backtestFailure.coverage.unknownGaps")}
        {more > 0 && <p>{tr("backtestFailure.coverage.more", { count: more })}</p>}
      </dd></div>
      <div><dt className="font-medium">{tr("backtestFailure.coverage.suggestion")}</dt><dd>{days
        ? tr("backtestFailure.coverage.days", { days }) : tr("backtestFailure.coverage.noSuggestion")}</dd></div>
    </dl>
    <p className="mt-2">{tr("backtestFailure.coverage.scope")}</p>
  </section>
}
