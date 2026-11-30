import { ChevronLeft, KeyRound, LockKeyhole, Search, Sparkles } from "lucide-react"
import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react"
import i18n from "../../i18n"
import { errorMessage, tr } from "@/api/client"
import { callOperation, newIdempotencyKey, OperationError } from "@/api/operations"
import { waitForJob } from "@/api/jobs"
import { behaviorErrorCode, behaviorTag } from "@/api/behaviorTag"
import { accessTime, isEntitlementRequired, loadStrategyAccess, type StrategyAccess } from "@/api/strategyAccess"
import { StrategyCard } from "../../components/StrategyCard"
import { Empty } from "../../components/Empty"
import { ChevronRightIcon, MonitorIcon, SettingsIcon } from "../../components/icons"
import { useLocale } from "../../i18n/LocaleProvider"
import { marketplaceMetrics } from "@/model/metrics"
import type { CatalogAccessCounts, CatalogAccessView, MarketplaceStrategy, Strategy } from "@/model/types"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { FilterMenu } from "../../components/FilterMenu"
import { Input } from "../../components/ui/input"
import { NativeSelect, NativeSelectOption } from "../../components/ui/native-select"
import { useToast } from "@/components/ui/use-toast"
import styles from "./MarketplaceOperations.module.scss"
import type { StrategyHandoffTarget } from "../../app/handoff"
import { RedeemDialog, type RedeemRequest } from "./RedeemDialog"
import { MarketVolatility } from "./MarketVolatility"
import { AnalyzePromptDialog } from "./AnalyzePromptDialog"
import { isText, oneOf, useRemembered } from "../../app/viewMemory"

class HandoffIdentityChanged extends Error {
	constructor() {
		super("Dashboard handoff strategy identity changed")
	}
}

function detailLoadError(error: unknown): string {
	const reason = error instanceof HandoffIdentityChanged ? tr("marketplace.handoffIdentityChanged")
		: error instanceof OperationError ? errorMessage(error, "") : ""
	return reason.trim() ? `${tr("marketplace.detailLoadError")} ${reason.trim()}` : tr("marketplace.detailLoadError")
}

/** The Host could not reach the Marketplace service, or the service said it is briefly unavailable. */
const catalogUnreachableCodes = new Set(["service_unavailable", "auth_service_unavailable"])
const catalogRetryDelayMs = 1000

function catalogLoadError(error: unknown): string {
	// Only a retry-safe failure is the network: the same codes also name refusals that retrying cannot fix.
	return error instanceof OperationError && error.retrySafe && catalogUnreachableCodes.has(error.code)
		? tr("marketplace.loadNetworkError") : errorMessage(error, tr("marketplace.loadError"))
}

const pause = (ms: number, signal: AbortSignal) => new Promise<void>((resolve) => {
	const timer = window.setTimeout(resolve, ms)
	signal.addEventListener("abort", () => {
		window.clearTimeout(timer)
		resolve()
	}, { once: true })
})

type CatalogPage = {
	strategies: MarketplaceStrategy[]
	total?: number
	page?: number
	page_size?: number
	/** The exchange the search words name, when the catalog cannot say which strategies run on it. */
	query_venue?: string
	/** Only from a Server that knows access views; without it the page shows no access tabs. */
	access_counts?: CatalogAccessCounts
}

const accessViews: CatalogAccessView[] = ["all", "redeem_code"]
const isCatalogAccessView = (value: unknown) => (accessViews as unknown[]).includes(value)

const marketplacePageSizes = [15, 30, 50, 100] as const
type MarketplacePageSize = (typeof marketplacePageSizes)[number]
const defaultMarketplacePageSize: MarketplacePageSize = 15
const marketplacePageSizeStorageKey = "algorover.marketplace.page-size"
const ignoreCatalogLoaded = () => undefined
const ignoreHandoffHandled = () => undefined

const isMarketplacePageSize = (value: number): value is MarketplacePageSize =>
	marketplacePageSizes.includes(value as MarketplacePageSize)

const readMarketplacePageSize = (): MarketplacePageSize => {
	try {
		const value = Number(window.localStorage.getItem(marketplacePageSizeStorageKey))
		return isMarketplacePageSize(value) ? value : defaultMarketplacePageSize
	} catch {
		return defaultMarketplacePageSize
	}
}

const writeMarketplacePageSize = (value: MarketplacePageSize) => {
	try {
		window.localStorage.setItem(marketplacePageSizeStorageKey, String(value))
	} catch {
		// The selection still works for this render when browser storage is unavailable.
	}
}

const categoryLabel = (value?: string) => {
	if (!value) return "—"
	const key = `enums.category.${value}`
	return i18n.exists(key) ? tr(key) : value
}

const stringList = (value?: string) => {
	try {
		return JSON.parse(value || "[]") as string[]
	} catch {
		return []
	}
}

