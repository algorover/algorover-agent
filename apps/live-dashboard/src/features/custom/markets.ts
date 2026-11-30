/**
 * Bar type syntax as the Host checks it when a revision is saved
 * (``algorover/custom_strategies/markets.py::bar_type_problem``), so a hand-typed bar type is
 * corrected in its field before saving instead of failing as a parse error.
 */

import { tr } from "../../api/client"

const AGGREGATIONS = new Set([
	"TICK", "TICK_IMBALANCE", "TICK_RUNS", "VOLUME", "VOLUME_IMBALANCE", "VOLUME_RUNS", "VALUE",
	"VALUE_IMBALANCE", "VALUE_RUNS", "MILLISECOND", "SECOND", "MINUTE", "HOUR", "DAY", "WEEK",
	"MONTH", "YEAR", "RENKO",
])
const PRICE_TYPES = new Set(["BID", "ASK", "MID", "LAST", "MARK"])
const SOURCES = new Set(["EXTERNAL", "INTERNAL"])
const SPEC_PARTS = ["step", "aggregation", "price_type", "source"] as const
const STEP = /^[1-9][0-9]*$/
const VENUE = /^[A-Z][A-Z0-9_]*$/

export type BarTypePart = "instrument_id" | (typeof SPEC_PARTS)[number] | "format" | "composite"
export type BarTypeProblem = { missing: BarTypePart[]; invalid: BarTypePart[]; example: string }

export function barTypeProblem(value: unknown): BarTypeProblem | null {
	if (typeof value !== "string" || !value.trim()) return problem(value, ["instrument_id", ...SPEC_PARTS], [])
	const at = value.indexOf("@")
	const standard = at < 0 ? value : value.slice(0, at)
	const dot = standard.lastIndexOf(".")
	if (dot <= 0) return problem(value, ["instrument_id"], [])
	const [venue, ...spec] = standard.slice(dot + 1).split("-")
	const missing: BarTypePart[] = SPEC_PARTS.filter((_, index) => index >= spec.length)
	const invalid: BarTypePart[] = VENUE.test(venue.toUpperCase()) ? [] : ["instrument_id"]
	const checks = [(token: string) => STEP.test(token), (token: string) => AGGREGATIONS.has(token.toUpperCase()),
		(token: string) => PRICE_TYPES.has(token.toUpperCase()), (token: string) => SOURCES.has(token.toUpperCase())]
	spec.slice(0, SPEC_PARTS.length).forEach((token, index) => { if (!checks[index](token)) invalid.push(SPEC_PARTS[index]) })
	if (spec.length > SPEC_PARTS.length) invalid.push("format")
	if (at >= 0) {
		const parts = value.slice(at + 1).split("-")
		if (parts.length !== 3 || !STEP.test(parts[0]) || !AGGREGATIONS.has(parts[1].toUpperCase()) || !SOURCES.has(parts[2].toUpperCase()))
			invalid.push("composite")
	}
	return missing.length || invalid.length ? problem(value, missing, invalid) : null
}

function problem(value: unknown, missing: BarTypePart[], invalid: BarTypePart[]): BarTypeProblem {
	let instrument = typeof value === "string" ? value.split("@")[0] : ""
	const dot = instrument.lastIndexOf(".")
	if (dot > 0) instrument = `${instrument.slice(0, dot)}.${instrument.slice(dot + 1).split("-")[0]}`
	return { missing, invalid, example: `${instrument || "BTCUSDT-PERP.BINANCE"}-1-HOUR-LAST-EXTERNAL` }
}

export function parameterBarTypeProblem(name: string, value: unknown): BarTypeProblem | null {
	if (name.endsWith("bar_type")) return typeof value === "string" ? barTypeProblem(value) : null
	if (name.endsWith("bar_types") && Array.isArray(value))
		return value.map(barTypeProblem).find((item) => item !== null) ?? null
	return null
}

export function timeframeLabel(timeframe: string): string {
	const [count, unit] = timeframe.split("-")
	return tr(`custom.market.unit.${(unit ?? "").toLowerCase()}`, { count: Number(count), defaultValue: timeframe })
}
