import { BacktestAssumptions, backtestAssumptionCopy, venueDisplayName } from "@algorover/ui-kit"
import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { ChevronLeft, Info, Play, ReceiptText, Save } from "lucide-react"
import { tr } from "../../../api/client"
import { useLeaveGuard } from "../../../app/routes"
import { isText, recallView, rememberView } from "../../../app/viewMemory"
import { createCustomStrategy } from "../../../api/customStrategies"
import { callOperation } from "../../../api/operations"
import { behaviorTag } from "../../../api/behaviorTag"
import { DashboardErrorBoundary } from "../../../components/DashboardErrorBoundary"
import { Empty } from "../../../components/Empty"
import { EditIcon, MonitorIcon, RequiredMark } from "../../../components/icons"
import { PerformanceCharts } from "../../../components/PerformanceCharts"
import { Button } from "../../../components/ui/button"
import { Card } from "../../../components/ui/card"
import {
	Dialog,
	DialogContent,
	DialogDescription,
	DialogFooter,
	DialogHeader,
	DialogTitle,
} from "../../../components/ui/dialog"
import { Input } from "../../../components/ui/input"
import { Select } from "../../../components/ui/select"
import { runMetrics } from "../../../model/metrics"
import type { Deploy, Detail, Job, Run, StartBacktest, Strategy } from "../../../model/types"
import { BacktestFillsDialog } from "./BacktestFillsDialog"
import { useStrategyWorkspace, type SettingError } from "./useStrategyWorkspace"
import { formatLimit } from "./api"
import { useVenueAvailability } from "./useVenueAvailability"
import { brokerToCryptoBacktest, closedText, runClosed, runClosedText } from "./venueReasons"
import { WorkspaceDeployDialog } from "./WorkspaceDeployDialog"
import { WorkspaceConfigurationNotice } from "./WorkspaceConfigurationNotice"
import { LabelDialog } from "../../../components/LabelDialog"
import { useLocale } from "../../../i18n/LocaleProvider"
// Also rendered inside the custom strategy page, which never loads the strategies list.
import "../strategy.scss"

const pct = (value?: number) => (value == null ? "—" : `${value.toFixed(2)}%`)
const amount = (value?: number) =>
	value == null ? "—" : new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(value)
const signClass = (value?: number) =>
	value == null || value === 0 ? undefined : value > 0 ? "workspace-v1-positive-metric" : "workspace-v1-negative-metric"
const finiteRate = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value)
const runFees = (run: Run) => {
	if (Array.isArray(run.instrument_fees) && run.instrument_fees.length) return null
	if (run.venues?.length !== 1) return null
	const { maker_fee_bps: maker, taker_fee_bps: taker } = run.venues[0]
	return finiteRate(maker) && finiteRate(taker) ? { maker, taker } : null
}
const venuesWithFees = (run: Run) => run.venues?.filter((venue) => finiteRate(venue.maker_fee_bps) || finiteRate(venue.taker_fee_bps))
const runCurrency = (run: Run) => {
	if (run.venues?.length !== 1) return undefined
	const currency = run.venues[0].base_currency?.trim().toUpperCase()
	return currency && /^[A-Z0-9]{2,12}$/.test(currency) ? currency : undefined
}
const metricNumber = (value?: number) => (value == null ? "—" : value.toFixed(2))
const runVenue = (run: Run) => {
	const instrument = run.markets?.[0]?.instrument_id ?? ""
	return instrument.includes(".")
		? instrument
				.slice(instrument.lastIndexOf(".") + 1)
				.trim()
				.toUpperCase()
		: ""
}
const hasDydxParityAssumption = (run: Run) => run.settlement_exchange_rate_assumptions?.some(
	(item) => item.venue === "DYDX" && item.from_currency === "USD" && item.to_currency === "USDC" && item.rate === 1,
) ?? false
const runDuration = (run: Run) => {
	if (!run.period?.start || !run.period.end) return null
	return Math.round((new Date(run.period.end).getTime() - new Date(run.period.start).getTime()) / 86_400_000)
}
const reviewOptionLabel = (run: Run, latest: boolean) => {
	const duration = runDuration(run)
	return `${latest ? tr("strategies.latestBacktest") : run.run_id}${duration != null ? ` · ${duration}d` : ""}`
}
const reviewSummary = (run: Run) => {
	const completed = run.period?.end ? new Date(run.period.end).toLocaleString() : run.run_id
	const duration = runDuration(run)
	return `${completed}${duration != null ? ` · ${duration}d` : ""}`
}
const utc = (value?: string) => (value ? `${new Date(value).toLocaleString(undefined, { timeZone: "UTC" })} UTC` : "—")

const DEFAULT_BACKTEST_PERIOD_DAYS = 90
const BACKTEST_PERIOD_KEY = "algorover.backtest.period-days"
const readBacktestPeriodDays = () => {
	try {
		const value = Number(window.localStorage.getItem(BACKTEST_PERIOD_KEY))
		return Number.isInteger(value) && value > 0 ? value : DEFAULT_BACKTEST_PERIOD_DAYS
	} catch {
		return DEFAULT_BACKTEST_PERIOD_DAYS
	}
}
const writeBacktestPeriodDays = (value: number) => {
	try {
		window.localStorage.setItem(BACKTEST_PERIOD_KEY, String(value))
	} catch {
		// The choice still holds for this visit when browser storage is unavailable.
	}
}