export type MarketplaceInstallIntent = Pick<MarketplaceStrategy, "slug" | "version" | "name">
export type MarketplaceLoginRequest = {
	title: string
	description: string
	pendingInstall?: MarketplaceInstallIntent
	/** Reopen the redeem dialog with the typed code after sign-in. */
	pendingRedeem?: RedeemRequest
	afterLoginRoute?: "marketplace" | "strategies" | "custom" | "live" | "credentials" | "account"
}

const needsRedeemCode = (access?: StrategyAccess) => access?.mode === "redeem_code" && access.entitled !== true

const accessLapsed = (access?: StrategyAccess) =>
	access?.mode === "redeem_code" && access.entitled === false && Boolean(access.expires_at)

const redeemCodeBadge = (item: MarketplaceStrategy, access?: StrategyAccess) =>
	(item.access_mode ?? access?.mode) === "redeem_code"
		? { unlocked: access?.entitled === true, expiresAt: access?.expires_at ?? null } : undefined

function MarketplacePackageCard({
	item,
	installed,
	access,
	assets,
	period,
	installing,
	onInstall,
	onRedeem,
	onOpen,
	onDetails,
	onAnalyze,
}: {
	item: MarketplaceStrategy
	installed: Strategy[]
	access?: StrategyAccess
	assets: (item: MarketplaceStrategy) => string
	period: (item: MarketplaceStrategy) => string
	installing: boolean
	onInstall: (item: MarketplaceStrategy) => void
	onRedeem: (item: MarketplaceStrategy) => void
	onOpen: (name: string) => void
	onDetails: (item: MarketplaceStrategy) => void
	onAnalyze: (item: MarketplaceStrategy) => void
}) {
	const local = installed.find((strategy) => strategy.marketplace?.slug === item.slug)
	const installedVersion = local?.marketplace?.version
	const isCurrent =
		installedVersion === item.version &&
		(!item.content_sha256 || local?.marketplace?.content_sha256 === item.content_sha256)
	const redeemFirst = needsRedeemCode(access)
	// The installed version is current but its access lapsed: the card offers the renewal instead of nothing.
	const renewFirst = isCurrent && accessLapsed(access)
	const marketAssets = item.assets?.length ? item.assets : stringList(item.assets_json)
	const venues = item.venues?.length ? item.venues : stringList(item.venues_json)
	const visibleVenues = item.deployable_venues?.length ? item.deployable_venues : venues
	return (
		<div>
			<StrategyCard
				equalHeight
				catalogStyle
				name={item.name}
				description={item.summary || item.description || tr("marketplace.package")}
				assets={item.category ? categoryLabel(item.category) : assets(item)}
				period={period(item)}
				metrics={marketplaceMetrics(item)}
				riskProfile={item.risk_profile}
				capacityUsd={item.capacity_usd}
				marketAssets={marketAssets}
				venues={visibleVenues}
				venuesHint={visibleVenues.length ? tr("marketplace.presetVenues", { venues: visibleVenues.join(" · ") }) : undefined}
				timeframe={(item.timeframes?.length ? item.timeframes : stringList(item.timeframes_json)).join(" · ")}
				evidence={{ closedPositions: item.recommendation_evidence?.closed_positions, tradesPer30d: item.recommendation_evidence?.trades_per_30d }}
				status={local ? "installed" : "available"}
				redeemCode={redeemCodeBadge(item, access)}
				installing={installing}
				actionLabel={renewFirst ? tr("marketplace.access.renewAction") : isCurrent ? tr("common.installed")
					: redeemFirst ? tr(local ? "marketplace.redeem.updateAction" : "marketplace.redeem.installAction")
						: local ? tr("marketplace.update") : tr("marketplace.install")}
				detailLabel={tr("marketplace.analyzeWithAI")}
				onDetails={() => onDetails(item)}
				onCardClick={() => onDetails(item)}
				onAnalyze={() => onAnalyze(item)}
				onOpen={() => local && onOpen(local.name)}
				onInstall={renewFirst ? () => onRedeem(item)
					: isCurrent ? undefined : redeemFirst ? () => onRedeem(item) : () => onInstall(item)}
				versionControl={<span className={styles.version}>v{item.version}</span>}
			/>
		</div>
	)
}

