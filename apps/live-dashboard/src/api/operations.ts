/**
 * The front end's only way to reach the product: one Host operation per call
 * (docs/architecture/design/12 section 2). Operations that need the user's confirmation
 * return a confirmation record; the registered handler shows it and the call continues
 * only after the user confirms.
 */

import { csrfToken, refreshSession } from "./session"

export type OperationFailure = {
	code: string
	effect?: string
	retry_safe?: boolean
	recovery?: { kind: string; [key: string]: unknown } | null
	[key: string]: unknown
}

/** The frozen plan of a prepared trading deployment (``prepared.get``; null for older preparations). */
export type PreparedPlan = {
	venue?: string
	mode?: string
	instruments?: Array<{ instrument_id: string; bar_types?: string[]; leverage?: number | null; leverage_control?: string }>
	starting_capital_policy?: string
	resume?: string
	max_total_exposure_fraction?: number | null
	notices?: Array<{ code: string; parameters?: Record<string, unknown> }>
	[key: string]: unknown
}

/** What a trading start confirms: the prepared deployment exactly as the engine froze it. */
export type PreparedIntent = {
	prepared_ref: string
	mode: string
	venue: string
	expires_at: string
	summary: Record<string, unknown>
	plan?: PreparedPlan | null
	[key: string]: unknown
}

export type Confirmation = {
	result_ref: string
	revision: number
	binding_id: string
	snapshot: { kind: string; title: string; summary: string; resource_refs?: unknown[] }
	/** Structured facts from the owner (a start's frozen prepared intent). */
	details?: { kind: "trading_prepared_intent"; prepared: PreparedIntent } | { kind: string; [key: string]: unknown }
}

type Outcome = {
	status: "completed" | "accepted" | "failed" | "unknown" | "skipped" | "input_required"
	output?: unknown
	job_ref?: string | null
	failure?: OperationFailure | null
	effect?: string
}

export class OperationError extends Error {
	readonly code: string
	readonly failure?: OperationFailure
	readonly outcome?: string
	/** The operation that failed (set by ``callOperation``; a copied error report names it). */
	operation?: string

	constructor(code: string, failure?: OperationFailure, outcome?: string) {
		super(code)
		this.name = "OperationError"
		this.code = code
		this.failure = failure
		this.outcome = outcome
	}

	get effectUnknown(): boolean {
		return this.outcome === "unknown" || this.failure?.effect === "unknown"
	}

	get retrySafe(): boolean {
		return this.failure?.retry_safe === true
	}
}

export class OperationCancelled extends Error {
	constructor() {
		super("confirmation_cancelled")
		this.name = "OperationCancelled"
	}
}

// Sign-in and sign-out advance the generation; an "account required" failure of a
// request started before that change must not sign the new session out.
let authGeneration = 0
export const currentAuthGeneration = () => authGeneration
export const advanceAuthGeneration = () => ++authGeneration
const signedOutCodes = new Set(["auth_required", "account_required", "invalid_token"])

/**
 * What the page asks the user to confirm: the Host's record plus the operation and the
 * arguments the page sent, and display names only the caller knows (a strategy's name).
 */
export type ConfirmationRequest = {
	operationId: string
	args: Record<string, unknown>
	context: Record<string, string>
}
type ConfirmationHandler = (confirmation: Confirmation, request: ConfirmationRequest) => Promise<boolean>
export type CallOptions = { signal?: AbortSignal; context?: Record<string, string> }
let confirmationHandler: ConfirmationHandler = async () => false

export function setConfirmationHandler(handler: ConfirmationHandler): void {
	confirmationHandler = handler
}

export function newIdempotencyKey(prefix = "ui"): string {
	const bytes = new Uint8Array(18)
	crypto.getRandomValues(bytes)
	return `${prefix}-${Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("")}`
}

/** The request never reached the local Host (it exited, or the network failed). */
export const HOST_UNREACHABLE = "host_unreachable"

export const effectUnknown = (failure: unknown): boolean => failure instanceof OperationError &&
	(failure.effectUnknown || failure.code === HOST_UNREACHABLE)

async function post(path: string, body: unknown, signal?: AbortSignal, resumed = false): Promise<Record<string, unknown>> {
	let response: Response
	try {
		response = await fetch(path, {
			method: "POST",
			headers: { "Content-Type": "application/json", "X-AlgoRover-CSRF": csrfToken() ?? "" },
			body: JSON.stringify(body),
			credentials: "same-origin",
			signal,
		})
	} catch (error) {
		// fetch rejects with a TypeError whose text is the browser's own English; name it.
		if (error instanceof TypeError) throw new OperationError(HOST_UNREACHABLE)
		throw error
	}
	let value: Record<string, unknown> = {}
	try {
		value = await response.json() as Record<string, unknown>
	} catch {
		/* Non-JSON bodies become a generic failure below. */
	}
	if (response.status === 401) {
		// The Host restarted with a new page token: take it up once (the refused request did nothing).
		if (!resumed && await refreshSession()) return post(path, body, signal, true)
		throw new OperationError("session_required", { code: "session_required", effect: "known_no_effect", retry_safe: true })
	}
	if (!response.ok) {
		// A refused request carries the Host's diagnostic reference (its log names the reason).
		const error = value.error as { code?: string; diagnostic_id?: string } | undefined
		const code = error?.code ?? `http_${response.status}`
		throw new OperationError(code, error?.diagnostic_id ? { code, diagnostic_id: error.diagnostic_id } : undefined)
	}
	return value
}

function result<T>(outcome: Outcome): T {
	if (outcome.status === "completed") return outcome.output as T
	// Asynchronous job operations (JobMode.ASYNC, e.g. backtest.run.start) return status=accepted + job_ref, always converted to { job_ref }.
	if (outcome.status === "accepted") return { job_ref: outcome.job_ref } as T
	const failure = outcome.failure ?? undefined
	throw new OperationError(failure?.code ?? outcome.status, failure, outcome.status)
}

export async function callOperation<T = unknown>(
	operationId: string,
	args: Record<string, unknown> = {},
	options: CallOptions = {},
): Promise<T> {
	const generation = authGeneration
	try {
		return await execute<T>(operationId, args, options)
	} catch (error) {
		if (error instanceof OperationError) error.operation ??= operationId
		if (error instanceof OperationError && signedOutCodes.has(error.code) && generation === authGeneration
			&& !operationId.startsWith("identity.") && typeof window.CustomEvent === "function") {
			window.dispatchEvent(new CustomEvent("algorover:auth-state", { detail: { state: "unauthenticated", generation } }))
		}
		throw error
	}
}

async function execute<T>(operationId: string, args: Record<string, unknown>, options: CallOptions): Promise<T> {
	const value = await post(`/app/api/operations/${operationId}`, args, options.signal)
	// ATTENDED operations such as trading.instance.start / stop / flatten take this confirmation branch (see the notes below).
	// Operations that need manual confirmation (ApprovalClass.ATTENDED, e.g. a live start) first return a confirmation record;
	// backtest.run.start is OWNER_GUARDED, does not take this branch and gets the outcome directly.
	if (value.status === "confirmation_required") {
		const confirmation = value.confirmation as Confirmation
		if (!await confirmationHandler(confirmation, { operationId, args, context: options.context ?? {} })) throw new OperationCancelled()
		const confirmed = await post(`/app/api/confirmations/${confirmation.result_ref}`, {
			revision: confirmation.revision,
			binding_id: confirmation.binding_id,
		})
		return result<T>(confirmed as Outcome)
	}
	return result<T>(value as Outcome)
}
