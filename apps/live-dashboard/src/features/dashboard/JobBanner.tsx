import { venueName } from "@algorover/ui-kit"
import { useMemo, useState } from "react"
import { X } from "lucide-react"
import i18n from "../../i18n"
import { type DashboardError, errorMessage, failureMessage, tr } from "../../api/client"
import { callOperation, newIdempotencyKey } from "../../api/operations"
import { Button } from "../../components/ui/button"
import type { Job } from "../../model/types"
import { activeJob } from "./jobs"
import { ErrorNotice } from "./ErrorNotice"
import { HistoryCoverageDetails } from "./HistoryCoverageDetails"
import type { ErrorReportContext } from "./errorReport"
import { marketName } from "../../model/markets"

const enumLabel = (domain: "mode" | "status", value?: string) => {
  if (!value) return "—"
  const key = `enums.${domain}.${value}`
  return i18n.exists(key) ? tr(key) : value
}

const backtestFailureKeys: Record<string, string> = {
  market_data_access_restricted: "backtestFailure.marketDataRestricted",
  market_data_network_unreachable: "backtestFailure.marketDataUnreachable",
  market_data_authentication_failed: "backtestFailure.marketDataCredentialsRejected",
  backtest_data_preparation_failed: "backtestFailure.dataPreparationFailed",
  public_data_unsupported: "backtestFailure.dataPreparationFailed",
  public_data_download_failed: "backtestFailure.dataPreparationFailed",
  catalog_data_missing: "backtestFailure.dataPreparationFailed",
  catalog_read_failed: "backtestFailure.dataPreparationFailed",
  backtest_execution_failed: "backtestFailure.executionFailed",
  backtest_report_failed: "backtestFailure.reportFailed",
  market_instrument_not_listed: "backtestFailure.instrumentNotListed",
}

function failureData(job: Job): { instrument: string; earliest: string } {
  const parameters = job.failure?.parameters ?? {}
  const instrument = typeof parameters.instrument_id === "string" ? marketName(parameters.instrument_id) : ""
  const earliest = typeof parameters.earliest_bar === "string" ? parameters.earliest_bar.slice(0, 10) : ""
  return { instrument, earliest }
}

function backtestFailureKey(job: Job): string {
  const code = job.error ?? ""
  if (code === "market_data_insufficient") {
    const bars = job.failure?.parameters?.history_bars
    if (typeof bars === "string" && bars) return "backtestFailure.historyWindow"
    return failureData(job).earliest ? "backtestFailure.dataInsufficient" : "backtestFailure.dataMissing"
  }
  if (code === "market_data_network_unreachable" && job.failure?.parameters?.via_company_proxy === true) {
    // The download went through the test proxy (account center): name it rather than the user's VPN.
    return "backtestFailure.marketDataUnreachableProxy"
  }
  if (code === "backtest_data_preparation_failed" && failureData(job).instrument) {
    // Newer Runtimes name the market that failed (EP-398); older failures keep the general text.
    return "backtestFailure.dataPreparationFailedMarket"
  }
  return backtestFailureKeys[code] ?? backtestCodeKey(job.error) ?? "backtestFailure.unknown"
}

function failureTextParameters(job: Job): { venue: string; instrument: string; earliest: string; history_bars: string; interval: string } {
  const parameters = job.failure?.parameters ?? {}
  const history = parameters.history_bars
  const interval = parameters.interval
  return {
    venue: failureVenue(job),
    ...failureData(job),
    history_bars: typeof history === "string" ? history : "",
    interval: typeof interval === "string" ? candleInterval(interval) : "",
  }
}

const intervalUnits: Record<string, Record<string, string>> = {
  "zh-CN": { MINUTE: "分钟", HOUR: "小时", DAY: "日", WEEK: "周", MONTH: "月" },
  "zh-TW": { MINUTE: "分鐘", HOUR: "小時", DAY: "日", WEEK: "週", MONTH: "月" },
  ko: { MINUTE: "분", HOUR: "시간", DAY: "일", WEEK: "주", MONTH: "개월" },
  en: { MINUTE: "minute", HOUR: "hour", DAY: "day", WEEK: "week", MONTH: "month" },
}

function candleInterval(code: string): string {
  const match = /^(\d+)-([A-Z]+)$/.exec(code)
  if (!match) return code
  const step = match[1]
  const aggregation = match[2]
  const language = i18n.language.startsWith("zh-TW") ? "zh-TW" : i18n.language.startsWith("zh") ? "zh-CN" : i18n.language.startsWith("ko") ? "ko" : "en"
  const unit = (intervalUnits[language] ?? intervalUnits.en)[aggregation] ?? aggregation
  if (language === "en") return step === "1" ? `1-${unit}` : `${step}-${unit}`
  return `${step} ${unit}`
}

