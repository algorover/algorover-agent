/**
 * Custom strategies (``custom_strategy.*``, ADR 0016): the user's own local copies of
 * installed strategies. Each saved revision is an installed strategy (``custom_<id>_r<N>``)
 * that the ordinary workspace backtests and deploys.
 */

import { callOperation, newIdempotencyKey } from "./operations"
import type { Metrics } from "../model/types"

export type CustomLabel = { kind: "user"; text: string } | { kind: "auto"; seq: number }
export type CustomRunSummary = {
	run_id: string
	status?: string | null
	period?: { start?: string; end?: string } | null
	metrics?: Metrics | null
	package_changed?: boolean
}
export type CustomInstance = { instance_id: string; venue?: string | null; mode?: string | null; desired?: string; actual: string }
export type CustomDraft = {
	state: "new" | "clean" | "modified"
	path: string
	matches_revision: number | null
	changed_files: string[]
	ignored_files: string[]
}
export type CustomRevisionRef = {
	revision: number
	slug: string
	version: string
	created_at: string
	change_summary: string
	strategy: string
}
export type CustomStrategySummary = {
	custom_id: string
	label: CustomLabel
	label_text: string
	base_name: string
	display_name: string
	source: { kind: "marketplace" | "custom"; slug: string; version: string; custom_id?: string; revision?: number }
	root: { slug: string; version: string }
	summary?: string | null
	assets?: string[]
	risk_profile?: "conservative" | "balanced" | "aggressive" | null
	current_revision: number
	current: CustomRevisionRef | null
	revision_count: number
	/** The newest revision uploaded for review from this machine (kept only locally). */
	submitted?: { revision: number; submitted_at: string } | null
	draft: CustomDraft
	latest_backtest: CustomRunSummary | null
	instances: { known: boolean; running: number; items: CustomInstance[] }
	created_at: string
	updated_at: string
}
export type CustomParameterChange = { name: string; from: unknown; to: unknown }
export type CustomRevision = Omit<CustomRevisionRef, "strategy"> & {
	strategy: string
	changes: { parameters: CustomParameterChange[]; files: string[] } | null
	/** When this revision was uploaded for review from this machine, if it was. */
	submitted_at?: string | null
	current: boolean
	installed: boolean
	backtests: CustomRunSummary[]
	instances: CustomInstance[] | null
}
export type CustomParameter = {
	name: string
	value: unknown
	value_type: string
	unit?: string | null
	role?: string | null
	description?: string | null
	/** For initial_capital, leverage and max_equivalent_leverage: the value a saved execution
	 * configuration of the current revision holds instead, when it differs from the parameter. */
	effective?: { configuration: string; value: unknown }[]
}
/** A sizing field a saved execution configuration took from the new revision's parameters. */
export type CustomSyncedField = { configuration: string; field: string; previous: number | null; current: number }
/** What the draft's default preset trades, and whether its market can be chosen on the page. */
export type CustomMarket = { preset: string; retargetable: false; reason: string; message?: string } | CustomSingleMarket | CustomBasketMarket
/** A preset on several markets of one venue, or on one named in lists: each symbol it uses is a slot
 * that can be replaced; slots can be added and removed where ``resizable`` (``resize_reason`` says why not). */
export type CustomBasketMarket = {
	preset: string
	retargetable: true
	reason: null
	kind: "basket"
	venue: string
	quote: string
	/** Other venues the preset has hand-written settings for; one that does not offer a new symbol is removed. */
	variant_venues: string[]
	slots: { symbol: string; instrument_id: string; bar_types: string[] }[]
	/** The symbols offered on the venue; a slot also keeps its own. */
	symbols: string[]
	resizable: boolean
	resize_reason: string | null
}
export type CustomSingleMarket = {
	preset: string
	retargetable: true
	reason: null
	kind?: undefined
	symbol: string
	quote: string
	timeframe: string
	venues: { venue: string; instrument_id: string; bar_type: string }[]
	/** The symbols offered (those the benchmark venue lists) and the venues of this preset that list each. */
	symbols: { symbol: string; venues: string[] }[]
	timeframes: string[]
}
export type CustomMarketChange = {
	venue: string
	action: "update" | "unchanged" | "remove"
	instrument_id: { from: string; to: string | null }
	bar_type: { from: string; to: string | null }
}
/** Another preset of the package in a market plan: ``update`` changes with the chosen preset (it
 * trades the same symbols), ``unchanged`` and ``keep`` stay as they are (``reason`` says why a
 * preset is kept: ``other_symbol``, or why its market cannot be changed here). */
