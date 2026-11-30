import { useCallback, useEffect, useRef, useState } from "react"
import i18n from "../../i18n"
import { errorMessage, tr } from "../../api/client"
import { type CustomStrategySummary, deleteCustomStrategy, listCustomStrategies } from "../../api/customStrategies"
import { OperationError } from "../../api/operations"
import type { CustomStrategyTarget } from "../../app/handoff"
import type { LiveTarget } from "../../app/routes"
import { forgetViews, isText, useRemembered } from "../../app/viewMemory"
import { Empty } from "../../components/Empty"
import { StrategyCard } from "../../components/StrategyCard"
import { useConfirm } from "../../components/confirm/useConfirm"
import { Badge } from "../../components/ui/badge"
import { Input } from "../../components/ui/input"
import { useLocale } from "../../i18n/LocaleProvider"
import { runMetrics } from "../../model/metrics"
import { matchesStrategyQuery } from "../../model/strategySearch"
import type { Run, Strategy } from "../../model/types"
import { CustomStrategyDetail, type RenderWorkspace } from "./CustomStrategyDetail"
import { SubmittedTag } from "./SubmitDialog"
import "./custom.scss"

function period(item: CustomStrategySummary): string {
	const run = item.latest_backtest
	if (!item.current) return tr("custom.noRevision")
	if (!run?.period?.start || !run.period.end) return tr("custom.notBacktested")
	const format = new Intl.DateTimeFormat(i18n.language, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" })
	return `${tr("marketplace.backtest")} · ${format.format(new Date(run.period.start))} – ${format.format(new Date(run.period.end))}`
}

/** Custom strategies: the list, or one custom strategy (from a card or a conversation link). */
/** Where the open strategy's page keeps its position: its tab, and the workspace `App` renders into it. */
const customDetailMemory = "custom.detail"

export function CustomStrategiesPage({
	strategies,
	runs,
	renderWorkspace,
	focus,
	onFocusHandled,
	onOpenLive,
	onChanged,
	onError,
}: {
	strategies: Strategy[]
	runs: Run[]
	renderWorkspace: RenderWorkspace
	focus: CustomStrategyTarget | null
	onFocusHandled: () => void
	onOpenLive: (target: LiveTarget | null) => void
	onChanged: () => Promise<void> | void
	onError: (message: string, failure: unknown) => void
}) {
	const { resolvedLocale } = useLocale()
	const [items, setItems] = useState<CustomStrategySummary[] | null>(null)
	const [instancesKnown, setInstancesKnown] = useState(true)
	const [error, setError] = useState("")
	// Remembered across sections and reloads: the opened strategy (by id) and the list's filter.
	const [openedId, setOpenedId] = useRemembered("custom.opened", "", isText)
	const [filter, setFilter] = useRemembered("custom.filter", "", isText)
	// The revision a link pointed at; it is not part of where the user was.
	const [focusRevision, setFocusRevision] = useState<number | null>(null)
	// Whether the open strategy came from memory rather than from a click or a link just now.
	const [restored, setRestored] = useState(() => Boolean(openedId))
	const openedRef = useRef(openedId)
	openedRef.current = openedId
	const open = useCallback((target: CustomStrategyTarget | null) => {
		const id = target?.customId ?? ""
		if (id !== openedRef.current) forgetViews(`${customDetailMemory}.`)
		setRestored(false)
		setFocusRevision(target?.revision ?? null)
		setOpenedId(id)
	}, [setOpenedId])
	const opened = Boolean(openedId)
	const confirm = useConfirm()

	const load = useCallback(async () => {
		try {
			const value = await listCustomStrategies(resolvedLocale)
			setItems(value.custom_strategies)
			setInstancesKnown(value.instances_known)
			setError("")
		} catch (failure) {
			setError(errorMessage(failure, tr("custom.loadError")))
		}
	}, [resolvedLocale])
	useEffect(() => { if (!opened) void load() }, [load, opened])
	useEffect(() => {
		if (!focus) return
		open(focus)
		onFocusHandled()
	}, [focus, onFocusHandled, open])

	if (opened)
		return (
			<CustomStrategyDetail
				key={openedId}
				customId={openedId}
				focusRevision={focusRevision}
				strategies={strategies}
				runs={runs}
				renderWorkspace={renderWorkspace}
				onBack={() => open(null)}
				onMissing={restored ? () => open(null) : undefined}
				onOpenLive={onOpenLive}
				onChanged={onChanged}
				onError={onError}
			/>
		)

	const remove = async (item: CustomStrategySummary) => {
		if (!await confirm({ title: tr("custom.delete"), destructive: true, confirmLabel: tr("custom.delete"),
			description: tr("custom.deleteConfirm", { name: item.display_name, count: item.revision_count }) })) return
		try {
			await deleteCustomStrategy(item.custom_id)
			await onChanged()
			await load()
		} catch (failure) {
			setError(failure instanceof OperationError && failure.code === "custom_strategy_in_use"
				? tr("custom.deleteInUse") : errorMessage(failure, tr("custom.saveError")))
		}
	}
	const visible = (items ?? []).filter((item) =>
		matchesStrategyQuery(filter, [item.display_name, ...(item.assets ?? [])]))

	return (
		<section className="custom-page grid grid-cols-[minmax(0,1fr)] gap-4.5">
			<div className="flex flex-col items-start gap-4 sm:flex-row sm:items-end sm:justify-between sm:gap-5">
				<div className="min-w-0">
					<p className="eyebrow">{tr("custom.eyebrow")}</p>
					<h2 className="m-0 text-[30px] leading-9 font-bold tracking-[-0.8px]">{tr("custom.title")}</h2>
					<p className="mt-2 mb-0 text-xs text-muted-foreground">{tr("custom.intro")}</p>
				</div>
				<Badge variant="pill" className="shrink-0">{tr("custom.local")}</Badge>
			</div>
			{error && <p className="dialog-error">{error}</p>}
			{!instancesKnown && <p className="custom-muted" role="status">{tr("custom.instancesUnknown")}</p>}
			{items === null && !error && <div className="runtime-empty">{tr("common.loading")}</div>}
			{items?.length === 0 && (
				<Empty art="start" label={tr("custom.empty")} detail={tr("custom.emptyHint")} />
			)}
			{items && items.length > 0 && (
				<section>
					<div className="strategies-filterbar my-2.5 flex flex-col items-stretch gap-3 lg:flex-row lg:items-end lg:justify-between">
						<div className="workspace-surface-title min-w-0">
							<h3 className="m-0 whitespace-nowrap text-sm font-semibold">{tr("custom.listTitle")}</h3>
							<p className="mt-1 mb-0 text-xs text-muted-foreground">{tr("custom.listHint")}</p>
						</div>
						<div className="strategies-toolbar grid grid-cols-1 items-center gap-2 sm:grid-cols-[minmax(12rem,1fr)_auto] lg:min-w-[24rem] lg:max-w-[32rem]">
							<Input className="min-w-0" value={filter} onChange={(event) => setFilter(event.target.value)}
								placeholder={tr("strategies.filter")} />
							<span className="whitespace-nowrap text-xs text-muted-foreground">{tr("custom.count", { count: visible.length })}</span>
						</div>
					</div>
					<div className="strategies-grid strategy-card-grid">
						{visible.map((item) => (
							<div key={item.custom_id}>
								<StrategyCard
									fixedHeight
									name={item.display_name}
									description={item.current?.change_summary || item.summary || tr("strategies.genericInfo")}
									assets={item.assets?.join(" · ") || tr("strategies.configureMarkets")}
									period={period(item)}
									metrics={item.latest_backtest ? runMetrics(item.latest_backtest as Run) : {}}
									status="installed"
									statusLabel={tr("custom.badge")}
									riskProfile={item.risk_profile ?? undefined}
									versionControl={<span className="custom-card-revision">{item.current ? `r${item.current.revision}` : tr("custom.noRevision")}</span>}
									tags={(
										<div className="custom-card-tags">
											<span className="custom-card-tag">{tr("custom.basedOn", { version: item.root.version })}</span>
											{item.instances.running > 0 && (
												<span className="custom-card-tag custom-card-running">{tr("custom.running", { count: item.instances.running })}</span>
											)}
											{item.draft.state === "modified" && <span className="custom-card-tag custom-card-draft">{tr("custom.draftPending")}</span>}
											<SubmittedTag item={item} className="custom-card-tag custom-card-submitted" />
										</div>
									)}
									showReturn
									onOpen={() => open({ customId: item.custom_id, revision: null })}
									onDelete={() => void remove(item)}
								/>
							</div>
						))}
					</div>
				</section>
			)}
		</section>
	)
}
