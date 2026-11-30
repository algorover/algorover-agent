import { useCallback, useEffect, useRef, useState } from "react"
import { type DashboardError, dashboardError, errorMessage, tr } from "../../api/client"
import { callOperation, effectUnknown, newIdempotencyKey, OperationCancelled } from "../../api/operations"
import { behaviorTag } from "../../api/behaviorTag"
import type { DashboardRoute } from "../../app/routes"
import { runMetrics } from "../../model/metrics"
import type { AuthState, BacktestRequest, DeployRequest, Job, Run, StartBacktest, Strategy } from "../../model/types"
import { useConfirm } from "../../components/confirm/useConfirm"
import { type HostJob, waitForJob } from "../../api/jobs"
import { activeJob, jobView } from "./jobs"

/** Longest wait between job status reads after failures. */
const JOB_POLL_MAX_MS = 15_000

type RecommendationSelection = { slug: string; version: string }
type TrackedBehaviorJob = { startedAt: number; payload: Record<string, unknown> }
type Resolved = { package_digest: string; config_schema_digest: string }
type PendingBacktest = { request: string; key: string }
type PendingDeploy = { request: string; prepareKey: string; startKey: string; preparedRef?: string }

function marketplaceIdentity(strategies: Strategy[], name: string): { slug: string; version: string } {
	const strategy = strategies.find((item) => item.name === name)
	const slug = strategy?.marketplace?.slug
	const version = strategy?.marketplace?.version
	if (!slug || !version) throw new Error(tr("errors.marketplaceIdentityMissing"))
	return { slug, version }
}

