/** Host jobs (install, backtest, data): their status as ``job.status.get`` reports it. */

import { failureMessage, tr } from "./client"
import { callOperation } from "./operations"
import type { FailureEnvelope } from "../model/types"

export type HostJob = {
	job_ref: string
	state: "queued" | "running" | "cancelling" | "completed" | "failed" | "cancelled" | "unknown"
	progress?: {
		completed_units: number; total_units: number
		/** A stable stage code (``jobs.stages.<code>``) and the counts or labels that fill its text. */
		stage?: string; parameters?: Record<string, string | number>
		downloaded_bytes?: number; total_bytes?: number
	}
	failure?: FailureEnvelope | null
	result?: Record<string, unknown> | null
	kind?: string
	created_at?: string
}

export class JobFailure extends Error {
	readonly code?: string

	constructor(message: string, code?: string) {
		super(message)
		this.name = "JobFailure"
		this.code = code
	}
}

export async function waitForJob(jobRef: string, timeoutMilliseconds = 10 * 60_000): Promise<HostJob> {
	const deadline = Date.now() + timeoutMilliseconds
	for (;;) {
		const job = await callOperation<HostJob>("job.status.get", { job_ref: jobRef })
		if (job.state === "completed") return job
		if (["failed", "cancelled", "unknown"].includes(job.state))
			throw new JobFailure(failureMessage(job.failure, tr("marketplace.installError")), job.failure?.code)
		if (Date.now() > deadline) throw new Error(tr("marketplace.installError"))
		await new Promise((accept) => setTimeout(accept, 500))
	}
}
