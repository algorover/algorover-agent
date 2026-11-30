import i18n from "../i18n"
import { OperationCancelled, OperationError } from "./operations"
import type { CredentialField, CredentialVenue, QuotaPeriod } from "../model/types"

export const tr = (key: string, options?: Record<string, unknown>) => i18n.t(key, options)

const quotaScopes = ["network", "live_user"] as const

function localizePositionMode(parameters: Record<string, unknown>): Record<string, unknown> {
	const next = { ...parameters }
	for (const key of ["required", "actual"] as const) {
		const value = next[key]
		if (value !== "one_way" && value !== "hedge") continue
		const label = `strategies.positionMode.${value}`
		if (i18n.exists(label)) next[key] = tr(label)
	}
	return next
}

type Quota = { daily: QuotaPeriod; monthly: QuotaPeriod }
/** A failure as operations and jobs report it; ``parameters`` fill the translated message. */
export type FailureView = { code: string; parameters?: unknown; diagnostic_id?: unknown }

function quotaMessage(parameters: Record<string, unknown>): string | null {
	const quotas = parameters.quotas as Partial<Record<(typeof quotaScopes)[number], Quota>> | undefined
	if (!quotas || typeof quotas !== "object") return null
	const rows = quotaScopes.flatMap((scope) => {
		const quota = quotas[scope]
		if (!quota) return []
		return [
			tr("errors.quota.usage", {
				scope: tr(`errors.quota.scopes.${scope}`),
				dailyUsed: quota.daily.used,
				dailyLimit: quota.daily.limit,
				dailyReset: quota.daily.resets_at,
				monthlyUsed: quota.monthly.used,
				monthlyLimit: quota.monthly.limit,
				monthlyReset: quota.monthly.resets_at,
			}),
		]
	})
	const retry = typeof parameters.retry_after === "number"
		? ` ${tr("errors.quota.retryAfter", { seconds: parameters.retry_after })}` : ""
	return `${tr("errors.codes.DOWNLOAD_QUOTA_EXCEEDED")} ${rows.join(" ")}${retry}`.trim()
}

const label = (prefix: string, value: unknown): string =>
	typeof value === "string" && value ? tr(`${prefix}.${value}`, { defaultValue: value }) : ""

function strategyUpdateMessage(code: string, parameters: Record<string, unknown>): string | null {
	if (parameters.action !== "update") return null
	if (code === "strategy_in_use") {
		const instances = Array.isArray(parameters.instances) ? parameters.instances as Record<string, unknown>[] : []
		if (!instances.length) return null
		const names = instances.map((instance) => tr("errors.codes.strategy_update_instance", {
			venue: typeof instance.venue === "string" ? instance.venue : "",
			mode: label("enums.mode", instance.mode), state: label("trading.states", instance.state) }))
		return tr("errors.codes.strategy_update_in_use", {
			total: typeof parameters.count === "number" ? parameters.count : instances.length,
			instances: names.join(tr("errors.codes.strategy_update_instance_separator")) })
	}
	if (code === "trading_service_unavailable") {
		const account = [typeof parameters.venue === "string" ? parameters.venue : "", label("enums.mode", parameters.mode)]
			.filter(Boolean).join(" ")
		return account ? tr("errors.codes.strategy_update_usage_unknown_account", { account })
			: tr("errors.codes.strategy_update_usage_unknown")
	}
	return null
}

export function failureMessage(failure: FailureView | null | undefined, fallback: string): string {
	if (!failure?.code) return fallback
	const parameters = failure.parameters && typeof failure.parameters === "object" && !Array.isArray(failure.parameters)
		? failure.parameters as Record<string, unknown> : {}
	const quota = failure.code.toUpperCase() === "DOWNLOAD_QUOTA_EXCEEDED" ? quotaMessage(parameters) : null
	// A missing lookup is a gap in the Runtime's instrument verification capability, not a trading account that does not support the strategy.
	const instrumentLookup = failure.code === "venue_capability_insufficient" && parameters.capability === "live_instrument_lookup"
		? tr("errors.codes.live_instrument_lookup_unavailable") : null
	// A HEDGING preset on a netting-only venue shares the generic capability code. Name the
	// position limit itself so prepare does not read as an unspecified account limitation.
	const hedging = parameters.capability === "oms_type" && i18n.exists("errors.codes.oms_hedging_unsupported")
		? tr("errors.codes.oms_hedging_unsupported", parameters) : null
	const positionMode = failure.code === "position_mode_mismatch" || failure.code === "position_mode_unreadable"
		? localizePositionMode(parameters)
		// The saved key failed its check at prepare: say what the check found, in the credential check's words.
		: failure.code === "credential_check_failed" ? { ...parameters, reason: credentialCheckReason(parameters) } : parameters
	// A code without its own text (AlgoRover's internal faults) still names itself, so the
	// user can report it even when no diagnostic reference came with it.
	const known = [failure.code, failure.code.toUpperCase()].find((code) => i18n.exists(`errors.codes.${code}`))
	const slotTaken = failure.code === "instance_limit_reached" ? instanceLimitMessage(parameters) : null
	const message = quota ?? instrumentLookup ?? hedging ?? slotTaken ?? strategyUpdateMessage(failure.code, parameters)
		?? (known ? tr(`errors.codes.${known}`, positionMode)
		: `${fallback} ${tr("errors.codeReference", { code: failure.code })}`)
	// A rate limit that says how long to wait names the wait instead of "later".
	const waited = failure.code.toLowerCase() === "rate_limited" && typeof parameters.retry_after === "number"
		&& parameters.retry_after > 0
		? `${tr("errors.codes.RATE_LIMITED_NOW")} ${tr("errors.quota.retryAfter", { seconds: Math.ceil(parameters.retry_after) })}`
		: message
	return typeof failure.diagnostic_id === "string" && failure.diagnostic_id
		? `${waited} ${tr("errors.diagnosticReference", { id: failure.diagnostic_id })}`
		: waited
}

