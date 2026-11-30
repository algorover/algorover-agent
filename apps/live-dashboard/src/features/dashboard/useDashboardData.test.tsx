// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { setConfirmationHandler } from "../../api/operations"
import { initializeI18n } from "../../i18n"
import { accepted, failed, needsConfirmation, stubOperations } from "../../test/operations"
import { waitForJob } from "../../api/jobs"
import { useDashboardData } from "./useDashboardData"

vi.mock("../../components/confirm/useConfirm", () => ({ useConfirm: () => vi.fn(async () => true) }))
vi.mock("../../api/behaviorTag", () => ({ behaviorTag: vi.fn(), behaviorErrorCode: () => "UNKNOWN_ERROR" }))

afterEach(() => {
	cleanup()
	vi.useRealTimers()
	vi.unstubAllGlobals()
	setConfirmationHandler(async () => false)
})

const installed = [{ name: "sample", display_name: "Sample", content_locale: "en", presets: ["default"],
	marketplace: { slug: "sample", version: "1.0.0" } }]
const request = { strategy: "sample", configuration: "default", configuration_revision: 2, base_config_sha256: "a".repeat(64) }
const reads = {
	"strategy.installed.view": () => ({ strategies: installed }),
	"backtest.result.browse": () => ({ runs: [] }),
	"job.list": () => ({ jobs: [] }),
	"workspace.configuration.get": () => ({ workspace_digest: "d".repeat(64) }),
	"strategy.configuration.resolve": () => ({ package_digest: "p".repeat(64), config_schema_digest: "c".repeat(64) }),
}

const loaded = async (hook: { result: { current: ReturnType<typeof useDashboardData> } }) => {
	await waitFor(() => expect(hook.result.current.loading).toBe(false))
	await waitFor(() => expect(hook.result.current.strategies).toHaveLength(1))
}

it("names another backtest exchange only in the request that chose it", async () => {
	await initializeI18n("en")
	const host = stubOperations({ ...reads, "backtest.run.start": () => accepted("job_other") })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 90, venue: "OKX" })).toBe(true) })
	const overrides = (name: string) => host.calls.find((call) => call.operation === name)?.args.overrides
	expect(overrides("strategy.configuration.resolve")).toMatchObject({ venue: "OKX", workspace: { configuration: "default" } })
	expect(overrides("backtest.run.start")).toMatchObject({ venue: "OKX" })
})

it("starts a backtest of the exact saved workspace configuration", async () => {
	await initializeI18n("en")
	const host = stubOperations({ ...reads, "backtest.run.start": () => accepted("job_backtest") })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 90 })).toBe(true) })
	const workspace = { configuration: "default", revision: 2, base_config_sha256: "a".repeat(64), workspace_digest: "d".repeat(64), period_days: 90 }
	expect(host.calls.find((call) => call.operation === "workspace.configuration.get")?.args).toEqual({
		strategy: "sample", configuration: "default", locale: "en", period_days: 90 })
	expect(host.calls.find((call) => call.operation === "strategy.configuration.resolve")?.args).toEqual({
		strategy_slug: "sample", strategy_version: "1.0.0", preset: "default", overrides: { workspace } })
	const start = host.calls.find((call) => call.operation === "backtest.run.start")?.args
	expect(start).toMatchObject({ strategy_slug: "sample", strategy_version: "1.0.0", package_digest: "p".repeat(64),
		config_schema_digest: "c".repeat(64), preset: "default", overrides: { workspace } })
	expect(String(start?.idempotency_key)).toMatch(/^backtest-/)
	expect(hook.result.current.job).toMatchObject({ job_id: "job_backtest", kind: "backtest", status: "QUEUED" })
	expect(hook.result.current.error).toBeNull()
})

it("replays an uncertain backtest with the same idempotency key", async () => {
	await initializeI18n("en")
	let attempts = 0
	const host = stubOperations({ ...reads, "backtest.run.start": () => {
		attempts += 1
		return attempts === 1 ? failed("outcome_unknown", { effect: "unknown" }) : accepted("job_backtest")
	} })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 90 })).toBe(false) })
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 90 })).toBe(true) })
	const starts = host.calls.filter((call) => call.operation === "backtest.run.start")
	expect(starts).toHaveLength(2)
	expect(starts[0].args.idempotency_key).toBe(starts[1].args.idempotency_key)
})