export function useDashboardData(authState: AuthState, accountId: string | null, route: DashboardRoute, resolvedLocale: string) {
	const confirm = useConfirm()
	const [runs, setRuns] = useState<Run[]>([])
	const [strategies, setStrategies] = useState<Strategy[]>([])
	const [job, setJob] = useState<Job | null>(null)
	const [loading, setLoading] = useState(true)
	/** The installed list was read for this account (an empty list is then a fact, not a gap). */
	const [strategiesLoaded, setStrategiesLoaded] = useState(false)
	const [error, setError] = useState<DashboardError | null>(null)
	const localLoadRequest = useRef(0)
	const accountEpoch = useRef(0)
	const trackedBehaviorJobs = useRef<Record<string, TrackedBehaviorJob>>({})
	const strategiesRef = useRef<Strategy[]>([])
	const pendingBacktest = useRef<PendingBacktest | null>(null)
	const pendingDeploy = useRef<PendingDeploy | null>(null)

	useEffect(() => {
		localLoadRequest.current += 1
		accountEpoch.current += 1
		trackedBehaviorJobs.current = {}
		strategiesRef.current = []
		pendingBacktest.current = null
		pendingDeploy.current = null
		setRuns([]); setStrategies([]); setStrategiesLoaded(false); setJob(null); setError(null)
		if (authState !== "authenticated") setLoading(false)
	}, [accountId, authState])

	const loadStrategies = useCallback(async () => {
		const value = await callOperation<{ strategies: Strategy[] }>("strategy.installed.view", { locale: resolvedLocale })
		strategiesRef.current = value.strategies
		return value.strategies
	}, [resolvedLocale])

	const refreshAll = useCallback(async () => {
		const request = ++localLoadRequest.current
		setLoading(true); setError(null)
		try {
			const [list, installed] = await Promise.all([
				callOperation<{ runs: Run[] }>("backtest.result.browse", { limit: 200 }),
				loadStrategies(),
			])
			if (request !== localLoadRequest.current) return
			setRuns(list.runs.map((run) => ({ ...run, metrics: runMetrics(run) })))
			setStrategies(installed)
			setStrategiesLoaded(true)
		} catch (failure) { if (request === localLoadRequest.current) setError(dashboardError(failure, tr("errors.loadState"))) }
		finally { if (request === localLoadRequest.current) setLoading(false) }
	}, [loadStrategies])

	const tagBacktestResult = useCallback((next: Job) => {
		const tracked = trackedBehaviorJobs.current[next.job_id]
		if (!tracked || !["COMPLETE", "FAILED"].includes(next.status)) return
		delete trackedBehaviorJobs.current[next.job_id]
		const success = next.status === "COMPLETE"
		behaviorTag({
			event: success ? "backtest_success" : "backtest_failure",
			payload: {
				...tracked.payload,
				run_id: next.run_id,
				success,
				duration_ms: Math.round(performance.now() - tracked.startedAt),
				...(success ? {} : { error_code: (next.error_code ?? "UNKNOWN_ERROR").toUpperCase() }),
			},
		})
	}, [])

	useEffect(() => { if (authState === "authenticated") void refreshAll() }, [refreshAll, authState])
	useEffect(() => {
		if (authState !== "authenticated") return
		let cancelled = false
		// When the page is refreshed or reopened, job.list finds the jobs still running and polling continues.
		// Job records live on the Host's disk and the child process is independent of the page, so closing the
		// page does not affect the backtest.
		void callOperation<{ jobs: HostJob[] }>("job.list", { limit: 20 }).then(({ jobs }) => {
			if (cancelled) return
			const active = jobs.map((item) => jobView(item)).find(activeJob)
			if (active) setJob((current) => current ?? active)
		}).catch(() => undefined)
		return () => { cancelled = true }
	}, [accountId, authState])
	useEffect(() => {
		// Job polling: call job.status.get every second (Host -> JobsService.status -> JobExecutor.status) and
		// retry failures with exponential backoff; jobView maps the Host's job record to the banner state
		// (features/dashboard/jobs.ts).
		// After the job ends (no longer active) refreshAll() pulls backtest.result.browse again, and only then
		// does the new result appear on the page.
		// Note: the state is not pushed; the Host also derives the latest state from the files the child process
		// wrote only at the time of this read.
		if (!job || !activeJob(job)) return
		let cancelled = false
		let timer: number | undefined
		const poll = (delay: number, failures: number) => {
			timer = window.setTimeout(async () => {
				try {
					const next = jobView(await callOperation<HostJob>("job.status.get", { job_ref: job.job_id }), job.kind)
					if (cancelled) return
					setJob(next)
					tagBacktestResult(next)
					if (!activeJob(next)) void refreshAll()
				} catch (failure) {
					if (cancelled) return
					if (failures === 0) setError(dashboardError(failure, tr("errors.loadState")))
					poll(Math.min(1000 * 2 ** (failures + 1), JOB_POLL_MAX_MS), failures + 1)
				}
			}, delay)
		}
		poll(1000, 0)
		return () => { cancelled = true; window.clearTimeout(timer) }
	}, [job, refreshAll, tagBacktestResult])

	const workspaceOverride = async (request: BacktestRequest | DeployRequest, periodDays: number | null) => {
		const projected = await callOperation<{ workspace_digest: string }>("workspace.configuration.get", {
			strategy: request.strategy, configuration: request.configuration, locale: "en", period_days: periodDays,
		})
		return {
			configuration: request.configuration,
			revision: request.configuration_revision,
			base_config_sha256: request.base_config_sha256,
			workspace_digest: projected.workspace_digest,
			period_days: periodDays,
		}
	}

	const startBacktest: StartBacktest = useCallback(async (request) => {
		const epoch = accountEpoch.current
		const signature = JSON.stringify(request)
		const pending = pendingBacktest.current?.request === signature
			? pendingBacktest.current : { request: signature, key: newIdempotencyKey("backtest") }
		pendingBacktest.current = pending
		try {
			const identity = marketplaceIdentity(strategiesRef.current, request.strategy)
			// A backtest on another exchange than the configuration's own: only this request names it (PRD 4.5).
			const overrides = { ...(request.venue ? { venue: request.venue } : {}), workspace: await workspaceOverride(request, request.period_days) }
			const resolved = await callOperation<Resolved>("strategy.configuration.resolve", {
				strategy_slug: identity.slug, strategy_version: identity.version, preset: request.configuration, overrides,
			})
			const started = await callOperation<{ job_ref: string }>("backtest.run.start", {
				strategy_slug: identity.slug, strategy_version: identity.version,
				package_digest: resolved.package_digest, config_schema_digest: resolved.config_schema_digest,
				preset: request.configuration, overrides, idempotency_key: pending.key,
			})
			pendingBacktest.current = null
			if (epoch !== accountEpoch.current) return false
			setError(null)
			trackedBehaviorJobs.current[started.job_ref] = { startedAt: performance.now(), payload: {
				strategy_id: request.strategy, configuration: request.configuration,
				backtest_period: `${request.period_days}d`, mode: "backtest" } }
			setJob({ job_id: started.job_ref, kind: "backtest", status: "QUEUED" })
			void refreshAll()
			return true
		} catch (failure) {
			// When the outcome is unknown (the request may have reached the Host) keep the idempotency key, so another click lands on the same job; drop it only on a definite failure.
			if (!effectUnknown(failure)) pendingBacktest.current = null
			if (epoch === accountEpoch.current)
				setError(dashboardError(failure, failure instanceof Error && !(failure instanceof OperationCancelled) && !("code" in failure)
					? failure.message : errorMessage(failure, tr("errors.startBacktest"))))
			return false
		}
	}, [refreshAll])

	const deploy = useCallback(async (request: DeployRequest): Promise<{ instanceId: string | null } | null> => {
		const epoch = accountEpoch.current
		const signature = JSON.stringify(request)
		const pending = pendingDeploy.current?.request === signature
			? pendingDeploy.current : { request: signature, prepareKey: newIdempotencyKey("prepare"),
				startKey: newIdempotencyKey("start") }
		pendingDeploy.current = pending
		try {
			const identity = marketplaceIdentity(strategiesRef.current, request.strategy)
			if (!pending.preparedRef) {
				const overrides = { workspace: await workspaceOverride(request, null) }
				// A trading command returns {command, result, snapshot_seq} (design/05 section 2).
				const prepared = await callOperation<{ result: { prepared_ref: string } }>("trading.instance.prepare", {
					venue: request.venue, mode: request.mode, strategy_slug: identity.slug, strategy_version: identity.version,
					preset: request.configuration, overrides, idempotency_key: pending.prepareKey,
				})
				pending.preparedRef = prepared.result.prepared_ref
			}
			const started = await callOperation<{ result?: { instance_id?: string } }>("trading.instance.start", {
				venue: request.venue, mode: request.mode, prepared_ref: pending.preparedRef,
				idempotency_key: pending.startKey,
			}, { context: {
				name: strategiesRef.current.find((item) => item.name === request.strategy)?.display_name || request.strategy,
				preset: request.configuration, venue: request.venue, mode: request.mode } })
			pendingDeploy.current = null
			if (epoch !== accountEpoch.current) return null
			setError(null)
			behaviorTag({ event: request.mode === "live" ? "live_start_success" : "demo_start_success",
				payload: { strategy_id: identity.slug, strategy_version: identity.version, venue: request.venue, mode: request.mode } })
			// A replayed command may not repeat the instance: the deployment still succeeded.
			return { instanceId: started?.result?.instance_id ?? null }
		} catch (failure) {
			if (!effectUnknown(failure)) pendingDeploy.current = null
			if (failure instanceof OperationCancelled) return null
			if (epoch === accountEpoch.current)
				setError(dashboardError(failure, failure instanceof Error && !("code" in failure) ? failure.message : errorMessage(failure, tr("errors.deploy"))))
			behaviorTag({ event: request.mode === "live" ? "live_start_failure" : "demo_start_failure",
				payload: { venue: request.venue, mode: request.mode, error_code: "UNKNOWN_ERROR" } })
			return null
		}
	}, [confirm])

	const remove = async (name: string, label: string) => {
		if (!await confirm({ title: tr("common.deleteAction"), description: tr("errors.deleteConfirm", { label }), confirmLabel: tr("common.deleteAction"), destructive: true })) return
		try {
			await callOperation("strategy.uninstall", { strategy: name })
			await refreshAll()
		} catch (failure) {
			setError(dashboardError(failure, errorMessage(failure, tr("errors.delete"))))
		}
	}

	const selectRecommendation = async (card: RecommendationSelection, installedName?: string) => {
		if (!installedName) {
			const started = await callOperation<{ job_ref: string }>("strategy.install", {
				strategy_slug: card.slug, strategy_version: card.version, idempotency_key: newIdempotencyKey("install"),
			}).catch((failure: unknown) => { throw new Error(errorMessage(failure, tr("marketplace.installError"))) })
			await waitForJob(started.job_ref)
		}
		const refreshed = await loadStrategies()
		const verified = refreshed.find((item) => item.marketplace?.slug === card.slug && item.marketplace.version === card.version
			&& (!installedName || item.name === installedName))
		if (!verified) throw new Error(tr("marketplace.installVerificationError"))
		setStrategies(refreshed)
		return verified
	}

	const reportError = useCallback((message: string, failure?: unknown) =>
		setError(message ? dashboardError(failure, message) : null), [])

	return { error, job, loading, refreshAll, remove, reportError, runs, selectRecommendation, startBacktest, deploy, strategies, strategiesLoaded, setJob, route }
}
