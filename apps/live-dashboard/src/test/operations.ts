/** Test helper: answer Host operation calls from handlers instead of a Host. */

import { vi } from "vitest"
import { setSessionForTests } from "../api/session"

export type Call = { operation: string; args: Record<string, unknown> }
type Handler = (args: Record<string, unknown>) => unknown | Promise<unknown>

class Outcome {
	readonly body: Record<string, unknown>

	constructor(body: Record<string, unknown>) {
		this.body = body
	}
}

export const failed = (code: string, extra: Record<string, unknown> = {}) =>
	new Outcome({ status: "failed", output: null, job_ref: null, failure: { code, effect: "known_no_effect", retry_safe: false, ...extra } })

export const accepted = (jobRef: string) => new Outcome({ status: "accepted", output: null, job_ref: jobRef, failure: null })

export const needsConfirmation = (then: Handler) => ({ confirmation: then })

const json = (status: number, body: unknown) =>
	new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } })

export function stubOperations(handlers: Record<string, Handler | ReturnType<typeof needsConfirmation>>) {
	setSessionForTests("csrf-test")
	const calls: Call[] = []
	const pending = new Map<string, { handler: Handler; args: Record<string, unknown>; operation: string }>()
	const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
		const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url
		const path = new URL(url, "http://127.0.0.1:9797").pathname
		const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {}
		const run = async (operation: string, handler: Handler, args: Record<string, unknown>) => {
			calls.push({ operation, args })
			try {
				const value = await handler(args)
				if (value instanceof Outcome) return json(200, value.body)
				return json(200, { status: "completed", output: value ?? {}, job_ref: null, failure: null })
			} catch (error) {
				// An error thrown with ``parameters`` stands for an owner failure that carries them.
				const parameters = error instanceof Error && "parameters" in error ? (error as Error & { parameters: unknown }).parameters : undefined
				return json(200, { status: "failed", output: null, job_ref: null,
					failure: { code: error instanceof Error ? error.message : String(error), effect: "known_no_effect", retry_safe: false,
						...(parameters === undefined ? {} : { parameters }) } })
			}
		}
		const confirmation = path.match(/^\/app\/api\/confirmations\/(.+)$/)
		if (confirmation) {
			const item = pending.get(confirmation[1])
			if (!item) return json(409, { error: { code: "result_unavailable" } })
			pending.delete(confirmation[1])
			return run(item.operation, item.handler, item.args)
		}
		const match = path.match(/^\/app\/api\/operations\/(.+)$/)
		if (!match) return json(404, { error: { code: "not_found" } })
		const handler = handlers[match[1]]
		if (!handler) return json(400, { error: { code: "operation_unavailable" } })
		if (typeof handler === "object") {
			const ref = `rr_${match[1].replaceAll(".", "_")}_${pending.size + 1}`
			pending.set(ref, { handler: handler.confirmation, args: body, operation: match[1] })
			return json(200, { status: "confirmation_required", confirmation: { result_ref: ref, revision: 0, binding_id: "binding_test",
				snapshot: { kind: "attended_confirmation", title: match[1], summary: match[1] } } })
		}
		return run(match[1], handler, body)
	})
	vi.stubGlobal("fetch", fetchMock)
	return { calls, fetch: fetchMock, operations: () => calls.map((call) => call.operation) }
}
