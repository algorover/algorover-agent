import { useCallback, useEffect, useMemo, useRef } from "react"
import { tr } from "@/api/client"
import { behaviorTag } from "@/api/behaviorTag"
import { StrategyCard } from "../../components/StrategyCard"
import { FilterMenu } from "../../components/FilterMenu"
import { Badge } from "../../components/ui/badge"
import { Input } from "../../components/ui/input"
import { marketplacePublisherBacktest, runMetrics } from "@/model/metrics"
import { matchesStrategyQuery } from "@/model/strategySearch"
import type { Deploy, Job, MarketplaceStrategy, Metrics, PublisherBacktest, Run, StartBacktest, Strategy } from "@/model/types"
import { StrategyWorkspaceV1 } from "./workspace/StrategyWorkspaceV1"
import { forgetViews, isText, oneOf, useRemembered } from "../../app/viewMemory"
import "./strategy.scss"

const backtestPeriod = (run?: Run, publisherBacktest?: PublisherBacktest | null) => {
	const period = run ? run.period : publisherBacktest?.period
	if (!period?.start || !period.end) return tr("strategies.periodUnavailable")
	const formatDate = (value: string) => new Date(value).toISOString().slice(0, 10).replaceAll("-", "/")
	const label = run ? tr("marketplace.backtest") : tr("marketplace.publisherBacktest")
	return `${label} · ${formatDate(period.start)} – ${formatDate(period.end)}`
}

const resolvedMetrics = (publisherBacktest: PublisherBacktest | null | undefined, run?: Run): Metrics =>
	run ? runMetrics(run) : (publisherBacktest?.metrics ?? {})

const latestLocalBacktest = (strategy: Strategy, runs: Run[]) =>
	runs.find((candidate) => candidate.mode === "backtest" && candidate.strategy?.name === strategy.name)

const marketplaceIdentity = (slug: string, version: string) => `${slug}\u0000${version}`

const currentMarketplaceBacktest = (
	strategy: Strategy,
	marketplaceStrategies: ReadonlyMap<string, MarketplaceStrategy>,
): PublisherBacktest | undefined => {
	const identity = strategy.marketplace
	if (!identity?.slug || !identity.version) return undefined
	const current = marketplaceStrategies.get(marketplaceIdentity(identity.slug, identity.version))
	if (!current) return undefined
	if (current.content_sha256 && current.content_sha256 !== identity.content_sha256) return undefined
	return marketplacePublisherBacktest(current)
}

const strategyBehaviorPayload = (strategy: Strategy) => ({
	strategy_id: strategy.marketplace?.slug ?? strategy.name,
	strategy_version: strategy.marketplace?.version,
	strategy_name: strategy.display_name || strategy.name,
})

const workspaceMemory = "strategies.workspace"

