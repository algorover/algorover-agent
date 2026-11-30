import type { HostJob } from "../../api/jobs"
import type { Job } from "../../model/types"

const statuses: Record<HostJob["state"], string> = {
	queued: "QUEUED", running: "RUNNING", cancelling: "STOPPING", completed: "COMPLETE",
	failed: "FAILED", cancelled: "STOPPED", unknown: "FAILED",
}
const kinds: Record<string, string> = { "backtest.start": "backtest", "data.prepare": "data", "strategy.install": "install" }

export function jobView(job: HostJob, kind?: string): Job {
	const progress = job.progress
	const runId = job.result && typeof job.result.run_id === "string" ? job.result.run_id : undefined
	const metrics = job.result?.metrics as { result_status?: unknown } | undefined
	const counted = job.state !== "failed" && job.state !== "cancelled" && job.state !== "unknown"
	return {
		job_id: job.job_ref,
		kind: kind ?? (job.kind ? kinds[job.kind] ?? job.kind : undefined),
		status: statuses[job.state] ?? "FAILED",
		error: job.failure?.code ?? null,
		error_code: job.failure?.code ?? null,
		failure: job.failure ?? undefined,
		run_id: runId,
		// A finished job is 100% (the executor reports all units done).
		percent: counted && progress && progress.total_units >= 1
			? Math.round(100 * progress.completed_units / progress.total_units) : undefined,
		stage: progress?.stage,
		stage_parameters: progress?.parameters,
		downloaded_bytes: progress?.downloaded_bytes,
		total_bytes: progress?.total_bytes,
		insolvent: job.state === "completed" && metrics?.result_status === "insolvent",
	}
}

export const activeJob = (job: Job | null) => Boolean(job && ["QUEUED", "RUNNING", "STOPPING"].includes(job.status))