export function StrategyWorkspaceV1({
	strategy,
	runs,
	startBacktest: submitBacktest,
	deploy: submitDeploy,
	onBack,
	embedded = false,
	onCustomized,
	memoryKey,
}: {
	strategy: Strategy
	runs: Run[]
	startBacktest: StartBacktest
	deploy: Deploy
	job: Job | null
	onBack: () => void
	/** Shown inside a custom strategy's page, which has its own title and back link. */
	embedded?: boolean
	/** A custom strategy was created from this (Marketplace) strategy; ``notice`` says so. */
	onCustomized?: (customId: string, notice: string) => void
	/** Where this workspace keeps its position (configuration, reviewed backtest) while the user is in another section. */
	memoryKey?: string
}) {
	const [rememberedConfiguration] = useState(() => {
		const name = memoryKey ? recallView(`${memoryKey}.configuration`) : undefined
		return isText(name) && name ? name : "default"
	})
	const model = useStrategyWorkspace(strategy.name, rememberedConfiguration)
	const { resolvedLocale } = useLocale()
	const [customizing, setCustomizing] = useState(false)
	const customizable = Boolean(onCustomized && strategy.source !== "custom" && strategy.marketplace?.slug && strategy.marketplace.version)
	const { workspace, draft, targetId, selectedTarget, loading, saving, error, dirty, valid, settingErrors, maxLeverageError, leverageNotice } = model
	const active = workspace?.active_configuration
	const availability = useVenueAvailability({
		slug: strategy.marketplace?.slug, version: strategy.marketplace?.version, preset: active?.base_preset,
	})
	const [reviewRunId, setReviewRunId] = useState("")
	const [review, setReview] = useState<Detail | null>(null)
	const [fillsOpen, setFillsOpen] = useState(false)
	const [saveOpen, setSaveOpen] = useState(false)
	const [saveMode, setSaveMode] = useState<"current" | "new">("current")
	const [saveName, setSaveName] = useState("")
	const [saveError, setSaveError] = useState("")
	// When the user wants to leave the current configuration with unsaved changes (switch configuration, go back to the list, move to another page): first record "what to do after leaving", then let the discard-changes dialog confirm.
	const [pendingLeave, setPendingLeave] = useState<(() => void) | null>(null)
	const [pendingAction, setPendingAction] = useState<"backtest" | "deploy" | null>(null)
	const [backtestOpen, setBacktestOpen] = useState(false)
	const [backtestVenue, setBacktestVenue] = useState("")
	// The period chosen last time, in any strategy; a period this workspace does not offer falls back to 90 days.
	const [chosenPeriodDays, setChosenPeriodDays] = useState(readBacktestPeriodDays)
	const periodDays = workspace?.capabilities.period_days.includes(chosenPeriodDays) ? chosenPeriodDays : DEFAULT_BACKTEST_PERIOD_DAYS
	const [deployOpen, setDeployOpen] = useState(false)
	const submittingRef = useRef(false)
	const [submitting, setSubmitting] = useState(false)

	const matchingRuns = useMemo(
		() =>
			runs.filter((run) => {
				if (run.mode !== "backtest" || run.strategy?.name !== strategy.name || !active) return false
				return (run.configuration?.name ?? run.strategy?.preset) === active.name
			}),
		[active, runs, strategy.name],
	)
	// Result display: runs (from backtest.result.browse) are filtered by "same strategy + same configuration name"
	// and the latest one is selected by default; once selected, backtest.result.view reads that backtest's details
	// (time series, positions, fills; see BacktestService.run_view).
	// The configuration name comes from the configuration snapshot in run.json; old records without a snapshot
	// fall back to matching by preset name.
	// Coming back to the workspace shows the backtest that was on screen; after that the latest one leads again,
	// so a backtest that just finished is the one shown.
	const reviewRestored = useRef(false)
	useEffect(() => {
		let runId = matchingRuns[0]?.run_id ?? ""
		if (!reviewRestored.current && matchingRuns.length) {
			reviewRestored.current = true
			const remembered = memoryKey ? recallView(`${memoryKey}.run`) : undefined
			if (matchingRuns.some((run) => run.run_id === remembered)) runId = remembered as string
		}
		setReviewRunId(runId)
	}, [matchingRuns, memoryKey])
	const activeName = active?.name
	useEffect(() => {
		if (memoryKey && activeName) rememberView(`${memoryKey}.configuration`, activeName)
	}, [activeName, memoryKey])
	useEffect(() => {
		if (memoryKey && reviewRunId) rememberView(`${memoryKey}.run`, reviewRunId)
	}, [memoryKey, reviewRunId])
	useEffect(() => {
		if (!reviewRunId) {
			setReview(null)
			return
		}
		let cancelled = false
		void callOperation<{ run: Detail }>("backtest.result.view", { run_ref: reviewRunId })
			.then(({ run }) => {
				if (!cancelled) setReview({ ...run, metrics: runMetrics(run) })
			})
			.catch(() => {
				if (!cancelled) setReview(null)
			})
		return () => {
			cancelled = true
		}
	}, [reviewRunId])

	const loadAvailability = availability.load
	useEffect(() => {
		if (!backtestOpen) return
		setBacktestVenue(workspace?.active_configuration.selected_target_id ?? "")
		loadAvailability()
	}, [backtestOpen, loadAvailability, workspace?.active_configuration.selected_target_id])
	useEffect(() => {
		if (!deployOpen) return
		loadAvailability()
	}, [deployOpen, loadAvailability])

	const canRun = Boolean(workspace?.strategy.venue_model_supported && active && !active.stale && !loading && !saving && valid)
	const requestAction = (action: "backtest" | "deploy") => {
		if (!canRun) return
		if (dirty) {
			setPendingAction(action)
			setSaveMode("current")
			setSaveOpen(true)
			return
		}
		if (action === "backtest") setBacktestOpen(true)
		else setDeployOpen(true)
	}
	const continuePendingAction = () => {
		const action = pendingAction
		setPendingAction(null)
		if (action === "backtest") setBacktestOpen(true)
		if (action === "deploy") setDeployOpen(true)
	}
	const settingHint = (problem: SettingError | undefined, limits?: { minimum: number; maximum: number }) =>
		problem === "required"
			? tr("common.required")
			: problem === "range" && limits
				? tr("strategies.valueRange", { min: formatLimit(limits.minimum), max: formatLimit(limits.maximum) })
				: ""
	const submitSave = async (event: FormEvent) => {
		event.preventDefault()
		setSaveError("")
		if (saveMode === "new") {
			const name = saveName.trim()
			if (!/^[a-z][a-z0-9_-]{0,79}$/.test(name)) {
				setSaveError(tr("strategies.nameInvalid"))
				return
			}
			if (workspace?.configurations.some((item) => item.name === name)) {
				setSaveError(tr("strategies.configurationExists", { name }))
				return
			}
			if (!(await model.saveAs(name))) return
		} else if (!(await model.saveCurrent())) return
		setSaveOpen(false)
		setSaveName("")
		continuePendingAction()
	}
	const askBeforeLeaving = useCallback((proceed: () => void) => setPendingLeave(() => proceed), [])
	// The sidebar, the account menu, browser back/forward and address bar links all change page and unmount the workspace, and the draft goes with it; the router asks here before changing page.
	useLeaveGuard(dirty ? askBeforeLeaving : null)
	const requestConfiguration = (name: string) => {
		if (name === active?.name) return
		if (dirty) askBeforeLeaving(() => void model.load(name))
		else void model.load(name)
	}
	const requestBack = () => {
		if (dirty) askBeforeLeaving(onBack)
		else onBack()
	}
	const discardNavigation = () => {
		const proceed = pendingLeave
		setPendingLeave(null)
		proceed?.()
	}
	const startBacktest = async () => {
		if (!active || !canRun || dirty || submittingRef.current) return
		submittingRef.current = true
		setSubmitting(true)
		try {
			const success = await submitBacktest({
				strategy: strategy.name,
				configuration: active.name,
				configuration_revision: active.revision,
				base_config_sha256: active.base_config_sha256,
				period_days: periodDays,
				...(backtestVenue && backtestVenue !== targetId ? { venue: backtestVenue } : {}),
			})
			behaviorTag({
				event: "backtest_started",
				payload: {
					strategy_id: strategy.marketplace?.slug ?? strategy.name,
					strategy_version: strategy.marketplace?.version,
					strategy_name: strategy.display_name || strategy.name,
					configuration: active.name,
					backtest_period: `${periodDays}d`,
					success,
				},
			})
			if (success) setBacktestOpen(false)
		} finally {
			submittingRef.current = false
			setSubmitting(false)
		}
	}
	const deploy = async (mode: "demo" | "live") => {
		if (!active || !canRun || dirty || submittingRef.current) return
		const venue = selectedTarget?.legs[0]?.venue
		if (!venue) return
		submittingRef.current = true
		setSubmitting(true)
		try {
			const success = await submitDeploy({
				mode,
				venue,
				strategy: strategy.name,
				configuration: active.name,
				configuration_revision: active.revision,
				base_config_sha256: active.base_config_sha256,
			})
			if (success) setDeployOpen(false)
		} finally {
			submittingRef.current = false
			setSubmitting(false)
		}
	}

	if (loading && !workspace)
		return (
			<section className="strategy-workspace">
				<div className="runtime-empty">{tr("common.loading")}</div>
			</section>
		)
	if (!workspace || !active || !draft || !selectedTarget)
		return (
			<section className="strategy-workspace">
				{!embedded && (
					<button className="back-link" onClick={onBack}>
						<ChevronLeft size={14} />
						{tr("strategies.all")}
					</button>
				)}
				<Card className="editor-card gap-0">
					<div className="editor-head">
						<h2>{strategy.display_name || strategy.name}</h2>
						{(strategy.description || strategy.summary) && <p>{strategy.description || strategy.summary}</p>}
					</div>
					<div className="strategy-runtime-empty">{error || tr("strategies.loadConfigError")}</div>
				</Card>
			</section>
		)
	const leg = selectedTarget.legs[0]
	const editable = workspace.strategy.venue_model_supported && selectedTarget.legs.length === 1
	const managedSizing = active.sizing?.method === "capital_fraction"
	const tradingPair = leg.markets.map((market) => market.instrument_id.replace(/\.[^.]+$/, "")).join(" · ")
	const reviewOptions = matchingRuns.map((run, index) => ({
		value: run.run_id,
		label: reviewOptionLabel(run, index === 0),
	}))
	const reviewFees = review ? runFees(review) : null
	const assumptionCopy = backtestAssumptionCopy(resolvedLocale)
	const targetOptions = active.targets.map((target) => ({ value: target.id, label: venueDisplayName(target.label) }))
	// The exchange selectors list what the Host says each exchange can do; a Host that cannot say keeps the old list.
	const venueData = availability.state.status === "ready" ? availability.state.data : null
	const venueItems = (venueData?.venues ?? []).filter((item) => active.targets.some((target) => target.id === item.venue))
	const configurationOptions = venueData
		? venueItems.map((item) => ({
				value: item.venue,
				label: venueDisplayName(active.targets.find((target) => target.id === item.venue)?.label ?? item.venue),
				// The configuration serves both backtests and trading; a venue that already supports backtests needs no execution client.
				disabled: runClosed(item) && item.backtest.ok !== true && item.venue !== targetId,
				// A backtest-only venue can be configured normally; the trading limit is explained in the deploy dialog.
				hint: runClosed(item) && item.backtest.ok === true ? undefined : runClosedText(item),
			}))
		: targetOptions
	// A venue that cannot be backtested is still shown with its disabled reason, so users do not take a missing option for an unsupported exchange.
	const backtestOptions = venueItems.map((item) => ({
		value: item.venue,
		label: venueDisplayName(active.targets.find((target) => target.id === item.venue)?.label ?? item.venue),
		hint: closedText(item.backtest),
		disabled: item.backtest.ok === false,
	}))
	const backtestTarget = active.targets.find((target) => target.id === backtestVenue) ?? selectedTarget
	const sessionDiffers = brokerToCryptoBacktest(venueData?.venues[0], venueData?.venues.find((item) => item.venue === backtestVenue))
	const backtestPair = backtestTarget.legs[0].markets.map((market) => market.instrument_id.replace(/\.[^.]+$/, "")).join(" · ")
	const backtestChoosable = venueData !== null && backtestOptions.length > 1
	const listingProblems = (venueData?.listings ?? []).filter((item) => item.status !== "fresh")
	const failedListings = listingProblems.filter((item) => item.status === "failed")
	const retryListings = () => availability.retry([...new Set(failedListings.map((item) => item.venue))])
	const venueNotice = listingProblems.length > 0 && (
		<small role="status" className="workspace-v1-venue-notice workspace-v1-dialog-note">
			{failedListings.length > 0
				? tr("strategies.venueListingFailed", { venues: [...new Set(failedListings.map((item) => venueDisplayName(item.venue)))].join(", ") })
				: tr("strategies.venueListingPending")}
			{failedListings.length > 0 && (
				<button type="button" onClick={retryListings}>
					{tr("strategies.venueListingRetry")}
				</button>
			)}
		</small>
	)

	return (
		<section className={`strategy-workspace strategy-workspace-v1${embedded ? " workspace-v1-embedded" : ""}`}>
			{!embedded && (
				<button className="back-link workspace-v1-back-link" onClick={requestBack}>
					<ChevronLeft size={14} />
					{tr("strategies.all")}
				</button>
			)}
			<div className="workspace-title workspace-v1-hero">
				<div className="workspace-v1-hero-copy" hidden={embedded}>
					<p className="eyebrow">{tr("strategies.workspace")}</p>
					<div className="workspace-v1-title-line">
						<h2>{strategy.display_name || workspace.strategy.display_name}</h2>
						<span className="workspace-v1-model-badge">
							{workspace.strategy.venue_model === "single_venue"
								? tr("strategies.singleVenueOnly")
								: tr("strategies.multiVenueOnly")}
						</span>
					</div>
					{(strategy.description || strategy.summary) && (
						<p className="workspace-v1-description">{strategy.description || strategy.summary}</p>
					)}
					<p className="workspace-v1-config-summary">{tr("strategies.selectedConfig", { name: active.name })}</p>
				</div>
				<div className="workspace-actions workspace-v1-actions">
					{customizable && (
						<Button variant="outline" size="lg" className="workspace-v1-customize" onClick={() => setCustomizing(true)}>
							<EditIcon size={16} />
							{tr("custom.customize")}
						</Button>
					)}
					<Button
						variant="outline"
						size="lg"
						className="live-action workspace-v1-deploy"
						onClick={() => requestAction("deploy")}
						disabled={!canRun}
					>
						<MonitorIcon size={16} />
						{tr("strategies.deploy")}
					</Button>
					<Button
						size="lg"
						className="workspace-v1-backtest-action"
						onClick={() => requestAction("backtest")}
						disabled={!canRun}
					>
						<Play size={16} fill="currentColor" />
						{tr("strategies.runBacktest")}
					</Button>
				</div>
			</div>
			{error && <p className="dialog-error">{error}</p>}
			{workspace.configuration_recovered && <p role="status">{tr("strategies.configurationRecovered")}</p>}
			{active.stale && (
				<WorkspaceConfigurationNotice conflicts={active.conflicts} disabled={saving || !valid}
					onSync={() => void model.saveCurrent()} />
			)}
			{!workspace.strategy.venue_model_supported && (
				<Card className="workspace-v1-alert border-[var(--warning-border)] bg-[var(--warning-soft)]">
					<b>{tr("strategies.unsupportedVenueModel")}</b>
				</Card>
			)}
			<div className="config-layout workspace-v1-layout">
				<aside className="config-sidebar workspace-v1-rail">
					<p className="nav-label">{tr("common.strategy")}</p>
					<div className="workspace-v1-strategy-choice active" aria-current="true">
						<strong>{strategy.display_name || strategy.name}</strong>
						<small>{tr("strategies.singleVenueOnly")}</small>
					</div>
					<div className="workspace-v1-rail-divider" />
					<p className="nav-label">{tr("strategies.configurations")}</p>
					{workspace.configurations.map((item) => (
						<button
							key={item.name}
							className={item.name === active.name ? "active" : ""}
							onClick={() => requestConfiguration(item.name)}
							disabled={loading}
						>
							{item.name}
						</button>
					))}
				</aside>
				<div className="config-editor workspace-v1-content">
					{review ? (
						<Card className="gap-0 strategy-performance workspace-v1-review">
							<div className="editor-head performance-review-head workspace-v1-review-head">
								<div>
									<h3>{tr("strategies.review")}</h3>
									<p>{reviewSummary(review)}</p>
								</div>
								<div className="workspace-v1-review-actions">
									<Button variant="outline" className="workspace-v1-fills-button" onClick={() => setFillsOpen(true)}>
										<ReceiptText aria-hidden="true" />
										{tr("strategies.fills.open")}
									</Button>
									<Select
										ariaLabel={tr("strategies.review")}
										value={reviewRunId}
										options={reviewOptions}
										onValueChange={setReviewRunId}
										className="workspace-v1-review-select"
									/>
								</div>
							</div>
							{/* The key must differ from the key of the chart below: a duplicate sibling key makes the dialog get built twice when the run changes after a backtest completes, and one copy cannot be closed. */}
							<BacktestFillsDialog key={`fills:${review.run_id}`} runId={review.run_id} open={fillsOpen} onOpenChange={setFillsOpen} />
							<dl className={reviewFees ? "backtest-period backtest-period-fees" : "backtest-period"}>
								<div>
									<dt>{tr("strategies.startTime")}</dt>
									<dd>{utc(review.period?.start)}</dd>
								</div>
								<div>
									<dt>{tr("strategies.endTime")}</dt>
									<dd>{utc(review.period?.end)}</dd>
								</div>
								<div>
									<dt>{tr("strategies.venue")}</dt>
									<dd>{venueDisplayName(runVenue(review) || selectedTarget.label)}</dd>
								</div>
								{reviewFees && (
									<div>
										<dt>{tr("strategies.backtestFees")}</dt>
										<dd>
											{assumptionCopy.maker} {reviewFees.maker} bps · {assumptionCopy.taker} {reviewFees.taker} bps
										</dd>
									</div>
								)}
							</dl>
							{/* Backtest assumption notes: with no content the whole block takes no space (hidden by :empty in the styles). */}
							<div className="workspace-v1-assumptions">
								{hasDydxParityAssumption(review) && (
									<p className="workspace-v1-assumption-note">
										<Info aria-hidden="true" />
										<span>{tr("strategies.dydxBacktestAssumptions")}</span>
									</p>
								)}
								<BacktestAssumptions
									locale={resolvedLocale}
									assumptions={review.assumptions}
									fees={review.instrument_fees}
									venues={reviewFees ? undefined : venuesWithFees(review)}
								/>
							</div>
							<div className="backtest-headline-metrics">
								<div className={signClass(review.metrics?.return_pct)}>
									<span>{tr("marketplace.return")}</span>
									<b>{pct(review.metrics?.return_pct)}</b>
								</div>
								{/* Only total P&L is shown; the realized/unrealized split stays in the result data. */}
								<div className={signClass(review.metrics?.total_pnl)}>
									<span>{tr("strategies.totalPnl")}</span>
									<b>{amount(review.metrics?.total_pnl)}
										{review.metrics?.total_pnl != null && runCurrency(review) && <small> {runCurrency(review)}</small>}
									</b>
								</div>
								<div>
									<span>{tr("strategies.maxDrawdown")}</span>
									<b>{pct(review.metrics?.max_drawdown_pct)}</b>
								</div>
								<div>
									<span>{tr("marketplace.sharpe")}</span>
									<b>{metricNumber(review.metrics?.sharpe)}</b>
								</div>
							</div>
							{review.timeseries?.length ? (
								<DashboardErrorBoundary key={review.run_id} scope="section">
									<PerformanceCharts
										equity={review.timeseries}
										markets={review.market_timeseries?.markets ?? []}
										positions={review.positions ?? []}
									/>
								</DashboardErrorBoundary>
							) : (
								<Empty art="start" label={tr("strategies.noArtifacts")} />
							)}
						</Card>
					) : (
						<Card className="gap-0 no-backtest workspace-v1-review">
							<b>{tr("strategies.noBacktest", { name: active.name })}</b>
							<span>{tr("strategies.noBacktestHint")}</span>
						</Card>
					)}
					<Card className="gap-0 editor-card workspace-v1-setup">
						<div className="editor-head workspace-v1-setup-head">
							<div>
								<p className="eyebrow">{tr("strategies.executionSetup")}</p>
								<h3>{tr("strategies.venueAccount")}</h3>
								<p>{tr("strategies.exchangeFacingOnly")}</p>
							</div>
							<span className="workspace-v1-model-badge">
								{workspace.strategy.venue_model === "single_venue"
									? tr("strategies.singleVenueOnly")
									: tr("strategies.multiVenueOnly")}
							</span>
						</div>
						<div className="workspace-v1-declaration">
							<b>{tr("strategies.singleVenueOnly")}</b>
							<p>{tr("strategies.modelSingleHelp")}</p>
						</div>
						<div className="setting-grid workspace-v1-settings-grid">
							<label>
								{tr("strategies.venueSelect")}
								<Select
									ariaLabel={tr("strategies.venueSelect")}
									value={targetId}
									options={configurationOptions}
									onValueChange={model.setTargetId}
									onOpenChange={(open) => open && availability.load()}
									disabled={!editable}
								/>
								{venueNotice}
							</label>
							<label>
								<span className="workspace-v1-field-label">
									{tr("strategies.tradingPair")} <span aria-hidden="true">🔒</span>
								</span>
								<input disabled value={tradingPair} />
								<small>{tr("strategies.resolvedFromStrategy")}</small>
							</label>
							<label>
								<span className="workspace-v1-field-label">
									{tr("strategies.venueFields.starting_balance")}
									<RequiredMark className="-ml-0.5" />
								</span>
								<input
									type="number"
									min={leg.constraints.starting_balance?.minimum}
									max={leg.constraints.starting_balance?.maximum}
									value={draft.starting_balances[leg.id] ?? ""}
									onChange={(event) =>
										model.setValue(
											"starting_balances",
											leg.id,
											event.target.value === "" ? null : Number(event.target.value),
										)
									}
									aria-invalid={Boolean(settingErrors[`starting_balances.${leg.id}`])}
									disabled={!editable}
								/>
								<small>{settingHint(settingErrors[`starting_balances.${leg.id}`], leg.constraints.starting_balance)}</small>
							</label>
							{managedSizing && (
								<label>
									{tr("strategies.venueFields.default_leverage")}
									<Select
										ariaLabel={tr("strategies.venueFields.default_leverage")}
										value={String(draft.leverages[leg.id] ?? 1)}
										options={(leg.constraints.leverage_options ?? [1]).map((value) => ({ value: String(value), label: `${value}×` }))}
										onValueChange={(value) => model.setValue("leverages", leg.id, Number(value))}
										disabled={!editable}
									/>
									{leverageNotice && <small>{tr("strategies.leverageReset", { ...leverageNotice, venue: venueDisplayName(leverageNotice.venue) })}</small>}
								</label>
							)}
							{managedSizing && (
								<label>
									<span className="workspace-v1-field-label">
										{tr("strategies.venueFields.max_equivalent_leverage")}
										<RequiredMark className="-ml-0.5" />
									</span>
									<input
										type="number"
										min={active.sizing?.constraints.max_equivalent_leverage.minimum_exclusive ?? 0}
										max={active.sizing?.constraints.max_equivalent_leverage.maximum ?? 125}
										step="0.1"
										value={draft.max_equivalent_leverage ?? ""}
										onChange={(event) =>
											model.setValue(
												"max_equivalent_leverage",
												leg.id,
												event.target.value === "" ? null : Number(event.target.value),
											)
										}
										aria-invalid={Boolean(maxLeverageError)}
										disabled={!editable}
									/>
									<small>
										{maxLeverageError === "required"
											? tr("common.required")
											: maxLeverageError === "range"
												? tr("strategies.maxEquivalentLeverageRange", {
													min: active.sizing?.constraints.max_equivalent_leverage.minimum_exclusive,
													max: active.sizing?.constraints.max_equivalent_leverage.maximum,
												})
												: tr("strategies.maxEquivalentLeverageHint")}
									</small>
								</label>
							)}
							{managedSizing && (
								<label>
									<span className="workspace-v1-field-label">
										{tr("strategies.venueFields.order_fraction")} <span aria-hidden="true">🔒</span>
									</span>
									<input
										type="number"
										value={active.sizing?.defaults.order_fraction ?? ""}
										disabled
									/>
									<small>{tr("strategies.orderFractionHint")}</small>
								</label>
							)}
							<label>
								<span className="workspace-v1-field-label">
									{tr("strategies.venueFields.base_currency")} <span aria-hidden="true">🔒</span>
								</span>
								<input disabled value={leg.base_currency} />
							</label>
							<label>
								{tr("strategies.venueFields.maker_fee_bps")}
								<input
									type="number"

									value={draft.maker_fee_bps[leg.id] ?? ""}
									onChange={(event) =>
										model.setValue(
											"maker_fee_bps",
											leg.id,
											event.target.value === "" ? null : Number(event.target.value),
										)
									}
									aria-invalid={Boolean(settingErrors[`maker_fee_bps.${leg.id}`])}
									disabled={!editable}
								/>
								<small>{settingHint(settingErrors[`maker_fee_bps.${leg.id}`], leg.constraints.fee_bps)}</small>
							</label>
							<label>
								{tr("strategies.venueFields.taker_fee_bps")}
								<input
									type="number"

									value={draft.taker_fee_bps[leg.id] ?? ""}
									onChange={(event) =>
										model.setValue(
											"taker_fee_bps",
											leg.id,
											event.target.value === "" ? null : Number(event.target.value),
										)
									}
									aria-invalid={Boolean(settingErrors[`taker_fee_bps.${leg.id}`])}
									disabled={!editable}
								/>
								<small>{settingHint(settingErrors[`taker_fee_bps.${leg.id}`], leg.constraints.fee_bps)}</small>
							</label>
							<label>
								<span className="workspace-v1-field-label">
									{tr("strategies.venueFields.account_type")} <span aria-hidden="true">🔒</span>
								</span>
								<input disabled value={leg.account_type} />
							</label>
							<label>
								<span className="workspace-v1-field-label">
									{tr("strategies.venueFields.oms_type")} <span aria-hidden="true">🔒</span>
								</span>
								<input disabled value={leg.oms_type} />
							</label>
						</div>
						<p className="workspace-v1-assumption-note">{tr("strategies.feeAssumptionHint")}</p>
						<div className={`workspace-v1-savebar${dirty ? " is-dirty" : ""}`}>
							<div>
								<b>{dirty ? tr("strategies.unsaved") : tr("strategies.allChangesSaved")}</b>
								<small>
									{dirty ? tr("strategies.saveBeforeActions") : tr("strategies.saved", { name: active.name })}
								</small>
							</div>
							<div className="workspace-v1-save-actions">
								<Button
									onClick={() => {
										setSaveMode("current")
										setSaveOpen(true)
									}}
									disabled={saving || !valid}
								>
									<Save size={14} />
									{tr("strategies.saveConfig")}
								</Button>
							</div>
						</div>
					</Card>
				</div>
			</div>
			<Dialog open={saveOpen} onOpenChange={setSaveOpen}>
				<DialogContent className="workspace-v1-dialog workspace-v1-save-dialog">
					<form onSubmit={(event) => void submitSave(event)}>
						<DialogHeader>
							<p className="eyebrow">{tr("strategies.saveConfig")}</p>
							<DialogTitle>{tr("strategies.saveStrategySettings")}</DialogTitle>
							<DialogDescription>{tr("strategies.saveStrategyHelp", { name: active.name })}</DialogDescription>
						</DialogHeader>
						<div className="workspace-v1-save-modes">
							<Button
								className={saveMode === "current" ? "active" : ""}
								type="button"
								variant="outline"
								onClick={() => setSaveMode("current")}
							>
								<b>{tr("strategies.saveCurrent")}</b>
								<span>{tr("strategies.saveCurrentHelp")}</span>
							</Button>
							<Button
								className={saveMode === "new" ? "active" : ""}
								type="button"
								variant="outline"
								onClick={() => setSaveMode("new")}
							>
								<b>{tr("strategies.saveAsNew")}</b>
								<span>{tr("strategies.saveAsNewHelp")}</span>
							</Button>
						</div>
						{active.revision > 0 && (
							<Button
								className="workspace-v1-reset"
								variant="ghost"
								type="button"
								onClick={() => {
									void model.reset().then((done) => {
										if (done) setSaveOpen(false)
									})
								}}
								disabled={saving}
							>
								{tr("strategies.resetRecommended")}
							</Button>
						)}
						{saveMode === "new" && (
							<label className="workspace-v1-dialog-field">
								{tr("strategies.configName")}
								<Input
									autoFocus
									value={saveName}
									maxLength={80}
									aria-describedby="workspace-v1-save-name-hint"
									onChange={(event) => {
										setSaveName(event.target.value)
										setSaveError("")
									}}
								/>
								{/* The naming rule is shown before the user types, so a rejected name is never the first time they see it. */}
								<span id="workspace-v1-save-name-hint" className="workspace-v1-dialog-field-hint">
									{tr("strategies.nameHint")}
								</span>
							</label>
						)}
						{/* The reason the backend rejected a save is also shown in the dialog: the dialog covers the page, so the user cannot see an error written on the page. */}
						{(saveError || error) && <p className="dialog-error" role="alert">{saveError || error}</p>}
						<DialogFooter>
							<Button variant="outline" type="button" onClick={() => setSaveOpen(false)}>
								{tr("common.cancel")}
							</Button>
							<Button type="submit" disabled={saving}>
								{saveMode === "current" ? tr("strategies.saveCurrent") : tr("strategies.saveAsNew")}
							</Button>
						</DialogFooter>
					</form>
				</DialogContent>
			</Dialog>
			<Dialog
				open={pendingLeave != null}
				onOpenChange={(open) => {
					if (!open) setPendingLeave(null)
				}}
			>
				<DialogContent>
					<DialogHeader>
						<DialogTitle>{tr("strategies.discardTitle")}</DialogTitle>
						<DialogDescription>{tr("strategies.discardCopy", { name: active.name })}</DialogDescription>
					</DialogHeader>
					<DialogFooter>
						<Button variant="outline" onClick={() => setPendingLeave(null)}>
							{tr("common.cancel")}
						</Button>
						<Button variant="destructive" onClick={discardNavigation}>
							{tr("strategies.discard")}
						</Button>
					</DialogFooter>
				</DialogContent>
			</Dialog>
			<Dialog open={backtestOpen} onOpenChange={setBacktestOpen}>
				<DialogContent className="workspace-v1-dialog workspace-v1-backtest-dialog">
					<DialogHeader>
						<p className="eyebrow">{tr("strategies.runBacktest")}</p>
						<DialogTitle>{tr("strategies.reviewBacktest")}</DialogTitle>
						<DialogDescription>{tr("strategies.reviewBacktestHelp")}</DialogDescription>
					</DialogHeader>
					<BacktestAssumptions locale={resolvedLocale} assumptions={backtestTarget.legs[0]?.backtest_assumptions ?? []} />
					<div className="workspace-v1-dialog-grid">
						<label>
							{backtestChoosable ? (
								<>
									{tr("strategies.backtestVenue")}
									<Select
										ariaLabel={tr("strategies.backtestVenue")}
										value={backtestVenue}
										options={backtestOptions}
										onValueChange={setBacktestVenue}
									/>
									{backtestVenue !== targetId ? (
										<small className="workspace-v1-dialog-note">{tr("strategies.backtestVenueDiffers", { venue: venueDisplayName(selectedTarget.label) })}</small>
									) : (
										<small className="workspace-v1-dialog-note">{tr("strategies.backtestVenueHelp")}</small>
									)}
									{sessionDiffers ? (
										<small className="workspace-v1-dialog-note">{tr("strategies.backtestSessionDiffers")}</small>
									) : null}
									{venueNotice}
								</>
							) : (
								<>
									<span className="workspace-v1-field-label">
										{tr("strategies.venueSelect")} <span aria-hidden="true">🔒</span>
									</span>
									<Select
										ariaLabel={tr("strategies.venueSelect")}
										value={targetId}
										options={[{ value: targetId, label: venueDisplayName(selectedTarget.label) }]}
										onValueChange={() => undefined}
										disabled
									/>
									<small className="workspace-v1-dialog-note">{tr("strategies.setInVenueSetup")}</small>
									{venueNotice}
								</>
							)}
						</label>
						<label>
							<span className="workspace-v1-field-label">
								{tr("strategies.tradingPair")} <span aria-hidden="true">🔒</span>
							</span>
							<Input disabled value={backtestPair} />
						</label>
						<div className="workspace-v1-dialog-field-block">
							<span>{tr("strategies.backtestPeriod")}</span>
							<div className="workspace-v1-period-control" role="group" aria-label={tr("strategies.backtestPeriod")}>
								{workspace.capabilities.period_days.map((days) => (
									<button
										type="button"
										key={days}
										className={periodDays === days ? "active" : ""}
										onClick={() => {
											writeBacktestPeriodDays(days)
											setChosenPeriodDays(days)
										}}
									>
										{days}D
									</button>
								))}
							</div>
							<small className="workspace-v1-dialog-note">{tr("strategies.periodOnly")}</small>
						</div>
						<label>
							<span className="workspace-v1-field-label">
								{tr("strategies.venueFields.starting_balance")} <span aria-hidden="true">🔒</span>
							</span>
							<Input disabled value={String(draft.starting_balances[leg.id])} />
							<small className="workspace-v1-dialog-note">{tr("strategies.setInVenueSetup")}</small>
						</label>
						<label>
							<span className="workspace-v1-field-label">
								{tr("strategies.venueFields.base_currency")} <span aria-hidden="true">🔒</span>
							</span>
							<Input disabled value={backtestTarget.legs[0].base_currency} />
						</label>
					</div>
					<DialogFooter>
						<Button variant="outline" onClick={() => setBacktestOpen(false)}>
							{tr("common.cancel")}
						</Button>
						<Button disabled={submitting} onClick={() => void startBacktest()}>
							<Play size={14} />
							{tr("strategies.startBacktest")}
						</Button>
					</DialogFooter>
				</DialogContent>
			</Dialog>
			{customizing && strategy.marketplace?.slug && strategy.marketplace.version && (
				<LabelDialog
					open
					title={tr("custom.customizeTitle")}
					description={tr("custom.customizeHelp", { name: strategy.display_name || strategy.name })}
					submitLabel={tr("custom.create")}
					onOpenChange={setCustomizing}
					onSubmit={async (label) => {
						const source = { slug: strategy.marketplace?.slug ?? "", version: strategy.marketplace?.version ?? "" }
						const created = await createCustomStrategy(source, label, resolvedLocale)
						setCustomizing(false)
						onCustomized?.(created.custom_strategy.custom_id, created.label_adjusted
							? tr("custom.labelAdjusted", { label: created.custom_strategy.label_text })
							: tr("custom.created", { name: created.custom_strategy.display_name }))
					}}
				/>
			)}
			{deployOpen && (
				<WorkspaceDeployDialog
					strategyDisplayName={strategy.display_name || workspace.strategy.display_name}
					configuration={active.name}
					venue={selectedTarget.legs[0]?.venue ?? selectedTarget.label}
					tradingPair={tradingPair}
					runAvailability={venueData?.venues.find((item) => item.venue === (selectedTarget.legs[0]?.venue ?? selectedTarget.id))}
					onClose={() => setDeployOpen(false)}
					onDeploy={deploy}
					submitting={submitting}
				/>
			)}
		</section>
	)
}