export type CustomMarketPreset = {
	preset: string
	action: "update" | "unchanged" | "keep"
	reason: string | null
	symbols: string[]
	remove_venues: string[]
	/** A one-market preset that follows: the timeframe it ends on (its own when it differs). */
	timeframe?: string
}
export type CustomMarketPlan = {
	preset: string
	symbol: string
	timeframe: string
	changes: CustomMarketChange[]
	presets: CustomMarketPreset[]
	remove_venues: string[]
	preset_sha256: string
}
export type CustomStrategyDetail = CustomStrategySummary & {
	revisions: CustomRevision[]
	parameters: { preset: string; source: "revision" | "draft"; items: CustomParameter[] }
	market: CustomMarket
}
export type CommitProblem = {
	kind: string
	message?: string
	file?: string | null
	line?: number | null
	path?: string
	preset?: string
	venue?: string | null
	exception?: string
	/** ``market_mismatch``: the values the markets do not provide, and what they provide. */
	values?: string[]
	provided?: string[]
	/** ``bar_type_invalid``: the parts that are absent or unreadable, and a well-formed example. */
	missing?: string[]
	invalid?: string[]
	example?: string
}
export type CommitResult = {
	committed: boolean
	unchanged?: boolean
	revision?: CustomRevisionRef | number
	problems?: CommitProblem[]
	notices?: CommitProblem[]
	synced?: CustomSyncedField[]
	custom_strategy?: CustomStrategySummary
}

export const listCustomStrategies = (locale: string) =>
	callOperation<{ custom_strategies: CustomStrategySummary[]; instances_known: boolean }>("custom_strategy.list", { locale })

export const getCustomStrategy = (customId: string, locale: string) =>
	callOperation<{ custom_strategy: CustomStrategyDetail }>("custom_strategy.get", { custom_id: customId, locale })
		.then((value) => value.custom_strategy)

export const createCustomStrategy = (source: { slug: string; version: string }, label: string | null, locale: string) =>
	callOperation<{ custom_strategy: CustomStrategySummary; label_adjusted: boolean }>("custom_strategy.create", {
		source_slug: source.slug, source_version: source.version, label, locale, idempotency_key: newIdempotencyKey("custom"),
	})

export const commitCustomStrategy = (customId: string, options: {
	parameters?: Record<string, unknown>
	changeSummary?: string
	locale: string
	idempotencyKey: string
}) => callOperation<CommitResult>("custom_strategy.revision.commit", {
	custom_id: customId,
	...(options.parameters && Object.keys(options.parameters).length ? { parameters: options.parameters } : {}),
	...(options.changeSummary?.trim() ? { change_summary: options.changeSummary.trim() } : {}),
	locale: options.locale,
	idempotency_key: options.idempotencyKey,
})

export const planCustomMarket = (customId: string, symbol: string, timeframe: string) =>
	callOperation<{ applied: false; plan: CustomMarketPlan }>("custom_strategy.draft.market", {
		custom_id: customId, symbol, timeframe,
	}).then((value) => value.plan)

export const applyCustomMarket = (customId: string, plan: CustomMarketPlan) =>
	callOperation<{ applied: true; plan: CustomMarketPlan }>("custom_strategy.draft.market", {
		custom_id: customId, symbol: plan.symbol, timeframe: plan.timeframe, apply: true,
		remove_venues: plan.remove_venues, expected_sha256: plan.preset_sha256,
	})

/** One slot of a basket in a plan (``drop`` a removed one), one ``add`` row per added symbol, then one
 * row per other venue of the preset (no ``symbol``). */
