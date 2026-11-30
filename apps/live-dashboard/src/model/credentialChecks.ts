/** Credential check results (``credentials.test``) in words, for every page that runs one. */

import { tr } from "../api/client"
import type { CredentialCheck, CredentialCheckStep } from "./types"

export function isCredentialCheckPartial(check: CredentialCheck): boolean {
	return check.result === "partial"
}

export function credentialCheckSummary(check: CredentialCheck, venue: string): string {
	const failed = check.steps.find((step) => step.status === "failed")
	// The check coverage is explained next to the steps; the headline reflects only the check result and real account warnings.
	const result = isCredentialCheckPartial(check) ? "partial" : check.result
	if (result === "ok" && credentialCheckWarnings(check, venue).length) return tr("credentials.check.okWithWarnings")
	const general = tr(`credentials.check.results.${result}`, { defaultValue: check.result })
	const text = tr(`credentials.check.venueResults.${venue.toUpperCase()}.${result}`, { defaultValue: general })
	return failed?.venue_code ? `${text} (${venue} ${failed.venue_code})` : text
}

export function credentialCheckHint(check: CredentialCheck, venue = ""): string {
	if (isCredentialCheckPartial(check)) {
		// With the account authorization proven the venue may word the remaining gap itself (venueHints.<venue>.partial_authorized).
		const authorized = check.steps.some((step) => step.step === "account_ownership" && step.status === "passed")
		const general = tr("credentials.check.hints.partial")
		return authorized ? tr(`credentials.check.venueHints.${venue.toUpperCase()}.partial_authorized`, { defaultValue: general }) : general
	}
	if (check.result === "ok") return ""
	const key = venue.toUpperCase()
	// A venue may explain one of its own refusal codes (venueHints.<venue>.<venue_code>): e.g. a position mode limit
	// of the local adapter, which does not mean the key lacks permission.
	const refusal = check.steps.find((step) => step.status === "failed" && step.venue_code)?.venue_code
	const ownWords = refusal ? tr(`credentials.check.venueHints.${key}.${refusal}`, { defaultValue: "" }) : ""
	if (ownWords) return ownWords
	const missing = check.result === "permission_missing"
		? check.steps.find((step) => step.status === "failed" && step.missing?.length)?.missing ?? [] : []
	const named = missing.map((name) => tr(`credentials.check.missingByVenue.${key}.${name}`,
		{ defaultValue: tr(`credentials.check.missing.${name}`, { defaultValue: "" }) })).filter(Boolean)
	if (named.length) return named.join(" ")
	const account = check.steps.find((step) => step.status === "failed" && step.account)?.account ?? ""
	const general = tr(`credentials.check.hints.${check.result}`, { account, defaultValue: "" })
	const hint = tr(`credentials.check.venueHints.${key}.${check.result}`, { account, defaultValue: general })
	return check.via_company_proxy ? tr(`credentials.check.proxyHints.${check.result}`, { defaultValue: hint }) : hint
}

export function credentialCheckWarnings(check: CredentialCheck, venue: string): string[] {
	// permissions_unverified describes the check's coverage; it does not mean missing permissions or a funds problem was found.
	return (check.warnings ?? []).filter((warning) => warning.code !== "permissions_unverified").map((warning) => {
		// A venue may word a warning itself (venueWarnings.<venue>.<code>).
		const general = tr(`credentials.check.warnings.${warning.code}`, { currency: warning.currency ?? "", defaultValue: "" })
		return tr(`credentials.check.venueWarnings.${venue.toUpperCase()}.${warning.code}`, { currency: warning.currency ?? "", defaultValue: general })
	}).filter(Boolean)
}

export function credentialCheckScope(check: CredentialCheck): string {
	if (check.result !== "ok" || isCredentialCheckPartial(check)) return ""
	const unverified = check.steps.some((step) => step.step === "permissions" && step.status === "skipped")
		|| check.warnings?.some((warning) => warning.code === "permissions_unverified")
	return unverified ? tr("credentials.check.permissionScope") : ""
}

export function credentialCheckStepStatus(step: CredentialCheckStep): string {
	const status = tr(`credentials.check.status.${step.status}`, { defaultValue: step.status })
	return step.status === "skipped" && step.code
		? tr(`credentials.check.skippedReasons.${step.code}`, { defaultValue: status }) : status
}

export function credentialCheckStepLabel(step: CredentialCheckStep): string {
	const name = step.label ?? step.step
	return tr(`credentials.check.steps.${name}`, { defaultValue: name })
}

export function credentialKeyPage(check: CredentialCheck): string | null {
	return check.key_page ?? null
}