export function StrategyOperations({
	strategies: installed,
	runs,
	startBacktest,
	deploy,
	job,
	remove,
	loaded = true,
	focusName,
	onFocusHandled,
	marketplaceStrategies = [],
	onCustomized,
}: {
	strategies: Strategy[]
	runs: Run[]
	startBacktest: StartBacktest
	deploy: Deploy
	job: Job | null
	remove: (name: string, label: string) => Promise<void>
	/** Whether the installed list has been read; a remembered strategy waits for it instead of flashing the list. */
	loaded?: boolean
	focusName: string
	onFocusHandled: () => void
	marketplaceStrategies?: MarketplaceStrategy[]
	/** A custom strategy was created from an installed one. */
	onCustomized?: (customId: string, notice: string) => void
}) {
	// Remembered across sections and reloads: the opened strategy and how the list was sorted and filtered.
	const [opened, setOpened] = useRemembered("strategies.opened", "", isText)
	const [sort, setSort] = useRemembered<"return" | "drawdown" | "sharpe">("strategies.sort", "sharpe", oneOf("return", "drawdown", "sharpe"))
	const [assetFilter, setAssetFilter] = useRemembered("strategies.filter", "", isText)
	const openedRef = useRef(opened)
	openedRef.current = opened
	const open = useCallback((name: string) => {
		if (name !== openedRef.current) forgetViews(`${workspaceMemory}.`)
		setOpened(name)
	}, [setOpened])
	// Custom strategy revisions are installed packages too; they have their own page.
	const strategies = useMemo(() => installed.filter((item) => item.source !== "custom"), [installed])
	const strategy = strategies.find((item) => item.name === opened)

	useEffect(() => {
		if (!focusName || !strategies.some((item) => item.name === focusName)) return
		const focused = strategies.find((item) => item.name === focusName)
		if (focused) {
			behaviorTag({
				event: "strategy_viewed",
				payload: { ...strategyBehaviorPayload(focused), source: "recommendation" },
			})
		}
		open(focusName)
		onFocusHandled()
	}, [focusName, onFocusHandled, open, strategies])
	// The remembered strategy was removed while the user was elsewhere: show the list.
	useEffect(() => {
		if (loaded && opened && !strategies.some((item) => item.name === opened)) open("")
	}, [loaded, open, opened, strategies])

	if (strategy) {
		return <StrategyWorkspaceV1 strategy={strategy} runs={runs} startBacktest={startBacktest} deploy={deploy} job={job}
			onBack={() => open("")} onCustomized={onCustomized} memoryKey={`${workspaceMemory}.${strategy.name}`} />
	}
	if (opened && !loaded) return <div className="runtime-empty">{tr("common.loading")}</div>

	const marketplaceByIdentity = new Map(
		marketplaceStrategies.map((item) => [marketplaceIdentity(item.slug, item.version), item]),
	)
	const summary = (item: Strategy) => latestLocalBacktest(item, runs)
	const publisherBacktest = (item: Strategy) =>
		currentMarketplaceBacktest(item, marketplaceByIdentity) ?? item.publisher_backtest
	const visible = strategies
		.filter((item) =>
			matchesStrategyQuery(assetFilter, [
				item.name,
				item.marketplace?.slug,
				item.display_name,
				...(item.assets ?? []),
				...(summary(item)?.markets?.map((market) => market.instrument_id) ?? []),
			]),
		)
		.sort((left, right) => {
			const a = resolvedMetrics(publisherBacktest(left), summary(left))
			const b = resolvedMetrics(publisherBacktest(right), summary(right))
			if (sort === "drawdown") return (a.max_drawdown_pct ?? Infinity) - (b.max_drawdown_pct ?? Infinity)
			if (sort === "sharpe") return (b.sharpe ?? -Infinity) - (a.sharpe ?? -Infinity)
			return (b.annualized_return_pct ?? -Infinity) - (a.annualized_return_pct ?? -Infinity)
		})
	const sortOptions = [
		{ value: "return" as const, label: tr("marketplace.returnSort") },
		{ value: "drawdown" as const, label: tr("marketplace.drawdownSort") },
		{ value: "sharpe" as const, label: tr("marketplace.sharpeSort") },
	]

	return (
		<section className="grid grid-cols-[minmax(0,1fr)] gap-4.5">
			<div className="flex flex-col items-start gap-4 sm:flex-row sm:items-end sm:justify-between sm:gap-5">
				<div className="min-w-0">
					<p className="eyebrow">{tr("strategies.eyebrow")}</p>
					<h2 className="m-0 text-[30px] leading-9 font-bold tracking-[-0.8px]">{tr("strategies.title")}</h2>
					<p className="mt-2 mb-0 text-sm leading-[22px] text-muted-foreground">{tr("strategies.intro")}</p>
				</div>
				<Badge variant="pill" className="shrink-0">{tr("strategies.local")}</Badge>
			</div>
			<section>
				<div className="strategies-filterbar my-2.5 flex flex-col items-stretch gap-3 lg:flex-row lg:items-end lg:justify-between">
					<div className="workspace-surface-title min-w-0">
						<h3 className="m-0 whitespace-nowrap text-base leading-6 font-semibold">{tr("strategies.installed")}</h3>
						<p className="mt-1 mb-0 text-xs leading-5 text-muted-foreground">{tr("strategies.filterHint")}</p>
					</div>
					<div className="strategies-toolbar grid grid-cols-1 items-center gap-2 sm:grid-cols-[minmax(10rem,1fr)_minmax(12rem,1fr)_auto] lg:min-w-[34rem] lg:max-w-[42rem]">
						<Input
							className="min-w-0 bg-surface-input"
							value={assetFilter}
							onChange={(event) => setAssetFilter(event.target.value)}
							placeholder={tr("strategies.filter")}
						/>
						<FilterMenu ariaLabel={tr("marketplace.sort")} value={sort} options={sortOptions} onValueChange={setSort} />
						<span className="whitespace-nowrap text-xs text-muted-foreground">
							{tr("strategies.count", { count: visible.length })}
						</span>
					</div>
				</div>
				<div className="strategies-grid strategy-card-grid">
					{visible.map((item) => {
						const run = summary(item)
						const published = publisherBacktest(item)
						const marketAssets = item.assets?.length ? item.assets : [...new Set(run?.markets?.map((market) =>
							market.instrument_id?.split(".")[0].split("-")[0].replace(/(?:USDT|USDC|USD)$/, ""),
						).filter((asset): asset is string => Boolean(asset)) ?? [])]
						const venues = [...new Set(run?.markets?.map((market) => market.instrument_id?.includes(".")
							? market.instrument_id.split(".").at(-1) : undefined)
							.filter((venue): venue is string => Boolean(venue)) ?? [])]
						const openStrategy = () => {
							behaviorTag({
								event: "strategy_viewed",
								payload: { ...strategyBehaviorPayload(item), source: "installed_strategies" },
							})
							open(item.name)
						}
						return (
							<div id={`strategy-${item.name}`} key={item.name}>
								<StrategyCard
									fixedHeight
									catalogStyle
									name={item.display_name || item.name}
									description={item.summary || item.description || tr("strategies.genericInfo")}
									assets={marketAssets.length ? "" : tr("strategies.configureMarkets")}
									marketAssets={marketAssets}
									venues={venues}
									period={backtestPeriod(run, published)}
									metrics={resolvedMetrics(published, run)}
									status="installed"
									riskProfile={item.risk_profile ?? undefined}
									capacityUsd={item.capacity_usd ?? undefined}
									showReturn
									onOpen={openStrategy}
									onCardClick={openStrategy}
									onDelete={() =>
										void remove(item.name, `${tr("common.strategy")} “${item.display_name || item.name}”`)
									}
								/>
							</div>
						)
					})}
				</div>
			</section>
		</section>
	)
}
