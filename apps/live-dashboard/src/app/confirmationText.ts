/**
 * The words of a Host confirmation, in the page's language.
 *
 * The Host's record names the operation in English and lists its exact arguments; the
 * page asks in its own words, built from the operation, the arguments it sent and the
 * names only it knows (a strategy's display name). A trading start also carries the
 * prepared deployment as the engine froze it (``details``): its facts are what the user
 * confirms, never the page's own idea of what it asked for. Unknown operations fall back
 * to the Host's title and summary without the raw argument dump.
 */

import { normalizeLocale, preparedConfigurationName, preparedIntentFacts, preparedIntentOf, startEvidenceOf, stopReviewFacts, stopReviewOf } from "@algorover/ui-kit"
import i18n from "../i18n"
import { tr } from "../api/client"
import type { Confirmation, ConfirmationRequest, PreparedIntent } from "../api/operations"
import { marketName } from "../model/markets"

/** One fact of what is confirmed (label and value), shown as a list under the description. */
export type ConfirmationFact = { label: string; value: string }
export type ConfirmationDialog = { title: string; description: string; confirmLabel: string; destructive: boolean
	facts?: ConfirmationFact[]; warnings?: string[] }

/** Operations whose confirmation is a warning (money leaves positions, or real funds trade). */
const destructive = new Set([
	"trading_instance_stop_flatten", "trading_instance_close_positions", "trading_exposure_flatten", "trading_instance_start_live",
	"trading_engine_archive_and_rebind", "trading_instance_delete",
])

function variant(request: ConfirmationRequest): string {
	const key = request.operationId.replace(/\./g, "_")
	// On an instance that already stopped (positions kept), "flatten" only closes its positions.
	if (key === "trading_instance_stop" && request.args.stop_policy === "flatten")
		return request.context.action === "flatten_market" || request.context.state === "stopped"
			? "trading_instance_close_positions" : `${key}_flatten`
	// Closing positions is under way: keeping them instead stops closing.
	if (key === "trading_instance_stop" && request.context.action === "switch_to_keep") return "trading_instance_switch_to_keep"
	// The strategy already stopped and the exchange holds its close orders: this stop only cancels them.
	if (key === "trading_instance_stop" && request.context.action === "cancel_close") return "trading_instance_cancel_close"
	if (key === "trading_instance_start" && request.args.mode === "live") return `${key}_live`
	return key
}

function preparedIntent(confirmation: Confirmation): PreparedIntent | null {
	return preparedIntentOf(confirmation.details) as PreparedIntent | null
}

function preparedFacts(prepared: PreparedIntent, details: unknown, name: string | undefined): { facts: ConfirmationFact[]; warnings: string[] } {
	const { facts, warnings, safety } = preparedIntentFacts(prepared, {
		locale: normalizeLocale(i18n.language), strategyName: name, evidence: startEvidenceOf(details),
	})
	return { facts: facts.map(({ label, value }) => ({ label, value })), warnings: [...warnings, safety] }
}

function reviewFacts(details: unknown): { facts: ConfirmationFact[]; warnings: string[] } | null {
	const review = stopReviewOf(details)
	if (review === null) return null
	const words = stopReviewFacts(review, { locale: normalizeLocale(i18n.language) })
	return {
		facts: [
			{ label: words.labels.positions, value: words.positions.length ? words.positions.join("; ") : words.labels.none },
			{ label: words.labels.orders, value: words.orders.length ? words.orders.join("; ") : words.labels.none },
		],
		warnings: words.warnings,
	}
}

export function confirmationDialog(confirmation: Confirmation, request: ConfirmationRequest): ConfirmationDialog {
	const key = variant(request)
	const prepared = preparedIntent(confirmation)
	// A start names what the engine froze, not what the page believes it asked for.
	const mode = String(prepared?.mode ?? request.args.mode ?? request.context.mode ?? "")
	const params = {
		...request.context,
		name: request.context.name ?? tr("common.strategy"),
		venue: String(prepared?.venue ?? request.args.venue ?? request.context.venue ?? ""),
		mode: mode ? tr(`enums.mode.${mode}`, { defaultValue: mode }) : "",
		market: marketName(String(request.args.instrument_id ?? request.context.market ?? "")),
		preset: (prepared && preparedConfigurationName(prepared)) || (request.context.preset ?? ""),
	}
	const extra: { facts?: ConfirmationFact[]; warnings?: string[] } = prepared ? preparedFacts(prepared, confirmation.details, request.context.name) : reviewFacts(confirmation.details) ?? {}
	const startKey = prepared && key.startsWith("trading_instance_start") ? (mode === "live" ? "trading_instance_start_live" : "trading_instance_start") : key
	if (i18n.exists(`confirmations.${startKey}.title`)) return {
		title: tr(`confirmations.${startKey}.title`, params),
		description: tr(`confirmations.${startKey}.body`, params),
		confirmLabel: tr(`confirmations.${startKey}.action`, { ...params, defaultValue: tr("common.confirm") }),
		destructive: destructive.has(startKey),
		...extra,
	}
	return {
		title: confirmation.snapshot.title,
		description: confirmation.snapshot.summary.split("\n\nExact intent:")[0],
		confirmLabel: tr("common.confirm"),
		destructive: true,
		...extra,
	}
}