export function MarketplaceOperations({
	authenticated = true,
	installed,
	pendingInstall = null,
	onInstalled,
	onLoginRequired = () => undefined,
	onPendingInstallSettled = () => undefined,
	onOpenStrategies,
	onOpenRecommendations,
	onCatalogLoaded = ignoreCatalogLoaded,
	handoffTarget = null,
	onHandoffHandled = ignoreHandoffHandled,
	redeemRequest = null,
	onRedeemRequestHandled = ignoreHandoffHandled,
}: {
	authenticated?: boolean
	installed: Strategy[]
	pendingInstall?: MarketplaceInstallIntent | null
	onInstalled: () => void
	onLoginRequired?: (request: MarketplaceLoginRequest) => void
	onPendingInstallSettled?: () => void
	onOpenStrategies: (name: string) => void
	onOpenRecommendations: () => void
	onCatalogLoaded?: (items: MarketplaceStrategy[]) => void
	handoffTarget?: StrategyHandoffTarget | null
	onHandoffHandled?: () => void
	/** A redeem dialog to open: a code from a conversation, a refused install, or one resumed after sign-in. */
	redeemRequest?: RedeemRequest | null
	onRedeemRequestHandled?: () => void
}) {
	const { resolvedLocale } = useLocale()
	const { toast } = useToast()
	const [items, setItems] = useState<MarketplaceStrategy[]>([])
	const [status, setStatus] = useState(tr("marketplace.loading"))
	/** The last catalog request failed: what to say, and the page to request again. */
	const [loadFailure, setLoadFailure] = useState<{ message: string; page: number } | null>(null)
	// Remembered across sections and reloads: the search, the sort order, the access view and the page.
	const [appliedQuery, setAppliedQuery] = useRemembered("marketplace.list.query", "", isText)
	const [query, setQuery] = useState(appliedQuery)
	const [sort, setSort] = useRemembered<"published" | "return" | "drawdown" | "sharpe">("marketplace.list.sort", "return",
		oneOf("published", "return", "drawdown", "sharpe"))
	const [accessView, setAccessView] = useRemembered<CatalogAccessView>("marketplace.list.access", "all", isCatalogAccessView)
	/** Per-mode totals of the last page; null while the Server does not support access views. */
	const [accessCounts, setAccessCounts] = useState<CatalogAccessCounts | null>(null)
	const [catalogPage, setCatalogPage] = useRemembered("marketplace.list.page", 1,
		(value) => Number.isSafeInteger(value) && (value as number) >= 1)
	const [jumpPage, setJumpPage] = useState(String(catalogPage))
	const [pageSize, setPageSize] = useState(readMarketplacePageSize)
	const [total, setTotal] = useState(0)
	/** The last search was an exchange name: the page says what such a search can and cannot find. */
	const [queryVenue, setQueryVenue] = useState("")
	const [installingKey, setInstallingKey] = useState("")
	const [installStatus, setInstallStatus] = useState("")
	const [detail, setDetail] = useState<MarketplaceStrategy | null>(null)
	const [analyzeTarget, setAnalyzeTarget] = useState<MarketplaceStrategy | null>(null)
	const [detailStatus, setDetailStatus] = useState("")
	const [handoffStatus, setHandoffStatus] = useState<"idle" | "loading" | "error">("idle")
	const [handoffItem, setHandoffItem] = useState<MarketplaceStrategy | null>(null)
	const [handoffRetry, setHandoffRetry] = useState(0)
	const [access, setAccess] = useState<Record<string, StrategyAccess>>({})
	const [accessRevision, setAccessRevision] = useState(0)
	const [redeem, setRedeem] = useState<RedeemRequest | null>(null)
	const listRequest = useRef<AbortController | null>(null)
	const listRequestKey = useRef("")
	const detailRequest = useRef<AbortController | null>(null)
	const load = useCallback(
		async (requestedPage = 1, searchQuery = appliedQuery) => {
			const args = {
				query: searchQuery,
				locale: resolvedLocale,
				page: requestedPage,
				page_size: pageSize,
				access: accessView,
				// Highest annualized return first by default; redeem-code strategies are not pinned.
				sort,
			}
			const key = JSON.stringify(args)
			// The same page is already on its way: sending it again would only cancel and repeat it.
			if (listRequest.current && !listRequest.current.signal.aborted && listRequestKey.current === key) return
			setStatus(tr("marketplace.loading"))
			listRequest.current?.abort()
			const controller = new AbortController()
			listRequest.current = controller
			listRequestKey.current = key
			const queryText = searchQuery.trim()
			const startedAt = performance.now()
			const browse = () => callOperation<CatalogPage>("catalog.strategy.browse", args, { signal: controller.signal })
			try {
				let result: CatalogPage
				try {
					result = await browse()
				} catch (error) {
					// The Host says nothing happened and a retry is safe (the network or the service blipped): retry once.
					// A rate limit is not a blip: asking again within the wait it names would only be refused again.
					if (controller.signal.aborted || !(error instanceof OperationError && error.retrySafe)
						|| error.code === "rate_limited") throw error
					setStatus(tr("marketplace.retrying"))
					await pause(catalogRetryDelayMs, controller.signal)
					if (controller.signal.aborted) return
					result = await browse()
				}
				if (!controller.signal.aborted) {
					const strategies = Array.isArray(result.strategies) ? result.strategies : []
					onCatalogLoaded(strategies)
					setItems(strategies)
					setAccessCounts(result.access_counts ?? null)
					setTotal(result.total ?? strategies.length)
					setQueryVenue(typeof result.query_venue === "string" ? result.query_venue : "")
					setCatalogPage(result.page ?? requestedPage)
					setLoadFailure(null)
					setStatus("")
					if (queryText) {
						behaviorTag({
							event: "strategy_search",
							payload: {
								query: queryText,
								sort,
								page: requestedPage,
								result_count: result.total ?? strategies.length,
								success: true,
								duration_ms: Math.round(performance.now() - startedAt),
							},
						})
					}
				}
			} catch (error) {
				if (!controller.signal.aborted && !(error instanceof DOMException && error.name === "AbortError")) {
					// Keep the last page that loaded: a failed request says nothing about what the catalog holds.
					setLoadFailure({ message: catalogLoadError(error), page: requestedPage })
					setStatus("")
					if (queryText) {
						behaviorTag({
							event: "strategy_search",
							payload: {
								query: queryText,
								sort,
								page: requestedPage,
								success: false,
								duration_ms: Math.round(performance.now() - startedAt),
								error_code: behaviorErrorCode(error),
							},
						})
					}
				}
			} finally {
				if (listRequest.current === controller) listRequest.current = null
			}
		},
		[accessView, appliedQuery, onCatalogLoaded, pageSize, resolvedLocale, setCatalogPage, sort],
	)
	useEffect(() => {
		const timer = window.setTimeout(() => setAppliedQuery(query), 300)
		return () => window.clearTimeout(timer)
	}, [query, setAppliedQuery])
	// The first request reopens the remembered page; a changed search, sort or view starts at page 1 again.
	const firstLoad = useRef({ load, page: catalogPage })
	useEffect(() => {
		void load(load === firstLoad.current.load ? firstLoad.current.page : 1)
		return () => listRequest.current?.abort()
	}, [load])
	const submit = (event: FormEvent) => {
		event.preventDefault()
		if (query !== appliedQuery) setAppliedQuery(query)
		else void load(1, query)
	}
	const install = useCallback(
		async (item: Pick<MarketplaceStrategy, "slug" | "version" | "name">): Promise<boolean> => {
			if (!authenticated) {
				onLoginRequired({
					title: tr("auth.gateInstallTitle", { name: item.name }),
					description: tr("auth.gateInstallDescription"),
					pendingInstall: item,
				})
				return false
			}
			const key = `${item.slug}@${item.version}`
			if (installingKey) return false
			setInstallingKey(key)
			setInstallStatus("")
			const startedAt = performance.now()
			try {
				const started = await callOperation<{ job_ref: string }>("strategy.install", {
					strategy_slug: item.slug, strategy_version: item.version, idempotency_key: newIdempotencyKey("install"),
				})
				await waitForJob(started.job_ref)
				behaviorTag({
					event: "strategy_install_success",
					payload: {
						strategy_id: item.slug,
						strategy_version: item.version,
						strategy_name: item.name,
						source: "marketplace",
						success: true,
						duration_ms: Math.round(performance.now() - startedAt),
					},
				})
				setInstallStatus(tr("marketplace.installedMessage", { name: item.name }))
				onInstalled()
				return true
			} catch (error) {
				behaviorTag({
					event: "strategy_install_failure",
					payload: {
						strategy_id: item.slug,
						strategy_version: item.version,
						strategy_name: item.name,
						source: "marketplace",
						success: false,
						duration_ms: Math.round(performance.now() - startedAt),
						error_code: behaviorErrorCode(error),
					},
				})
				if (isEntitlementRequired(error)) {
					// The account lost or never had this strategy's entitlement: ask for a code, not a retry.
					setInstallStatus("")
					setAccessRevision((value) => value + 1)
					setRedeem({ slug: item.slug, name: item.name, version: item.version })
					return false
				}
				const message = error instanceof OperationError || !(error instanceof Error)
					? errorMessage(error, tr("marketplace.installError")) : error.message
				setInstallStatus(message)
				toast({ description: message, variant: "destructive" })
				return false
			} finally {
				setInstallingKey("")
			}
		},
		[authenticated, installingKey, onInstalled, onLoginRequired, toast],
	)
	useEffect(() => {
		if (!authenticated || !pendingInstall) return
		void install(pendingInstall).finally(onPendingInstallSettled)
	}, [authenticated, install, onPendingInstallSettled, pendingInstall])
	useEffect(() => {
		// Labels only: a failed lookup shows the catalog as before and the download gate still decides.
		const controller = new AbortController()
		const slugs = [...items.map((item) => item.slug), ...(handoffItem ? [handoffItem.slug] : [])]
		void loadStrategyAccess(slugs, controller.signal).then((loaded) => {
			if (!controller.signal.aborted) setAccess(loaded)
		})
		return () => controller.abort()
	}, [accessRevision, authenticated, handoffItem, items])
	useEffect(() => {
		if (!redeemRequest) return
		setRedeem(redeemRequest)
		onRedeemRequestHandled()
	}, [onRedeemRequestHandled, redeemRequest])
	const openRedeem = (item: Pick<MarketplaceStrategy, "slug" | "name" | "version">) =>
		setRedeem({ slug: item.slug, name: item.name, version: item.version })
	const assets = (item: MarketplaceStrategy) =>
		(item.assets?.length ? item.assets : stringList(item.assets_json)).join(" · ") ||
		(item.category ? categoryLabel(item.category) : tr("marketplace.package"))
	const period = (item: MarketplaceStrategy) =>
		item.backtest_start && item.backtest_end
			? `${new Date(item.backtest_start).toLocaleDateString(resolvedLocale)} – ${new Date(item.backtest_end).toLocaleDateString(resolvedLocale)}`
			: ""
	const totalPages = Math.max(1, Math.ceil(total / pageSize))
	const pageNumbers = useMemo(() => {
		const start = Math.max(1, Math.min(catalogPage - 2, totalPages - 4))
		return Array.from({ length: Math.min(5, totalPages) }, (_item, index) => start + index)
	}, [catalogPage, totalPages])
	useEffect(() => setJumpPage(String(catalogPage)), [catalogPage])
	const navigateToPage = (requestedPage: number) => void load(Math.max(1, Math.min(totalPages, requestedPage)))
	const submitJump = (event: FormEvent<HTMLFormElement>) => {
		event.preventDefault()
		const requestedPage = Number((event.currentTarget.elements.namedItem("page") as HTMLInputElement).value)
		if (!Number.isSafeInteger(requestedPage)) {
			setJumpPage(String(catalogPage))
			return
		}
		navigateToPage(requestedPage)
	}
	const clearSearch = () => {
		setQuery("")
		setAppliedQuery("")
		setSort("return")
		setAccessView("all")
		setCatalogPage(1)
		setJumpPage("1")
	}
	const fetchDetail = useCallback(
		async (item: Pick<MarketplaceStrategy, "slug" | "version">, expectedContentSha256?: string, signal?: AbortSignal) => {
			const result = await callOperation<{ strategy?: MarketplaceStrategy }>("catalog.strategy.detail",
				{ slug: item.slug, version: item.version, locale: resolvedLocale }, { signal })
			const selected = result.strategy
			if (!selected) throw new Error("Marketplace strategy detail is missing")
			if (expectedContentSha256 && selected.content_sha256 !== expectedContentSha256)
				throw new HandoffIdentityChanged()
			return selected
		},
		[resolvedLocale],
	)
	const openDetail = useCallback(
		async (item: MarketplaceStrategy) => {
			detailRequest.current?.abort()
			const controller = new AbortController()
			detailRequest.current = controller
			setDetail(item)
			setDetailStatus(tr("marketplace.detailLoading"))
			const startedAt = performance.now()
			try {
				const selected = await fetchDetail(item, undefined, controller.signal)
				if (controller.signal.aborted) return
				setDetail(selected)
				setDetailStatus("")
				behaviorTag({
					event: "strategy_viewed",
					payload: {
						strategy_id: item.slug,
						strategy_version: item.version,
						strategy_name: item.name,
						source: "marketplace",
						success: true,
						duration_ms: Math.round(performance.now() - startedAt),
					},
				})
			} catch (error) {
				if (controller.signal.aborted) return
				setDetail(item)
				setDetailStatus(detailLoadError(error))
				behaviorTag({
					event: "strategy_viewed",
					payload: {
						strategy_id: item.slug,
						strategy_version: item.version,
						strategy_name: item.name,
						source: "marketplace",
						success: false,
						duration_ms: Math.round(performance.now() - startedAt),
						error_code: behaviorErrorCode(error),
					},
				})
			}
		},
		[fetchDetail],
	)
	useEffect(() => {
		if (!handoffTarget) return
		let active = true
		const seed: MarketplaceStrategy = {
			slug: handoffTarget.slug,
			version: handoffTarget.version,
			content_sha256: handoffTarget.content_sha256,
			name: handoffTarget.slug,
			summary: "",
		}
		detailRequest.current?.abort()
		const controller = new AbortController()
		detailRequest.current = controller
		setDetail(seed)
		setDetailStatus(tr("marketplace.detailLoading"))
		setHandoffStatus("loading")
		void fetchDetail(seed, handoffTarget.content_sha256, controller.signal)
			.then((selected) => {
				if (!active || controller.signal.aborted) return
				setDetail(selected)
				setHandoffItem(selected)
				setDetailStatus("")
				setHandoffStatus("idle")
				onHandoffHandled()
			})
			.catch((error: unknown) => {
				if (active && !controller.signal.aborted) {
					setDetailStatus(detailLoadError(error))
					setHandoffStatus("error")
				}
			})
		return () => {
			active = false
			controller.abort()
		}
	}, [fetchDetail, handoffRetry, handoffTarget, onHandoffHandled])
	const sortOptions = [
		{ value: "return" as const, label: tr("marketplace.returnSort") },
		{ value: "published" as const, label: tr("marketplace.newest") },
		{ value: "drawdown" as const, label: tr("marketplace.drawdownSort") },
		{ value: "sharpe" as const, label: tr("marketplace.sharpeSort") },
	]
	return (
		<section className={styles.root}>
			<div className={styles.hero}>
				<div>
					<p className={styles.eyebrow}>{tr("marketplace.eyebrow")}</p>
					<h2 className={styles.title}>{tr("marketplace.title")}</h2>
					<p className={styles.intro}>{authenticated ? tr("marketplace.intro") : tr("marketplace.guestIntro")}</p>
				</div>
				<div className={styles.heroActions}>
					<Button onClick={onOpenRecommendations}>
						<Sparkles size={14} />
						{tr("marketplace.find")}
					</Button>
					<Button className={styles.redeemEntry} variant="outline" onClick={() => setRedeem({})}>
						<KeyRound size={14} />
						{tr("marketplace.redeem.entry")}
					</Button>
				</div>
			</div>
			{!authenticated && (
				<div className={styles.guestGuide}>
					<div className={styles.guideCard}>
						<div className={`${styles.guideIcon} ${styles.installIcon}`}>
							<LockKeyhole size={16} />
						</div>
						<h3>{tr("marketplace.guestInstallTitle")}</h3>
						<p>{tr("marketplace.guestInstallHint")}</p>
					</div>
					<div className={styles.guideCard}>
						<div className={`${styles.guideIcon} ${styles.configIcon}`}>
							<SettingsIcon size={16} />
						</div>
						<h3>{tr("marketplace.guestConfigTitle")}</h3>
						<p>{tr("marketplace.guestConfigHint")}</p>
					</div>
					<div className={styles.guideCard}>
						<div className={`${styles.guideIcon} ${styles.liveIcon}`}>
							<MonitorIcon size={16} />
						</div>
						<h3>{tr("marketplace.guestLiveTitle")}</h3>
						<p>{tr("marketplace.guestLiveHint")}</p>
					</div>
				</div>
			)}
			<MarketVolatility />
			<section className={styles.catalogSection}>
				<div className={styles.sectionHeading}>
					<div>
						<h3>{tr("marketplace.heading")}</h3>
						<p>{tr("marketplace.hint")}</p>
					</div>
				</div>
				<div className={styles.filterPanel}>
					<form className={styles.searchForm} onSubmit={submit}>
						<div className={styles.searchField}>
							<Search className={styles.searchIcon} size={16} aria-hidden="true" />
							<Input
								className={styles.searchInput}
								type="search"
								aria-label={tr("marketplace.placeholder")}
								value={query}
								onChange={(event) => setQuery(event.target.value)}
								placeholder={tr("marketplace.placeholder")}
							/>
						</div>
						<div className={styles.sortField}>
							<span aria-hidden="true">{tr("marketplace.sort")}</span>
							<FilterMenu
								className={styles.filterSelect}
								ariaLabel={tr("marketplace.sort")}
								value={sort}
								options={sortOptions}
								onValueChange={setSort}
							/>
						</div>
						<Button className={styles.searchButton} type="submit">
							{tr("common.search")}
						</Button>
					</form>
					{accessCounts && (
						<div className={styles.accessTabs} role="group" aria-label={tr("marketplace.access.tabs")}>
							{accessViews.map((view) => (
								<button
									type="button"
									key={view}
									className={`${styles.accessTab} ${view === "redeem_code" ? styles.redeemTab : ""}`}
									aria-pressed={accessView === view}
									onClick={() => setAccessView(view)}
								>
									{view === "redeem_code" && <KeyRound size={13} aria-hidden="true" />}
									{tr(`marketplace.access.${view}`)}
									<span className={styles.accessCount}>{accessCounts[view].toLocaleString(resolvedLocale)}</span>
								</button>
							))}
						</div>
					)}
				</div>
					<div className={styles.resultContext}>
					{handoffStatus !== "idle" && (
						<div className={styles.handoffStatus} role={handoffStatus === "error" ? "alert" : "status"}>
							<p>
								{tr(handoffStatus === "loading" ? "marketplace.handoffLoading" : "marketplace.handoffUnavailable")}
							</p>
							{handoffStatus === "error" && (
								<Button variant="outline" onClick={() => setHandoffRetry((value) => value + 1)}>
									{tr("marketplace.handoffRetry")}
								</Button>
							)}
						</div>
					)}
					{(installStatus || status) && <p className={styles.status}>{installStatus || status}</p>}
					{queryVenue && !status && (
						<p className={styles.venueNotice} role="note">{tr("marketplace.venueQueryNotice", { venue: queryVenue })}</p>
					)}
					{loadFailure && !status && (
						<div className={styles.loadFailure} role="alert">
							<p>
								{loadFailure.message}
								{items.length ? ` ${tr("marketplace.staleResults")}` : ""}
							</p>
							<Button variant="outline" onClick={() => void load(loadFailure.page)}>
								{tr("marketplace.retryLoad")}
							</Button>
						</div>
					)}
				</div>
				{handoffItem && (
					<section className={styles.handoffResult} aria-label={tr("marketplace.handoffOpened")}>
						<p>{tr("marketplace.handoffOpened")}</p>
						<MarketplacePackageCard
							item={handoffItem}
							installed={authenticated ? installed : []}
							assets={assets}
							period={period}
							access={access[handoffItem.slug]}
							installing={installingKey === `${handoffItem.slug}@${handoffItem.version}`}
							onInstall={(selected) => void install(selected)}
							onRedeem={openRedeem}
							onOpen={onOpenStrategies}
							onDetails={(selected) => void openDetail(selected)}
							onAnalyze={setAnalyzeTarget}
						/>
					</section>
				)}
				{items.length ? (
					<div className={styles.cardGrid}>
						{items.map((item) => (
							<MarketplacePackageCard
								key={item.slug}
								item={item}
								installed={authenticated ? installed : []}
								assets={assets}
								period={period}
								access={access[item.slug]}
								installing={installingKey === `${item.slug}@${item.version}`}
								onInstall={(selected) => void install(selected)}
								onRedeem={openRedeem}
								onOpen={onOpenStrategies}
								onDetails={(selected) => void openDetail(selected)}
								onAnalyze={setAnalyzeTarget}
							/>
						))}
					</div>
				) : (
					!handoffItem && !status && !loadFailure && (
						<Empty
							className={styles.emptyState}
							art="search"
							label={tr("marketplace.noResults", { query: query.trim() || tr("marketplace.placeholder") })}
						>
							<Button variant="outline" onClick={clearSearch}>
								{tr("marketplace.clearSearch")}
							</Button>
						</Empty>
					)
				)}
				{/* A failed first load knows no total: "0 strategies" would claim the catalog is empty. */}
				{(items.length > 0 || !loadFailure) && <nav className={styles.pagination} aria-label={tr("marketplace.pagination")}>
					<span className={styles.paginationSummary}>
						{tr("marketplace.paginationSummary", {
							total: total.toLocaleString(resolvedLocale),
							page: catalogPage,
							pages: totalPages,
						})}
					</span>
					<div className={styles.paginationControls}>
						<label className={styles.pageSize}>
							<span>{tr("marketplace.itemsPerPage")}</span>
							<NativeSelect
								className={styles.compactControl}
								aria-label={tr("marketplace.itemsPerPage")}
								value={pageSize}
								onChange={(event) => {
									const value = Number(event.target.value)
									if (!isMarketplacePageSize(value)) return
									setPageSize(value)
									writeMarketplacePageSize(value)
									setCatalogPage(1)
									setJumpPage("1")
								}}
							>
								{marketplacePageSizes.map((size) => (
									<NativeSelectOption key={size} value={size}>
										{size}
									</NativeSelectOption>
								))}
							</NativeSelect>
						</label>
						<Button variant="outline" disabled={catalogPage <= 1} onClick={() => navigateToPage(1)}>
							{tr("marketplace.first")}
						</Button>
						<Button
							variant="outline"
							aria-label={tr("marketplace.previous")}
							disabled={catalogPage <= 1}
							onClick={() => navigateToPage(catalogPage - 1)}
						>
							<ChevronLeft size={14} />
						</Button>
						<div className={styles.pageNumbers}>
							{pageNumbers.map((page) => (
								<Button
									className={styles.pageNumber}
									variant={page === catalogPage ? "default" : "outline"}
									aria-current={page === catalogPage ? "page" : undefined}
									aria-label={tr("marketplace.pageNumber", { page })}
									key={page}
									onClick={() => navigateToPage(page)}
								>
									{page}
								</Button>
							))}
						</div>
						<Button
							variant="outline"
							aria-label={tr("marketplace.next")}
							disabled={catalogPage >= totalPages}
							onClick={() => navigateToPage(catalogPage + 1)}
						>
							<ChevronRightIcon size={14} />
						</Button>
						<Button variant="outline" disabled={catalogPage >= totalPages} onClick={() => navigateToPage(totalPages)}>
							{tr("marketplace.last")}
						</Button>
						<form className={styles.pageJump} onSubmit={submitJump}>
							<Input
								className={styles.compactControl}
								aria-label={tr("marketplace.jumpToPage")}
								name="page"
								type="number"
								min={1}
								max={totalPages}
								step={1}
								value={jumpPage}
								onChange={(event) => setJumpPage(event.target.value)}
							/>
							<Button variant="outline" type="submit">
								{tr("marketplace.go")}
							</Button>
						</form>
					</div>
				</nav>}
			</section>
			{analyzeTarget && <AnalyzePromptDialog key={analyzeTarget.slug} strategy={analyzeTarget} onClose={() => setAnalyzeTarget(null)} />}
			<Dialog
				open={Boolean(detail)}
				onOpenChange={(open) => {
					if (!open) {
						detailRequest.current?.abort()
						setDetail(null)
					}
				}}
			>
				<DialogContent className={styles.detailDialog}>
					<DialogHeader>
						<DialogTitle>{detail?.name ?? tr("marketplace.detailTitle")}</DialogTitle>
						<DialogDescription>
							{detail ? `v${detail.version} · ${assets(detail)}` : tr("marketplace.detailLoading")}
						</DialogDescription>
					</DialogHeader>
					{detailStatus && <p className={styles.detailStatus}>{detailStatus}</p>}
					{detail && (
						<div className={styles.detailContent}>
							<p className={styles.detailDescription}>
								{detail.description || detail.summary || tr("marketplace.package")}
							</p>
							{(() => {
								// The detail response carries no access mode; the catalog page and the access lookup do.
								const redeemCode = redeemCodeBadge(items.find((item) => item.slug === detail.slug) ?? detail,
									access[detail.slug])
								const date = redeemCode?.expiresAt ? accessTime(redeemCode.expiresAt) : ""
								return redeemCode && (
									<p className={styles.detailRedeem}>
										<KeyRound size={14} aria-hidden="true" />
										{date ? tr(redeemCode.unlocked ? "marketplace.access.detailValidUntil" : "marketplace.access.detailExpired", { date })
											: tr(redeemCode.unlocked ? "marketplace.access.detailUnlocked" : "marketplace.access.detailLocked")}
									</p>
								)
							})()}
							<dl className={styles.detailMetrics}>
								<div>
									<dt>{tr("marketplace.return")}</dt>
									<dd
										className={
											detail.annualized_return_pct != null && detail.annualized_return_pct < 0
												? styles.negativeMetric
												: styles.positiveMetric
										}
									>
										{detail.annualized_return_pct == null ? "—" : `${detail.annualized_return_pct.toFixed(2)}%`}
									</dd>
								</div>
								<div>
									<dt>{tr("marketplace.drawdown")}</dt>
									<dd>{detail.max_drawdown_pct == null ? "—" : `${detail.max_drawdown_pct.toFixed(2)}%`}</dd>
								</div>
								<div>
									<dt>{tr("marketplace.sharpe")}</dt>
									<dd className={detail.sharpe != null && detail.sharpe < 0 ? styles.negativeMetric : undefined}>
										{detail.sharpe == null ? "—" : detail.sharpe.toFixed(2)}
									</dd>
								</div>
							</dl>
							<p className={styles.detailNote}>{period(detail)}</p>
							{detail.deployable_venues?.length ? (
								<p className={styles.detailNote}>{tr("marketplace.presetVenues", { venues: detail.deployable_venues.join(" · ") })}</p>
							) : null}
							<p className={styles.detailNote}>{tr("marketplace.historicalDisclaimer")}</p>
							<div className={styles.detailActions}>
								{handoffStatus === "error" && (
									<Button variant="outline" onClick={() => setHandoffRetry((value) => value + 1)}>
										{tr("marketplace.handoffRetry")}
									</Button>
								)}
								{(() => {
									const local = installed.find((strategy) => strategy.marketplace?.slug === detail.slug)
									const current = local?.marketplace?.version === detail.version
										&& (!detail.content_sha256 || local.marketplace?.content_sha256 === detail.content_sha256)
									return current ? (
										<>
											{accessLapsed(access[detail.slug]) && (
												<Button onClick={() => {
													detailRequest.current?.abort()
													setDetail(null)
													openRedeem(detail)
												}}>
													{tr("marketplace.access.renewAction")}
												</Button>
											)}
											<Button variant={accessLapsed(access[detail.slug]) ? "outline" : "default"} onClick={() => {
												detailRequest.current?.abort()
												setDetail(null)
												onOpenStrategies(local.name)
											}}>
												{tr("marketplace.open")}
											</Button>
										</>
									) : needsRedeemCode(access[detail.slug]) ? (
										<Button
											disabled={Boolean(installingKey)}
											onClick={() => {
												detailRequest.current?.abort()
												setDetail(null)
												openRedeem(detail)
											}}
										>
											{tr(local ? "marketplace.redeem.updateAction" : "marketplace.redeem.installAction")}
										</Button>
									) : (
										<Button
											disabled={Boolean(installingKey)}
											onClick={() => void install(detail)}
										>
											{local ? tr("marketplace.update") : tr("marketplace.install")}
										</Button>
									)
								})()}
								<Button variant="outline" onClick={() => {
									detailRequest.current?.abort()
									setDetail(null)
								}}>
									{tr("common.dismiss")}
								</Button>
							</div>
						</div>
					)}
				</DialogContent>
			</Dialog>
			<RedeemDialog
				request={redeem}
				authenticated={authenticated}
				onClose={() => setRedeem(null)}
				onLoginRequired={(pending) => {
					setRedeem(null)
					onLoginRequired({
						title: tr("marketplace.redeem.loginTitle"),
						description: tr("marketplace.redeem.loginDescription"),
						pendingRedeem: pending,
					})
				}}
				onInstall={async (item) => {
					const installed = await install(item)
					setAccessRevision((value) => value + 1)
					return installed
				}}
			/>
		</section>
	)
}
