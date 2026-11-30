import { callOperation, OperationError } from "./operations"

export type BehaviorTagEvent =
  | "algorover_opened"
  | "dashboard_opened"
  | "daily_active"
  | "login_success"
  | "login_failure"
  | "strategy_search"
  | "strategy_viewed"
  | "recommendation_completed"
  | "strategy_install_success"
  | "strategy_install_failure"
  | "backtest_started"
  | "backtest_success"
  | "backtest_failure"
  | "demo_started"
  | "live_started"
  | "demo_start_success"
  | "demo_start_failure"
  | "live_start_success"
  | "live_start_failure"
  | "strategy_stopped"
  | "emergency_stop_clicked"

export type BehaviorTagPayload = Record<string, unknown>

export type BehaviorTagInput = {
  event: BehaviorTagEvent
  payload?: BehaviorTagPayload
}

const allowedPayloadFields = new Set([
	"strategy_version", "venue", "sort", "page", "result_count", "mode", "success", "duration_ms",
	"error_code", "stage", "backtest_period", "method", "questionnaire_version", "recommendation_id",
	"card_count", "source",
])

function normalizedPayload(payload: BehaviorTagPayload): Record<string, string | number | boolean> {
	const result: Record<string, string | number | boolean> = {}
	const slug = payload.strategy_slug ?? payload.strategy_id
	// Custom strategies never leave the machine: events only say that one was used.
	const custom = typeof slug === "string" && /^custom[-_]/.test(slug)
	if (custom) result.strategy_slug = "custom"
	else if (typeof slug === "string" && slug.length <= 80) result.strategy_slug = slug
	if (typeof payload.query === "string") {
		result.query_present = payload.query.trim().length > 0
		result.query_length = Math.min(payload.query.length, 200)
	}
	for (const [key, value] of Object.entries(payload)) {
		if (!allowedPayloadFields.has(key) || !["string", "number", "boolean"].includes(typeof value)) continue
		if (custom && key === "strategy_version") continue
		if (key === "error_code" && typeof value === "string") result[key] = /^[A-Z][A-Z0-9_]{0,63}$/.test(value) ? value : "UNKNOWN_ERROR"
		else if (typeof value === "string") result[key] = value.slice(0, 128)
		else if (typeof value === "number" && Number.isFinite(value)) result[key] = value
		else if (typeof value === "boolean") result[key] = value
	}
	return result
}

export function behaviorTag({ event, payload = {} }: BehaviorTagInput): void {
	const body = { event_id: crypto.randomUUID(), event, occurred_at: new Date().toISOString(), payload: normalizedPayload(payload) }
	void callOperation("telemetry.behavior.record", { event: body }).catch(() => undefined)
}

export function behaviorErrorCode(error: unknown): string {
	const code = error instanceof OperationError ? error.code.toUpperCase() : error instanceof Error ? error.message : ""
	return /^[A-Z][A-Z0-9_]{0,63}$/.test(code) ? code : "UNKNOWN_ERROR"
}