export type CustomBasketChange = {
	venue: string
	action: "update" | "unchanged" | "drop" | "add" | "remove"
	symbol?: { from: string | null; to: string | null }
	instrument_id?: { from: string | null; to: string | null }
	bar_types?: { from: string[]; to: string[] }
}
export type CustomBasketPlan = {
	preset: string
	kind: "basket"
	replacements: Record<string, string>
	add_symbols: string[]
	remove_symbols: string[]
	changes: CustomBasketChange[]
	presets: CustomMarketPreset[]
	remove_venues: string[]
	preset_sha256: string
}
/** What to change in a basket: symbols replaced (from -> to), then slots removed, then symbols added. */
export type CustomBasketChoice = { replacements: Record<string, string>; add: string[]; remove: string[] }
const basketArguments = ({ replacements, add, remove }: CustomBasketChoice) => {
	const list = Object.entries(replacements).map(([from, to]) => ({ from, to }))
	return { ...(list.length ? { replacements: list } : {}), ...(add.length ? { add_symbols: add } : {}),
		...(remove.length ? { remove_symbols: remove } : {}) }
}

export const planCustomBasket = (customId: string, choice: CustomBasketChoice) =>
	callOperation<{ applied: false; plan: CustomBasketPlan }>("custom_strategy.draft.market", {
		custom_id: customId, ...basketArguments(choice),
	}).then((value) => value.plan)

export const applyCustomBasket = (customId: string, plan: CustomBasketPlan) =>
	callOperation<{ applied: true; plan: CustomBasketPlan }>("custom_strategy.draft.market", {
		custom_id: customId, ...basketArguments({ replacements: plan.replacements, add: plan.add_symbols, remove: plan.remove_symbols }),
		apply: true, remove_venues: plan.remove_venues, expected_sha256: plan.preset_sha256,
	})

export const resetCustomDraft = (customId: string) =>
	callOperation("custom_strategy.draft.reset", { custom_id: customId })

export const renameCustomStrategy = (customId: string, label: string | null, locale: string) =>
	callOperation<{ custom_strategy: CustomStrategySummary; label_adjusted: boolean }>("custom_strategy.update", {
		custom_id: customId, label, locale,
	})

export const deleteCustomStrategy = (customId: string) =>
	callOperation<{ deleted: true }>("custom_strategy.delete", { custom_id: customId })

/** Why the strategy submissions service refused a package or its description. */
export type SubmissionRejection = { code: string; reason: string; path: string; message: string }
export type SubmitResult = { submitted: true; duplicate: boolean; received_at: string } | { submitted: false; rejection: SubmissionRejection }

/** What the author fills in when submitting; everything but the note is required. */
export type SubmissionLanguage = "en" | "zh-CN" | "zh-TW" | "ko"
/** ``language`` is the one the title, summary and introduction are written in; the service translates the others. */
export type SubmissionForm = { title: string; summary: string; introduction: string; contact: string; note: string; language: SubmissionLanguage }

export const submitCustomStrategy = (customId: string, form: SubmissionForm) =>
	callOperation<SubmitResult>("custom_strategy.submit", {
		custom_id: customId, strategy_name: form.title.trim(), summary: form.summary.trim(),
		introduction: form.introduction.trim(), contact: form.contact.trim(), language: form.language,
		description: form.note.trim() || null,
		idempotency_key: newIdempotencyKey("submit"),
	})

export function labelWidth(text: string): number {
	let width = 0
	for (const character of text.trim().replace(/\s+/g, " ")) {
		const code = character.codePointAt(0) ?? 0
		const wide = (code >= 0x1100 && code <= 0x115f) || (code >= 0x2e80 && code <= 0xa4cf) || (code >= 0xac00 && code <= 0xd7a3)
			|| (code >= 0xf900 && code <= 0xfaff) || (code >= 0xfe30 && code <= 0xfe4f) || (code >= 0xff00 && code <= 0xff60)
			|| (code >= 0xffe0 && code <= 0xffe6) || (code >= 0x20000 && code <= 0x3fffd)
		width += wide ? 2 : 1
	}
	return width
}

export const LABEL_MAX_WIDTH = 16
