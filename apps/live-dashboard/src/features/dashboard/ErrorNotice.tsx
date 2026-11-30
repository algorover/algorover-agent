import { useEffect, useState } from "react"
import { Check, TriangleAlert, X } from "lucide-react"
import { type DashboardError, tr } from "../../api/client"
import { isEntitlementCode } from "../../api/strategyAccess"
import { credentialsHash } from "../../app/routes"
import { CopyIcon } from "../../components/icons"
import { Alert, AlertDescription } from "../../components/ui/alert"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { copyText } from "../../lib/clipboard"
import { type ErrorReportContext, errorReport } from "./errorReport"

const COPIED_MS = 2000
// Failures fixed on the credentials page, whose parameters name the exchange and mode to open it at.
const CREDENTIAL_CODES = new Set(["credential_check_failed", "credentials_missing"])

function credentialsLink(error: DashboardError): string | null {
	if (!error.code || !CREDENTIAL_CODES.has(error.code)) return null
	const { venue, mode } = error.parameters ?? {}
	return typeof venue === "string" && venue && (mode === "demo" || mode === "live") ? credentialsHash({ venue, mode }) : null
}
const action = "inline-flex h-7 shrink-0 items-center gap-1 rounded px-1.5 text-current hover:bg-[color-mix(in_srgb,var(--danger-ink)_15%,transparent)]"

export function ErrorNotice({ error, context, title, onDismiss, onRedeem }: {
	error: DashboardError
	context: ErrorReportContext
	/** What failed, shown in bold before the message (e.g. "Backtest · Failed"). */
	title?: string
	onDismiss: () => void
	/** Open the redeem dialog: offered when the failure is missing or lapsed strategy access. */
	onRedeem?: () => void
}) {
	const [copied, setCopied] = useState(false)
	// The report to copy by hand when the page may not write the clipboard.
	const [manual, setManual] = useState<string | null>(null)
	useEffect(() => { setCopied(false) }, [error])
	useEffect(() => {
		if (!copied) return
		const timer = window.setTimeout(() => setCopied(false), COPIED_MS)
		return () => window.clearTimeout(timer)
	}, [copied])

	const copy = async () => {
		const report = errorReport(error, context)
		if (await copyText(report)) setCopied(true)
		else setManual(report)
	}

	return <>
		<Alert variant="destructive" className="notice flex items-center gap-2.5">
			<TriangleAlert size={16} className="shrink-0" aria-hidden="true" />
			{title && <b className="shrink-0">{title}</b>}
			<AlertDescription className="min-w-0 flex-1">{error.message}</AlertDescription>
			{onRedeem && isEntitlementCode(error.code) && (
				<button type="button" className={action} onClick={onRedeem}>{tr("marketplace.redeem.entry")}</button>
			)}
			{credentialsLink(error) && (
				<a className={action} href={credentialsLink(error) ?? undefined} onClick={onDismiss}>{tr("errors.openCredentials")}</a>
			)}
			<button type="button" className={action} aria-label={tr("errors.report.copy")} title={tr("errors.report.copy")}
				onClick={() => void copy()}>
				{copied ? <Check size={14} /> : <CopyIcon size={14} />}
				{copied && <span>{tr("errors.report.copied")}</span>}
			</button>
			<button type="button" className={action} aria-label={tr("common.dismiss")} onClick={onDismiss}>
				<X size={14} />
			</button>
		</Alert>
		<Dialog open={manual !== null} onOpenChange={(open) => { if (!open) setManual(null) }}>
			<DialogContent>
				<DialogHeader>
					<DialogTitle>{tr("errors.report.manualTitle")}</DialogTitle>
					<DialogDescription>{tr("errors.report.manualHint")}</DialogDescription>
				</DialogHeader>
				<textarea readOnly autoFocus rows={10} value={manual ?? ""} onFocus={(event) => event.currentTarget.select()}
					className="w-full resize-none rounded-lg border border-border bg-surface-input p-3 font-mono text-xs leading-5 text-text-secondary" />
			</DialogContent>
		</Dialog>
	</>
}