function failureVenue(job: Job): string {
  const venue = job.failure?.parameters?.venue
  return typeof venue === "string" && venue ? venueName(venue) : tr("backtestFailure.exchange")
}

function backtestCodeKey(code: string | null | undefined): string | undefined {
  if (!code) return undefined
  return [code, code.toUpperCase()].map((value) => `errors.codes.${value}`).find((key) => i18n.exists(key))
}

const mebibytes = (value: number) => (value / 1024 / 1024).toFixed(1)

function stageText(job: Job): string {
  if (!job.stage) return ""
  const key = `jobs.stages.${job.stage}`
  if (!i18n.exists(key)) return ""
  const parameters = job.stage_parameters ?? {}
  const instrument = typeof parameters.instrument === "string" ? ` ${marketName(parameters.instrument)}` : ""
  const counts = typeof parameters.done === "number" && typeof parameters.total === "number" && parameters.total > 0
    ? ` ${parameters.done}/${parameters.total}` : ""
  return `${tr(key)}${instrument}${counts}`
}

export function JobBanner({ job, context = { page: "", version: "" }, onRedeem }: {
  job: Job | null
  context?: ErrorReportContext
  /** Open the redeem dialog for a job refused for missing or lapsed strategy access. */
  onRedeem?: () => void
}) {
  const [dismissedJobId, setDismissedJobId] = useState("")
  const [stopError, setStopError] = useState<{ jobId: string; message: string } | null>(null)
  const failed = job?.status === "FAILED"
  // Jobs carry no failure time; the report uses when this page first saw the failure.
  const failedAt = useMemo(() => job?.job_id && failed ? new Date().toISOString() : "", [job?.job_id, failed])
  if (!job || dismissedJobId === job.job_id) return null
  const failedBacktest = job.kind === "backtest" && failed
  const message = failedBacktest
    ? tr(backtestFailureKey(job), failureTextParameters(job))
    : failed ? failureMessage(job.failure ?? (job.error ? { code: job.error } : null), tr("common.unknownError"))
      : job.insolvent ? tr("jobs.insolvent") : job.message
  const active = activeJob(job)
  const stage = active ? stageText(job) : ""
  const bytes = active && typeof job.downloaded_bytes === "number" && typeof job.total_bytes === "number" && job.total_bytes > 0
    ? ` · ${mebibytes(job.downloaded_bytes)} / ${mebibytes(job.total_bytes)} MiB` : ""
  const stop = async () => {
    setStopError(null)
    try {
      await callOperation("job.cancel", { job_ref: job.job_id, idempotency_key: newIdempotencyKey("cancel") })
    } catch (error) {
      setStopError({ jobId: job.job_id, message: errorMessage(error, tr("common.unknownError")) })
    }
  }
  const title = `${job.kind ? enumLabel("mode", job.kind) : tr("common.operation")} · ${enumLabel("status", job.status)}`
  const diagnostic = job.failure?.diagnostic_id ?? ""
  if (failed) {
    const error: DashboardError = {
      message: message || tr("common.unknownError"), at: failedAt, code: job.failure?.code ?? job.error ?? undefined,
      operation: job.kind, request_id: job.failure?.request_id || undefined, diagnostic_id: diagnostic || undefined,
    }
    return <>
      <ErrorNotice error={error} context={context} title={title} onDismiss={() => setDismissedJobId(job.job_id)} onRedeem={onRedeem} />
      {(job.failure?.code ?? job.error) === "market_data_insufficient" &&
        <HistoryCoverageDetails parameters={job.failure?.parameters ?? {}} />}
    </>
  }
  return <div className={`job ${job.status.toLowerCase()} mb-4 flex items-center gap-2.5 rounded-full border border-[var(--brand-border)] bg-[var(--brand-soft)] px-3 py-2.5 text-xs text-foreground`}>
    <b className="text-brand-text">{title}</b>
    <span className="min-w-0 flex-1 truncate">{message || stage || (active ? tr("common.loading") : "")}{typeof job.percent === "number" ? ` · ${job.percent}%` : ""}{bytes}</span>
    {diagnostic && <code className="max-w-[32rem] truncate" title={`${tr("common.diagnostics")}: ${diagnostic}`}>{diagnostic}</code>}
    {stopError?.jobId === job.job_id && <span role="alert">{stopError.message}</span>}
    {active && <Button disabled={job.status === "STOPPING"} variant="outline" size="sm" onClick={() => void stop()}>{tr("common.stop")}</Button>}
    {!active && <Button className="size-7 text-brand-text hover:bg-[var(--brand-soft)]" variant="ghost" size="icon" aria-label={tr("common.dismiss")} onClick={() => setDismissedJobId(job.job_id)}><X size={14} /></Button>}
  </div>
}
