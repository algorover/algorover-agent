import { type ReactNode, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react"
import { ChevronLeft, Save, Send, Trash2, Undo2 } from "lucide-react"
import i18n from "../../i18n"
import { errorMessage, tr } from "../../api/client"
import {
	type CommitProblem,
	type CustomInstance,
	type CustomParameter,
	type CustomRevision,
	type CustomStrategyDetail as Detail,
	commitCustomStrategy,
	deleteCustomStrategy,
	getCustomStrategy,
	renameCustomStrategy,
	resetCustomDraft,
} from "../../api/customStrategies"
import { newIdempotencyKey, OperationError } from "../../api/operations"
import { requestLeave, type LiveTarget } from "../../app/routes"
import { oneOf, useRemembered } from "../../app/viewMemory"
import { useConfirm } from "../../components/confirm/useConfirm"
import { CopyIcon, EditIcon } from "../../components/icons"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import { Card } from "../../components/ui/card"
import { Input } from "../../components/ui/input"
import { Select } from "../../components/ui/select"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "../../components/ui/tabs"
import { useToast } from "../../components/ui/use-toast"
import { useLocale } from "../../i18n/LocaleProvider"
import { runMetrics } from "../../model/metrics"
import type { Run, Strategy } from "../../model/types"
import { LabelDialog } from "../../components/LabelDialog"
import { type BarTypeProblem, parameterBarTypeProblem } from "./markets"
import { BasketMarketPicker } from "./BasketMarketPicker"
import { MarketPicker } from "./MarketPicker"
import { SubmitDialog, SubmittedTag } from "./SubmitDialog"
import { useCustomStrategyRequests } from "./useCustomStrategyRequests"

type Tab = "run" | "parameters" | "history" | "files"

/** Renders the strategy workspace of one installed revision inside the custom strategy page. */
export type RenderWorkspace = (strategy: Strategy) => ReactNode

const pct = (value?: number | null) => (value == null ? "—" : `${value.toFixed(2)}%`)
const time = (value?: string) => (value ? new Date(value).toLocaleString(i18n.language) : "—")
const shown = (value: unknown) => (typeof value === "string" ? value : JSON.stringify(value))

function singleActiveInstance(instances: CustomInstance[] | null): LiveTarget | null {
	const active = (instances ?? []).filter((instance) => instance.actual !== "stopped")
	const only = active.length === 1 ? active[0] : null
	return only?.venue && only.mode ? { venue: only.venue, mode: only.mode, instanceId: only.instance_id } : null
}

function editable(parameter: CustomParameter): string {
	if (typeof parameter.value === "string") return parameter.value
	const compact = JSON.stringify(parameter.value)
	return structured(parameter) && compact.length > 60 ? JSON.stringify(parameter.value, null, 2) : compact
}

const structured = (parameter: CustomParameter) => !["integer", "number", "boolean", "string"].includes(parameter.value_type)

/** Descriptions wider than this (CJK and full-width characters count 2) start folded to two lines. */
const FOLDED_DESCRIPTION = 140
const textWidth = (text: string) => [...text].reduce((width, char) => width + (char.codePointAt(0)! >= 0x2e80 ? 2 : 1), 0)

function parsed(parameter: CustomParameter, text: string): unknown {
	const trimmed = text.trim()
	switch (parameter.value_type) {
		case "integer":
			return /^-?\d+$/.test(trimmed) ? Number(trimmed) : undefined
		case "number":
			return trimmed !== "" && Number.isFinite(Number(trimmed)) ? Number(trimmed) : undefined
		case "boolean":
			return trimmed === "true" ? true : trimmed === "false" ? false : undefined
		case "string":
			return text
		default:
			try {
				return JSON.parse(trimmed)
			} catch {
				return undefined
			}
	}
}

/** The strategy's own market fields: chosen with the market picker when the preset allows it. */
const MARKET_FIELDS = new Set(["instrument_id", "bar_type"])
/** A basket names its markets under strategy-specific names (``signal_instrument_id``, ``bar_types``). */
const BASKET_MARKET_FIELD = /(instrument_ids?|bar_types?)$/
/** Of those, the bars: their symbol follows the basket picker, which has no timeframe to choose. */
const BASKET_BAR_FIELD = /bar_types?$/

function chosenWithPicker(market: Detail["market"], parameter: CustomParameter): boolean {
	if (!market.retargetable) return false
	if (market.kind !== "basket") return MARKET_FIELDS.has(parameter.name)
	const value = parameter.value
	return BASKET_MARKET_FIELD.test(parameter.name)
		&& (typeof value === "string" || (Array.isArray(value) && value.every((item) => typeof item === "string")))
}

function problemText(problem: CommitProblem, market: Detail["market"]): string {
	const where = problem.file
		? problem.line ? tr("custom.problemAt", { file: problem.file, line: problem.line }) : problem.file
		: [problem.preset, problem.venue, problem.path].filter(Boolean).join(" · ")
	const message = localizedProblem(problem, market) ?? [problem.exception, problem.message].filter(Boolean).join(": ")
	return [where, message || problem.kind].filter(Boolean).join(" — ")
}

function localizedProblem(problem: CommitProblem, market: Detail["market"]): string | null {
	const basket = market.retargetable && market.kind === "basket"
	const fix = tr(basket ? "custom.fixWithBasketPicker" : market.retargetable ? "custom.fixWithPicker" : "custom.fixMarketsByHand")
	if (problem.kind === "bar_type_invalid" && problem.missing && problem.invalid && problem.example)
		return barTypeMessage({ missing: problem.missing, invalid: problem.invalid, example: problem.example } as BarTypeProblem)
	if (problem.kind === "market_mismatch" && problem.values && problem.provided) {
		const key = problem.path?.match(/bar_types?$/) ? "custom.barTypeNotInMarkets" : "custom.instrumentNotInMarkets"
		return `${tr(key, { values: problem.values.join(", "), provided: problem.provided.join(", ") || "—" })} ${fix}`
	}
	// The lists and ``backtest.markets`` disagree in the files themselves: the picker cannot add or
	// remove while they do, so the way out is the file or the draft as it was.
	if (problem.kind === "market_unused" && problem.values && problem.provided)
		return `${tr("custom.marketUnused", { values: problem.values.join(", "), provided: problem.provided.join(", ") || "—" })} ${tr("custom.fixListsByHand")}`
	if (problem.kind === "market_duplicate" && problem.values)
		return `${tr("custom.marketDuplicate", { values: problem.values.join(", ") })} ${tr("custom.fixListsByHand")}`
	// Only the strategy's own code refused these values (one instrument, a timeframe it does not trade):
	// say so around its words, which stay as they are, since the strategy decides what it can trade.
	const reason = [problem.exception, problem.message].filter(Boolean).join(": ")
	if (problem.kind === "parameter_value" && reason) return tr("custom.strategyRejected", { reason })
	return null
}

function barTypeMessage(problem: BarTypeProblem): string {
	const parts = (names: string[]) => names.map((name) => tr(`custom.barPart.${name}`)).join(tr("custom.barPartSeparator"))
	const text = problem.missing.length
		? tr("custom.barTypeMissing", { parts: parts(problem.missing) })
		: tr("custom.barTypeInvalid", { parts: parts(problem.invalid) })
	return `${text} ${tr("custom.barTypeFormat", { example: problem.example })}`
}

export function CustomStrategyDetail({
	customId,
	focusRevision,
	strategies,
	runs,
	renderWorkspace,
	onBack,
	onMissing,
	onOpenLive,
	onChanged,
	onError,
}: {
	customId: string
	focusRevision: number | null
	strategies: Strategy[]
	/** The dashboard's saved backtests; it is read again when a backtest job ends. */
	runs: Run[]
	/** The ordinary strategy workspace (backtest, results, deploy) for the current revision. */
	renderWorkspace: RenderWorkspace
	onBack: () => void
	/** The page reopened this strategy from memory and it no longer exists: leave quietly instead of showing an error. */
	onMissing?: () => void
	onOpenLive: (target: LiveTarget | null) => void
	/** The installed strategies changed (a revision was saved or the strategy deleted). */
	onChanged: () => Promise<void> | void
	/** Show a failure in the page's error notice (with its copied report). */
	onError: (message: string, failure: unknown) => void
}) {
	const { resolvedLocale } = useLocale()
	const confirm = useConfirm()
	const { toast } = useToast()
	const [detail, setDetail] = useState<Detail | null>(null)
	const [error, setError] = useState("")
	// A link to a revision opens its history; otherwise the tab the user left this strategy on.
	const [tab, setTab] = useRemembered<Tab>("custom.detail.tab", "run", oneOf("run", "parameters", "history", "files"),
		focusRevision ? "history" : undefined)
	const [edits, setEdits] = useState<Record<string, string>>({})
	const [summary, setSummary] = useState("")
	const [problems, setProblems] = useState<CommitProblem[]>([])
	const { busy: saving, refreshEpoch, beginRead, beginWrite, finishWrite, invalidate } = useCustomStrategyRequests()
	const readContext = useRef({ customId, locale: resolvedLocale })
	useLayoutEffect(() => { readContext.current = { customId, locale: resolvedLocale } }, [customId, resolvedLocale])
	const missing = useRef(onMissing)
	useLayoutEffect(() => { missing.current = onMissing }, [onMissing])
	const [renaming, setRenaming] = useState(false)
	const [submitting, setSubmitting] = useState(false)
	const commitKey = useRef<{ request: string; key: string } | null>(null)
	// A revision saved elsewhere (in a conversation) is not in the installed list this page
	// was given yet: refresh that list once instead of waiting for it forever.
	const [listRefresh, setListRefresh] = useState<{ name: string; done: boolean } | null>(null)
	const currentName = detail?.current?.strategy ?? null
	const listed = currentName !== null && strategies.some((item) => item.name === currentName)
	const refreshList = useCallback((name: string) => {
		setListRefresh({ name, done: false })
		void Promise.resolve(onChanged()).catch(() => undefined).finally(() => setListRefresh({ name, done: true }))
	}, [onChanged])
	useEffect(() => {
		if (currentName && !listed && listRefresh?.name !== currentName) refreshList(currentName)
	}, [currentName, listed, listRefresh, refreshList])

	const load = useCallback(async (afterWrite = false) => {
		const current = beginRead(afterWrite)
		if (!current) return
		try {
			const context = readContext.current
			const loaded = await getCustomStrategy(context.customId, context.locale)
			if (!current()) return
			setDetail(loaded)
			setError("")
		} catch (failure) {
			if (!current()) return
			if (missing.current && failure instanceof OperationError && failure.code === "custom_strategy_not_found") missing.current()
			else setError(errorMessage(failure, tr("custom.loadError")))
		}
	}, [beginRead])
	useEffect(() => { void load(); return invalidate }, [customId, resolvedLocale, refreshEpoch, load, invalidate])
	// Files edited outside the Dashboard show up when the user comes back to the page.
	useEffect(() => {
		const refresh = () => { if (document.visibilityState === "visible") void load() }
		document.addEventListener("visibilitychange", refresh)
		window.addEventListener("focus", refresh)
		return () => {
			document.removeEventListener("visibilitychange", refresh)
			window.removeEventListener("focus", refresh)
		}
	}, [load])
	// A backtest that ended while this page is open reaches the dashboard's run list (the Run tab
	// shows it): the revision history is read again when that list has a run of one of these
	// revisions the history does not show. Each state of the list asks once, so a run the history
	// never lists cannot keep it reloading.
	const runsChecked = useRef<Run[] | null>(null)
	useEffect(() => {
		if (!detail || runsChecked.current === runs) return
		runsChecked.current = runs
		const shownRuns = new Map(detail.revisions.map((item) => [item.strategy, new Set(item.backtests.map((run) => run.run_id))]))
		const missing = runs.some((run) =>
			(run.mode ?? "backtest") === "backtest" && shownRuns.get(run.strategy?.name ?? "")?.has(run.run_id) === false)
		if (missing) void load()
	}, [detail, runs, load])

	const parameters = useMemo(() => detail?.parameters.items ?? [], [detail])
	const invalid = parameters.filter((item) => item.name in edits && parsed(item, edits[item.name]) === undefined)
	// A hand-typed bar type is corrected in its field: saving it would only fail later as a parse error.
	const barProblems = useMemo(() => Object.fromEntries(parameters.flatMap((item) => {
		const problem = item.name in edits ? parameterBarTypeProblem(item.name, parsed(item, edits[item.name])) : null
		return problem ? [[item.name, problem]] : []
	})), [edits, parameters]) as Record<string, BarTypeProblem>
	const blocked = invalid.length > 0 || Object.keys(barProblems).length > 0
	const changed = useMemo(() => Object.fromEntries(parameters.flatMap((item) => {
		if (!(item.name in edits)) return []
		const value = parsed(item, edits[item.name])
		return value === undefined || JSON.stringify(value) === JSON.stringify(item.value) ? [] : [[item.name, value]]
	})), [edits, parameters])

	if (!detail || error)
		return (
			<section className="custom-detail">
				<button className="custom-back" onClick={onBack}>
					<ChevronLeft size={14} />
					{tr("custom.all")}
				</button>
				<div className="runtime-empty">{error || tr("common.loading")}</div>
				{error && <Button onClick={() => void load()} disabled={saving}>{tr("common.refresh")}</Button>}
			</section>
		)

	const current = detail.current
	// The current revision was already uploaded from this machine: submitting it again would only
	// repeat the upload, so the button waits for a new revision.
	const currentSubmitted = Boolean(current && detail.revisions.some((item) => item.revision === current.revision && item.submitted_at))
	const strategy = current ? strategies.find((item) => item.name === current.strategy) : undefined
	const pending = detail.draft.state !== "clean" || Object.keys(changed).length > 0
	const basket = detail.market.retargetable && detail.market.kind === "basket"
	const oldRunning = detail.revisions.filter((item) => !item.current && (item.instances ?? []).some((instance) => instance.actual !== "stopped"))

	const save = async () => {
		if (blocked || !beginWrite()) return
		const request = JSON.stringify({ changed, summary })
		// A retry of the same request (its outcome unknown) keeps its key and cannot save twice.
		if (commitKey.current?.request !== request) commitKey.current = { request, key: newIdempotencyKey("commit") }
		setProblems([])
		try {
			const result = await commitCustomStrategy(customId, {
				parameters: changed, changeSummary: summary, locale: resolvedLocale, idempotencyKey: commitKey.current.key,
			})
			commitKey.current = null
			if (result.committed && typeof result.revision === "object") {
				const synced = (result.synced ?? []).map((item) => `${item.field} ${shown(item.previous)} → ${shown(item.current)}`)
				toast({ description: tr("custom.saved", { name: detail.display_name, revision: result.revision.revision })
					+ (synced.length ? ` ${tr("custom.synced", { fields: synced.join(", ") })}` : "") })
				setEdits({})
				setSummary("")
				setDetail(null)
				await Promise.all([onChanged(), load(true)])
			} else if (result.unchanged) {
				toast({ description: tr("custom.unchanged", { revision: detail.current_revision }) })
				setEdits({})
			} else {
				setProblems(result.problems ?? [])
			}
		} catch (failure) {
			if (!(failure instanceof OperationError && failure.effectUnknown)) commitKey.current = null
			toast({ description: errorMessage(failure, tr("custom.saveError")), variant: "destructive" })
		} finally {
			finishWrite()
		}
	}
	const discard = async () => {
		if (!await confirm({ title: tr("custom.discardDraft"), description: tr("custom.discardConfirm", { revision: detail.current_revision }),
			confirmLabel: tr("custom.discardDraft"), destructive: true })) return
		if (!beginWrite()) return
		try {
			await resetCustomDraft(customId)
			setEdits({})
			setProblems([])
			setDetail(null)
			await load(true)
		} catch (failure) {
			toast({ description: errorMessage(failure, tr("custom.saveError")), variant: "destructive" })
		} finally {
			finishWrite()
		}
	}
	const remove = async () => {
		if (!await confirm({ title: tr("custom.delete"), destructive: true, confirmLabel: tr("custom.delete"),
			description: tr("custom.deleteConfirm", { name: detail.display_name, count: detail.revision_count }) })) return
		try {
			await deleteCustomStrategy(customId)
			await onChanged()
			onBack()
		} catch (failure) {
			toast({ description: failure instanceof OperationError && failure.code === "custom_strategy_in_use"
				? tr("custom.deleteInUse") : errorMessage(failure, tr("custom.saveError")), variant: "destructive" })
		}
	}
	const copyPath = async () => {
		try {
			await navigator.clipboard.writeText(detail.draft.path)
			toast({ description: tr("custom.copied") })
		} catch {
			/* The path stays selectable on the page. */
		}
	}

	return (
		<section className="custom-detail">
			<button className="custom-back" onClick={() => requestLeave(onBack)}>
				<ChevronLeft size={14} />
				{tr("custom.all")}
			</button>
			<div className="custom-detail-head">
				<div className="min-w-0">
					<p className="eyebrow">{tr("custom.title")}</p>
					<h2 className="custom-base-name">{detail.base_name}</h2>
					<div className="custom-name-line">
						<Badge variant="secondary">{tr("custom.badge")}</Badge>
						<b>{detail.label_text}</b>
						<span className="custom-revision">{current ? `r${current.revision}` : tr("custom.noRevision")}</span>
						<span className="custom-muted">{tr("custom.basedOn", { version: detail.root.version })}</span>
						<SubmittedTag item={detail} className="custom-card-tag custom-card-submitted" />
					</div>
				</div>
				<div className="custom-detail-actions">
					<Button variant="outline" onClick={() => setSubmitting(true)} disabled={saving || !current || currentSubmitted}
						title={!current ? tr("custom.submit.needsRevision") : currentSubmitted ? tr("custom.submit.currentSubmitted") : undefined}>
						<Send size={14} />
						{tr("custom.submit.action")}
					</Button>
					<Button variant="outline" onClick={() => setRenaming(true)} disabled={saving}>
						<EditIcon size={14} />
						{tr("custom.rename")}
					</Button>
					<Button variant="outline" className="custom-delete" onClick={() => void remove()} disabled={saving}>
						<Trash2 size={14} />
						{tr("custom.delete")}
					</Button>
				</div>
			</div>
			{!detail.instances.known && <p className="custom-muted" role="status">{tr("custom.instancesUnknown")}</p>}
			{oldRunning.map((item) => (
				<Card key={item.revision} className="custom-notice custom-notice-warning">
					<span>{tr("custom.oldRunning", {
						revision: item.revision, current: detail.current_revision,
						where: (item.instances ?? []).map((instance) => `${instance.mode ?? ""} ${instance.venue ?? ""}`.trim()).join(", "),
					})}</span>
					<div className="custom-notice-actions">
						<Button onClick={() => onOpenLive(singleActiveInstance(item.instances))}>{tr("custom.openTrading")}</Button>
					</div>
				</Card>
			))}
			{pending && (
				<Card className="custom-notice">
					<span>
						{detail.draft.state === "new" ? tr("custom.draftNew")
							: tr("custom.draftModified", { files: [...detail.draft.changed_files, ...Object.keys(changed).map((name) => `strategy.${name}`)].join(", ") || "—" })}
					</span>
					<div className="custom-notice-actions">
							<Input className="custom-summary-input" value={summary} disabled={saving} maxLength={500} placeholder={tr("custom.changeSummary")}
							aria-label={tr("custom.changeSummary")} onChange={(event) => setSummary(event.target.value)} />
						{detail.draft.state === "modified" && (
							<Button variant="outline" onClick={() => void discard()} disabled={saving}>
								<Undo2 size={14} />
								{tr("custom.discardDraft")}
							</Button>
						)}
						<Button onClick={() => void save()} disabled={saving || blocked}>
							<Save size={14} />
							{detail.current_revision ? tr("custom.saveRevision") : tr("custom.saveFirst")}
						</Button>
					</div>
				</Card>
			)}
			{problems.length > 0 && (
				<Card className="custom-notice custom-notice-error" role="alert">
					<b>{tr("custom.problemsTitle")}</b>
					<ul>
						{problems.map((problem, index) => <li key={index}>{problemText(problem, detail.market)}</li>)}
					</ul>
				</Card>
			)}
			<Tabs value={tab} onValueChange={(value) => requestLeave(() => setTab(value as Tab))} className="custom-tabs">
				<TabsList variant="line">
					<TabsTrigger value="run">{tr("custom.tabRun")}</TabsTrigger>
					<TabsTrigger value="parameters">{tr("custom.tabParameters")}</TabsTrigger>
					<TabsTrigger value="history">{tr("custom.tabHistory")}</TabsTrigger>
					<TabsTrigger value="files">{tr("custom.tabFiles")}</TabsTrigger>
				</TabsList>
				<TabsContent value="run">
					{!current ? (
						<Card className="custom-notice">{tr("custom.runNeedsRevision")}</Card>
					) : detail.revisions.some((item) => item.current && !item.installed) ? (
						<Card className="custom-notice custom-notice-error">{tr("custom.revisionMissing", { revision: current.revision })}</Card>
					) : strategy ? (
						renderWorkspace(strategy)
					) : listRefresh?.name === current.strategy && listRefresh.done ? (
						<Card className="custom-notice custom-notice-error">
							<span>{tr("custom.revisionUnlisted", { revision: current.revision })}</span>
							<div className="custom-notice-actions">
								<Button variant="outline" onClick={() => refreshList(current.strategy)}>{tr("common.refresh")}</Button>
							</div>
						</Card>
					) : (
						<div className="runtime-empty">{tr("common.loading")}</div>
					)}
				</TabsContent>
				<TabsContent value="parameters">
					<Card className="custom-parameters">
						<p className="custom-muted">
							{detail.parameters.source === "revision" ? tr("custom.parametersHint")
								: detail.current_revision ? tr("custom.parametersDraftModified") : tr("custom.parametersFromDraft")}
						</p>
						{detail.market.retargetable && detail.market.kind === "basket" ? (
							<BasketMarketPicker customId={customId} market={detail.market} disabled={saving}
								onApplyStarted={beginWrite} onApplyFinished={finishWrite}
								onApplied={async () => { setProblems([]); setDetail(null); await load(true) }} />
						) : detail.market.retargetable ? (
							<MarketPicker customId={customId} market={detail.market} disabled={saving}
								onApplyStarted={beginWrite} onApplyFinished={finishWrite}
								onApplied={async () => { setProblems([]); setDetail(null); await load(true) }} />
						) : (
							<p className="custom-muted custom-market-manual">{tr("custom.market.manual")}</p>
						)}
						<table>
							<colgroup>
								<col className="custom-parameter-name" />
								<col />
							</colgroup>
							<thead>
								<tr><th>{tr("custom.parameter")}</th><th>{tr("custom.value")}</th></tr>
							</thead>
							<tbody>
								{parameters.map((item) => {
									const text = edits[item.name] ?? editable(item)
									const bad = item.name in edits && parsed(item, edits[item.name]) === undefined
									const barProblem = barProblems[item.name]
									const chosen = chosenWithPicker(detail.market, item)
									const listed = Array.isArray(item.value) ? item.value as unknown[] : null
									return (
										<tr key={item.name}>
											<th scope="row">
												<code>{item.name}</code>
												{item.unit && <small> · {item.unit}</small>}
												{item.description && <ParameterDescription text={item.description} />}
											</th>
											<td>
												{chosen ? (
													<>
														{listed ? listed.map((value, index) => <code key={index} className="custom-value-chosen">{shown(value)}</code>)
															: <code className="custom-value-chosen">{shown(item.value)}</code>}
														<small className="custom-muted">
															{tr(!basket ? "custom.market.chosenAbove"
																: BASKET_BAR_FIELD.test(item.name) ? "custom.market.basket.barsFixed" : "custom.market.basket.chosenAbove")}
														</small>
													</>
												) : (
													<ParameterValue parameter={item} text={text} disabled={saving} invalid={bad || Boolean(barProblem)}
														onChange={(value) => setEdits((values) => ({ ...values, [item.name]: value }))} />
												)}
												{item.effective?.length ? (
													<small className="custom-effective">
														{tr("custom.effectiveValue", { configuration: item.effective[0].configuration, value: shown(item.effective[0].value) })}
													</small>
												) : null}
												{bad && <small className="custom-invalid">{tr("custom.invalidValue", { type: item.value_type })}</small>}
												{barProblem && <small className="custom-invalid">{barTypeMessage(barProblem)}</small>}
											</td>
										</tr>
									)
								})}
							</tbody>
						</table>
					</Card>
				</TabsContent>
				<TabsContent value="history">
					<div className="custom-history">
						{detail.revisions.map((item) => (
							<RevisionRow key={item.revision} revision={item} focused={item.revision === focusRevision} />
						))}
						{!detail.revisions.length && <Card className="custom-notice">{tr("custom.noRevision")}</Card>}
					</div>
				</TabsContent>
				<TabsContent value="files">
					<Card className="custom-files">
						<b>{tr("custom.directory")}</b>
						<div className="custom-path">
							<code>{detail.draft.path}</code>
							<Button variant="outline" size="sm" onClick={() => void copyPath()}>
								<CopyIcon size={14} />
								{tr("custom.copyPath")}
							</Button>
						</div>
						<p className="custom-muted">{tr("custom.directoryHint")}</p>
						{detail.draft.ignored_files.length > 0 && (
							<p className="custom-muted">{tr("custom.ignoredFiles", { files: detail.draft.ignored_files.join(", ") })}</p>
						)}
					</Card>
				</TabsContent>
			</Tabs>
			{submitting && current && (
				<SubmitDialog customId={customId} revision={current.revision} initialName={detail.display_name} locale={resolvedLocale} draftPending={pending}
					onOpenChange={setSubmitting}
					onSubmitted={(duplicate) => {
						setSubmitting(false)
						toast({ description: tr(duplicate ? "custom.submit.alreadySubmitted" : "custom.submit.submitted") })
						void load(true)
					}}
					onFailed={(message, failure) => {
						setSubmitting(false)
						onError(message, failure)
					}} />
			)}
			{renaming && (
				<LabelDialog
					open
					title={tr("custom.renameTitle")}
					description={tr("custom.renameHelp", { name: detail.base_name })}
					initial={detail.label.kind === "user" ? detail.label.text : ""}
					submitLabel={tr("common.save")}
					onOpenChange={setRenaming}
					onSubmit={async (label) => {
						const renamed = await renameCustomStrategy(customId, label, resolvedLocale)
						if (renamed.label_adjusted) toast({ description: tr("custom.labelAdjusted", { label: renamed.custom_strategy.label_text }) })
						setRenaming(false)
						await onChanged()
						invalidate()
						await load()
					}}
				/>
			)}
		</section>
	)
}

function ParameterValue({ parameter, text, invalid, disabled, onChange }: {
	parameter: CustomParameter
	text: string
	invalid: boolean
	disabled: boolean
	onChange: (text: string) => void
}) {
	const type = parameter.value_type
	if (type === "boolean" && (text === "true" || text === "false"))
		return (
				<Select ariaLabel={parameter.name} value={text} disabled={disabled} className="custom-value-boolean"
				options={[{ value: "true", label: "true" }, { value: "false", label: "false" }]} onValueChange={onChange} />
		)
	if (type === "integer" || type === "number")
		return (
				<Input value={text} disabled={disabled} aria-label={parameter.name} aria-invalid={invalid} className="custom-value-number"
				inputMode={type === "integer" ? "numeric" : "decimal"} spellCheck={false}
				onChange={(event) => onChange(event.target.value)} />
		)
	return (
		<GrowingTextarea value={text} label={parameter.name} disabled={disabled} invalid={invalid} onChange={onChange}
			multiline={structured(parameter) || text.includes("\n")}
			className={structured(parameter) ? "custom-value-text custom-value-json" : "custom-value-text"} />
	)
}

function GrowingTextarea({ value, label, invalid, disabled, multiline, className, onChange }: {
	value: string
	label: string
	invalid: boolean
	disabled: boolean
	multiline: boolean
	className: string
	onChange: (value: string) => void
}) {
	const area = useRef<HTMLTextAreaElement>(null)
	const fit = useCallback(() => {
		const element = area.current
		if (!element) return
		element.style.height = "auto"
		element.style.height = `${element.scrollHeight + element.offsetHeight - element.clientHeight}px`
	}, [])
	useLayoutEffect(fit, [fit, value])
	useEffect(() => {
		const element = area.current
		if (!element || typeof ResizeObserver === "undefined") return
		// Refit when the column width changes (wrapping changes), not when fitting changes the height.
		let width = element.clientWidth
		const observer = new ResizeObserver(() => {
			if (element.clientWidth === width) return
			width = element.clientWidth
			fit()
		})
		observer.observe(element)
		return () => observer.disconnect()
	}, [fit])
	return (
		<textarea ref={area} value={value} disabled={disabled} aria-label={label} aria-invalid={invalid} rows={1} spellCheck={false}
			className={className}
			onKeyDown={(event) => { if (event.key === "Enter" && !multiline) event.preventDefault() }}
			onChange={(event) => onChange(event.target.value)} />
	)
}

function ParameterDescription({ text }: { text: string }) {
	const [open, setOpen] = useState(false)
	const long = textWidth(text) > FOLDED_DESCRIPTION
	return (
		<>
			<p className={long && !open ? "custom-description folded" : "custom-description"}>{text}</p>
			{long && (
				<button type="button" className="custom-description-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
					{open ? tr("custom.descriptionLess") : tr("custom.descriptionMore")}
				</button>
			)}
		</>
	)
}

function RevisionRow({ revision, focused }: { revision: CustomRevision; focused: boolean }) {
	const latest = revision.backtests[0]
	const running = (revision.instances ?? []).filter((instance) => instance.actual !== "stopped").length
	const row = useRef<HTMLElement>(null)
	useEffect(() => { if (focused) row.current?.scrollIntoView?.({ block: "center" }) }, [focused])
	return (
		<Card ref={row} className={`custom-revision-row${focused ? " focused" : ""}`}>
			<div className="custom-revision-head">
				<b>r{revision.revision}</b>
				<Badge variant={revision.current ? "default" : "outline"}>
					{revision.current ? tr("custom.current") : tr("custom.oldRevision")}
				</Badge>
				<span className="custom-muted">{time(revision.created_at)}</span>
				{running > 0 && <Badge variant="secondary">{tr("custom.instances", { count: running })}</Badge>}
				{revision.submitted_at && <Badge variant="outline" title={time(revision.submitted_at)}>{tr("custom.submit.submitted")}</Badge>}
				{!revision.installed && <span className="custom-invalid">{tr("custom.revisionMissing", { revision: revision.revision })}</span>}
			</div>
			<p>{revision.change_summary}</p>
			{revision.changes && revision.changes.parameters.length > 0 && (
				<ul className="custom-changes">
					{revision.changes.parameters.map((change) => (
						<li key={change.name}><code>{change.name}</code> {shown(change.from)} → {shown(change.to)}</li>
					))}
				</ul>
			)}
			{revision.changes && revision.changes.files.length > 0 && (
				<p className="custom-muted">{tr("custom.filesChanged", { files: revision.changes.files.join(", ") })}</p>
			)}
			<p className="custom-muted">
				{latest
					? `${tr("custom.backtests", { count: revision.backtests.length })} · ${tr("marketplace.return")} ${pct(runMetrics(latest as Run).return_pct)}`
					: tr("custom.noBacktest")}
				{latest?.package_changed ? ` · ${tr("custom.packageChanged")}` : ""}
			</p>
		</Card>
	)
}