it("shows a translated failure and starts nothing when the workspace changed", async () => {
	await initializeI18n("en")
	const host = stubOperations({ ...reads, "strategy.configuration.resolve": () => { throw new Error("workspace_identity_changed") } })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 30 })).toBe(false) })
	expect(hook.result.current.error?.message).toBe("The configuration changed after review. Reload it and try again.")
	// The notice keeps what a copied report needs to find the failure again.
	expect(hook.result.current.error).toMatchObject({ code: "workspace_identity_changed", operation: "strategy.configuration.resolve" })
	expect(host.operations()).not.toContain("backtest.run.start")
	expect(hook.result.current.job).toBeNull()
})

it("refuses to run a strategy that is not an exact Marketplace installation", async () => {
	await initializeI18n("en")
	stubOperations({ ...reads, "strategy.installed.view": () => ({ strategies: [{ ...installed[0], marketplace: null }] }) })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.startBacktest({ ...request, period_days: 30 })).toBe(false) })
	expect(hook.result.current.error?.message).toBe("This strategy is not an exact Marketplace installation.")
})

it("prepares a deployment and starts it only after the user confirms", async () => {
	await initializeI18n("en")
	const confirmations: string[] = []
	setConfirmationHandler(async (confirmation) => { confirmations.push(confirmation.result_ref); return true })
	const host = stubOperations({
		...reads,
		"trading.instance.prepare": () => ({ command: { command_id: "cmd_prep_1", state: "applied", reason: null }, result: { prepared_ref: "prep_1" }, snapshot_seq: 1 }),
		"trading.instance.start": needsConfirmation(() => ({ command: { command_id: "cmd_start_1", state: "applied", reason: null }, result: { instance_id: "si_1" }, snapshot_seq: 2 })),
	})
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.deploy({ ...request, mode: "demo", venue: "BINANCE" })).toEqual({ instanceId: "si_1" }) })
	expect(host.calls.find((call) => call.operation === "trading.instance.prepare")?.args).toMatchObject({
		venue: "BINANCE", mode: "demo", strategy_slug: "sample", strategy_version: "1.0.0", preset: "default",
		overrides: { workspace: { configuration: "default", revision: 2, period_days: null } } })
	expect(host.calls.find((call) => call.operation === "trading.instance.start")?.args).toMatchObject({
		venue: "BINANCE", mode: "demo", prepared_ref: "prep_1" })
	expect(confirmations).toHaveLength(1)
	expect(hook.result.current.error).toBeNull()
})

it("starts dYdX demo through the normal attended confirmation", async () => {
	await initializeI18n("en")
	const confirmation = vi.fn(async () => true)
	setConfirmationHandler(confirmation)
	const host = stubOperations({ ...reads,
		"trading.instance.prepare": () => ({ result: { prepared_ref: "prep_1" } }),
		"trading.instance.start": needsConfirmation(() => ({ result: { instance_id: "si_1" } })) })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.deploy({ ...request, mode: "demo", venue: "DYDX" })).toEqual({ instanceId: "si_1" }) })
	const start = host.calls.find((call) => call.operation === "trading.instance.start")?.args
	expect(start).toMatchObject({ venue: "DYDX", mode: "demo", prepared_ref: "prep_1" })
	expect(start).not.toHaveProperty("dydx_exclusive_operator_confirmed")
	expect(start).not.toHaveProperty("dydx_demo_single_order_confirmed")
	expect(confirmation).toHaveBeenCalledTimes(1)
})

it("replays an uncertain deployment start with its original prepared ref and key", async () => {
	await initializeI18n("en")
	let attempts = 0
	const host = stubOperations({ ...reads,
		"trading.instance.prepare": () => ({ result: { prepared_ref: "prep_1" } }),
		"trading.instance.start": () => {
			attempts += 1
			return attempts === 1 ? failed("outcome_unknown", { effect: "unknown" }) : { instance_id: "si_1" }
		},
	})
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	const deploy = { ...request, mode: "demo" as const, venue: "BINANCE" }
	await act(async () => { expect(await hook.result.current.deploy(deploy)).toBeNull() })
	// The start succeeded: a reply that does not name the instance must not turn it into a failure.
	await act(async () => { expect(await hook.result.current.deploy(deploy)).toEqual({ instanceId: null }) })
	expect(host.operations().filter((operation) => operation === "trading.instance.prepare")).toHaveLength(1)
	const starts = host.calls.filter((call) => call.operation === "trading.instance.start")
	expect(starts).toHaveLength(2)
	expect(starts[0].args).toMatchObject({ prepared_ref: "prep_1" })
	expect(starts[0].args.idempotency_key).toBe(starts[1].args.idempotency_key)
})

