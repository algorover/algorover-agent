import { backtestAssumptionCopy } from "@algorover/ui-kit"
import i18n from "i18next"
import { tr } from "../../../api/client"
import type { VenueAvailabilityItem, VenuePurpose, VenueReason } from "../../../model/types"

const modeLabel = (mode: unknown) => (mode === "demo" ? tr("strategies.demo") : mode === "live" ? tr("strategies.live") : "")

export function reasonText(reason: VenueReason): string {
	const parameters = reason.parameters ?? {}
	// A gap may have its own sentence, keyed by the capability the backend names (strategies.venueGaps.<capability>).
	const gap = reason.code === "known_gap" && typeof parameters.capability === "string" ? `strategies.venueGaps.${parameters.capability}` : ""
	if (gap && i18n.exists(gap)) return tr(gap)
	if (reason.code === "known_gap" && parameters.capability === "execution_client") return backtestAssumptionCopy(i18n.language).disabled
	const ids = Array.isArray(parameters.instrument_ids) ? (parameters.instrument_ids as string[]).join(", ") : ""
	const key = `strategies.venueReasons.${reason.code}`
	const text = tr(key, { ...parameters, instrument_ids: ids, mode: modeLabel(parameters.mode), message: String(parameters.message ?? "") })
	return text === key ? reason.code : text
}

export function closedText(purpose: VenuePurpose): string | undefined {
	return purpose.reasons.length ? reasonText(purpose.reasons[0]) : undefined
}

/**
 * Reasons that close one run mode. Listing state and an unverified order lookup stay advisory:
 * the deploy check still refuses a missing instrument, and an unknown list must not block the button.
 */
const HARD_RUN_REASONS = new Set(["instrument_not_listed", "known_gap", "oms_hedging_unsupported", "session_dependent_strategy", "session_hours_mismatch", "venue_not_supported"])

export function hardRunReason(purpose: VenuePurpose): VenueReason | undefined {
	return purpose.reasons.find((reason) => HARD_RUN_REASONS.has(reason.code))
}

export function runModeClosedText(purpose: VenuePurpose): string | undefined {
	const reason = hardRunReason(purpose)
	return reason ? reasonText(reason) : undefined
}

export function brokerToCryptoBacktest(
	benchmark: { asset_class?: string | null } | undefined,
	backtest: { asset_class?: string | null } | undefined,
): boolean {
	return benchmark?.asset_class === "broker" && backtest?.asset_class === "crypto"
}

export function runClosed(item: VenueAvailabilityItem): boolean {
	return item.run_demo.ok === false && item.run_live.ok === false
}

export function runClosedText(item: VenueAvailabilityItem): string | undefined {
	const demo = runModeClosedText(item.run_demo)
	const live = runModeClosedText(item.run_live)
	if (demo && !live) return `${demo} ${tr("strategies.venueOtherModeOpen", { mode: tr("strategies.live") })}`
	if (live && !demo) return `${live} ${tr("strategies.venueOtherModeOpen", { mode: tr("strategies.demo") })}`
	if (demo) return demo
	return closedText(item.run_demo) ?? closedText(item.run_live)
}
