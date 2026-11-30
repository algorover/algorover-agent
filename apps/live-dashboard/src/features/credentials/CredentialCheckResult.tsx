import { AlertTriangle, CheckCircle2, CircleMinus, ExternalLink, XCircle } from "lucide-react"
import { tr } from "../../api/client"
import { credentialCheckHint, credentialCheckScope, credentialCheckStepLabel, credentialCheckStepStatus, credentialCheckSummary, credentialCheckWarnings, credentialKeyPage, isCredentialCheckPartial } from "../../model/credentialChecks"
import { time } from "../../model/format"
import type { CredentialCheck } from "../../model/types"
import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"

export function CredentialCheckResult({ check, venue }: { check: CredentialCheck; venue: string }) {
	const partial = isCredentialCheckPartial(check)
	const ok = check.result === "ok" && !partial
	const hint = credentialCheckHint(check, venue)
	const warnings = credentialCheckWarnings(check, venue)
	// Only real account warnings change the card's color; the check scope keeps a neutral note and does not change the backend's trading decision.
	const attention = ok && warnings.length > 0
	const scope = credentialCheckScope(check)
	const keyPage = credentialKeyPage(check)
	const balances = (check.balances ?? []).map((row) => `${row.currency} ${row.total}`).join(" · ")
	const route = check.via_company_proxy ? "viaCompanyProxy" : check.via_proxy === undefined ? null : check.via_proxy ? "viaProxy" : "direct"
	return <Alert variant={attention ? "warning" : partial ? "default" : ok ? "success" : "destructive"} data-testid="credential-check" aria-live="polite">
		{attention || partial ? <AlertTriangle aria-hidden="true" /> : ok ? <CheckCircle2 aria-hidden="true" /> : <XCircle aria-hidden="true" />}
		<AlertTitle>{credentialCheckSummary(check, venue)}</AlertTitle>
		<AlertDescription>
			{hint && <p className="m-0">{hint}</p>}
			{check.result === "permission_missing" && <p className="m-0 mt-1 text-xs opacity-80">{tr("credentials.check.permissionDelayHint")}</p>}
			{keyPage && <a className="mt-1 inline-flex items-center gap-1 text-xs underline" href={keyPage} target="_blank" rel="noreferrer">
				<ExternalLink size={12} aria-hidden="true" />{tr("credentials.check.manageKeys", { venue })}
			</a>}
			{warnings.map((text) => <p key={text} className="m-0 mt-1 flex items-start gap-1.5 text-xs font-medium" data-testid="credential-check-warning">
				<AlertTriangle size={13} className="mt-0.5 shrink-0" aria-hidden="true" />{text}
			</p>)}
			<ul className="m-0 mt-2 grid list-none gap-1 p-0 text-xs">
				{check.steps.map((step) => <li key={step.step} className="flex items-start gap-1.5">
					{step.status === "passed" ? <CheckCircle2 size={13} className={ok ? "text-brand-text" : "text-current"} aria-hidden="true" />
						: step.status === "failed" ? <XCircle size={13} className={ok ? "text-negative" : "text-current"} aria-hidden="true" />
							: <CircleMinus size={13} className={ok ? "text-text-disabled" : "text-current opacity-70"} aria-hidden="true" />}
					<span>
						{credentialCheckStepLabel(step)}
						{" · "}{credentialCheckStepStatus(step)}
						{step.elapsed_ms != null && ` · ${step.elapsed_ms} ms`}
						{step.detail && <code className="ml-1 break-all text-xs opacity-80">{step.detail}</code>}
						{step.venue_message && <code className="ml-1 break-all text-xs opacity-80" data-testid="credential-check-venue-message">{step.venue_message}</code>}
					</span>
				</li>)}
			</ul>
			{scope && <p className="m-0 mt-1 text-xs text-text-secondary" data-testid="credential-check-scope">
				{scope}
			</p>}
			{(ok || partial) && balances && <p className="m-0 mt-2 text-xs">{tr("credentials.check.balances", { balances })}</p>}
			{ok && check.account_mode && <p className="m-0 mt-1 text-xs" data-testid="credential-check-account-mode">
				{tr("credentials.check.accountMode", { mode: tr(`credentials.check.accountModes.${check.account_mode}`, { defaultValue: check.account_mode }) })}
			</p>}
			{/* When it ran: each test asks the exchange anew, so an older line is not today's answer. */}
			{check.checked_at && <p className="m-0 mt-1 text-xs opacity-70" data-testid="credential-check-time">{tr("credentials.check.checkedAt", { time: time(check.checked_at) })}</p>}
			{route && <p className="m-0 mt-1 text-xs opacity-70">{tr(`credentials.check.${route}`)}</p>}
		</AlertDescription>
	</Alert>
}