it("treats a declined confirmation as no deployment and no error", async () => {
	await initializeI18n("en")
	setConfirmationHandler(async () => false)
	const started = vi.fn(() => ({ instance_id: "si_1" }))
	stubOperations({ ...reads, "trading.instance.prepare": () => ({ command: { command_id: "cmd_prep_1", state: "applied", reason: null }, result: { prepared_ref: "prep_1" }, snapshot_seq: 1 }), "trading.instance.start": needsConfirmation(started) })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { expect(await hook.result.current.deploy({ ...request, mode: "live", venue: "BINANCE" })).toBeNull() })
	expect(started).not.toHaveBeenCalled()
	expect(hook.result.current.error).toBeNull()
})

it("follows a running job to completion and then reloads the runs once", async () => {
	await initializeI18n("en")
	let state = "running"
	const host = stubOperations({
		...reads,
		"job.list": () => ({ jobs: [{ job_ref: "job_1", kind: "backtest.start", state: "running" }] }),
		"job.status.get": () => ({ job_ref: "job_1", kind: "backtest.start", state, result: state === "completed" ? { run_id: "run-1" } : null }),
	})
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await waitFor(() => expect(hook.result.current.job?.status).toBe("RUNNING"))
	const browses = () => host.operations().filter((operation) => operation === "backtest.result.browse").length
	expect(browses()).toBe(1)
	state = "completed"
	await waitFor(() => expect(hook.result.current.job?.status).toBe("COMPLETE"), { timeout: 3000 })
	await waitFor(() => expect(browses()).toBe(2))
	expect(hook.result.current.job?.run_id).toBe("run-1")
})

it("keeps following a job after a failed status read", async () => {
	await initializeI18n("en")
	let reads_ = 0
	stubOperations({
		...reads,
		"job.list": () => ({ jobs: [{ job_ref: "job_1", kind: "backtest.start", state: "running" }] }),
		"job.status.get": () => {
			reads_ += 1
			if (reads_ === 1) throw new Error("trading_service_unavailable")
			return { job_ref: "job_1", kind: "backtest.start", state: "completed", result: { run_id: "run-1" } }
		},
	})
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await waitFor(() => expect(hook.result.current.job?.status).toBe("RUNNING"))
	await waitFor(() => expect(hook.result.current.job?.status).toBe("COMPLETE"), { timeout: 5000 })
	expect(reads_).toBe(2)
})

it("does not apply a backtest start that finishes after the account changed", async () => {
	await initializeI18n("en")
	let finish: (() => void) | undefined
	stubOperations({
		...reads,
		"backtest.run.start": () => new Promise((resolve) => { finish = () => resolve(accepted("job_old")) }),
	})
	const hook = renderHook(({ account }) => useDashboardData("authenticated", account, "strategies", "en"), { initialProps: { account: "first" } })
	await loaded(hook)
	let result: Promise<boolean> | undefined
	await act(async () => { result = hook.result.current.startBacktest({ ...request, period_days: 30 }) })
	await waitFor(() => expect(finish).toBeDefined())
	hook.rerender({ account: "second" })
	await act(async () => { finish?.(); expect(await result).toBe(false) })
	expect(hook.result.current.job).toBeNull()
})

it("uninstalls a strategy after confirmation and reloads the list", async () => {
	await initializeI18n("en")
	const host = stubOperations({ ...reads, "strategy.uninstall": () => ({ strategy: "sample", removed: true }) })
	const hook = renderHook(() => useDashboardData("authenticated", "account", "strategies", "en"))
	await loaded(hook)
	await act(async () => { await hook.result.current.remove("sample", "Sample") })
	expect(host.calls.find((call) => call.operation === "strategy.uninstall")?.args).toEqual({ strategy: "sample" })
	expect(host.operations().filter((operation) => operation === "strategy.installed.view")).toHaveLength(2)
})

it("turns a failed install job into its translated reason", async () => {
	await initializeI18n("en")
	stubOperations({ "job.status.get": () => ({ job_ref: "job_i", state: "failed", failure: { code: "strategy_install_unsafe" } }) })
	await expect(waitForJob("job_i")).rejects.toThrow("The strategy package failed safety checks and was not installed.")
})