function credentialCheckReason(parameters: Record<string, unknown>): string {
	const result = typeof parameters.result === "string" ? parameters.result : ""
	const text = tr(`credentials.check.results.${result}`, { defaultValue: result || tr("credentials.check.results.unknown_error") })
	const venue = typeof parameters.venue === "string" ? parameters.venue : ""
	return typeof parameters.venue_code === "string" && parameters.venue_code ? `${text} (${venue} ${parameters.venue_code})`.replace("( ", "(") : text
}

/** The instances holding an account's slots (``instance_limit_reached``): each one's strategy and real state. */
type SlotHolder = { strategy: string; state: string }
const slotHolders = (parameters: Record<string, unknown>): SlotHolder[] =>
	Array.isArray(parameters.holders) ? parameters.holders as SlotHolder[] : []

export const allHoldersFailed = (parameters: Record<string, unknown>): boolean => {
	const holders = slotHolders(parameters)
	return holders.length > 0 && holders.every((holder) => holder.state === "failed")
}

function instanceLimitMessage(parameters: Record<string, unknown>): string | null {
	const holders = slotHolders(parameters)
	if (!holders.length) return null
	return tr(`errors.codes.instance_limit_reached_${allHoldersFailed(parameters) ? "failed" : "holders"}`,
		{ limit: parameters.limit ?? 1, names: holders.map((holder) => holder.strategy).join("、") })
}

export function errorMessage(error: unknown, fallback: string): string {
	if (error instanceof OperationCancelled) return tr("common.cancelled")
	if (!(error instanceof OperationError)) return fallback
	return failureMessage({ ...error.failure, code: error.code }, fallback)
}

/** The top notice: the one line it shows, and the references a copied report carries for diagnosis. */
export type DashboardError = {
	message: string
	/** When it happened (ISO 8601); diagnosis finds unreferenced failures by time. */
	at: string
	code?: string
	operation?: string
	request_id?: string
	diagnostic_id?: string
	/** The failure's parameters (the exchange and mode of a refused credential, for one): what a notice can act on. */
	parameters?: Record<string, unknown>
}

const reference = (value: unknown) => (typeof value === "string" && value ? value : undefined)

export function dashboardError(error: unknown, message: string): DashboardError {
	const notice: DashboardError = { message, at: new Date().toISOString() }
	if (!(error instanceof OperationError)) return notice
	const parameters = error.failure?.parameters
	return { ...notice, code: error.code, operation: error.operation,
		request_id: reference(error.failure?.request_id), diagnostic_id: reference(error.failure?.diagnostic_id),
		...(parameters && typeof parameters === "object" && !Array.isArray(parameters) ? { parameters: parameters as Record<string, unknown> } : {}) }
}

const invalidCredentialsResponse = () => new Error("invalid credentials response")

function isCredentialField(field: unknown): field is CredentialField {
	const record = field as CredentialField
	return Boolean(
		field &&
		typeof field === "object" &&
		typeof record.field === "string" &&
		typeof record.label === "string" &&
		typeof record.environment_variable === "string" &&
		typeof record.required === "boolean" &&
		typeof record.configured === "boolean",
	)
}

export function credentialVenues(value: unknown): CredentialVenue[] {
	if (!Array.isArray(value)) throw invalidCredentialsResponse()
	for (const venue of value) {
		if (!venue || typeof venue !== "object") throw invalidCredentialsResponse()
		const record = venue as { venue?: unknown; modes?: Record<string, unknown>; delete_only?: unknown }
		if (typeof record.venue !== "string" || !record.venue || !record.modes || typeof record.modes !== "object")
			throw invalidCredentialsResponse()
		if (record.delete_only !== undefined && typeof record.delete_only !== "boolean")
			throw invalidCredentialsResponse()
		for (const mode of ["demo", "live"] as const) {
			const fields = record.modes[mode]
			if (!Array.isArray(fields) || fields.some((field) => !isCredentialField(field)))
				throw invalidCredentialsResponse()
		}
	}
	return value as CredentialVenue[]
}
