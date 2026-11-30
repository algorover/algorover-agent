import { lazy, Suspense, useCallback, useEffect, useState } from "react"
import {
	AccountLinkIcon,
	EditIcon,
	MarketplaceIcon,
	MenuIcon,
	MonitorIcon,
	StrategiesIcon,
} from "./components/icons"
import { useLocale } from "./i18n/LocaleProvider"
import { tr } from "./api/client"
import { setConfirmationHandler } from "./api/operations"
import { type DashboardRoute, type LiveTarget, requestLeave, useDashboardRoute } from "./app/routes"
import { forgetViews, recallView, rememberView } from "./app/viewMemory"
import {
	customStrategyTargetFromHash,
	type CustomStrategyTarget,
	liveTargetFromHash,
	redeemCodeFromHash,
	strategyTargetFromHash,
	type StrategyHandoffTarget,
} from "./app/handoff"
import { isEntitlementRequired } from "./api/strategyAccess"
import { confirmationDialog } from "./app/confirmationText"
import type { DashboardIdentity, Deploy, MarketplaceStrategy } from "./model/types"
import { AccountMenu } from "./components/AccountMenu"
import { ActivityCard } from "./features/activities/ActivityCard"
import { useActivities } from "./features/activities/useActivities"
import { RailTip } from "./components/RailTip"
import { DashboardErrorBoundary } from "./components/DashboardErrorBoundary"
import { ConfirmProvider } from "./components/confirm/ConfirmProvider"
import { useConfirm } from "./components/confirm/useConfirm"
import { ToastProvider } from "./components/ui/toast"
import { useToast } from "./components/ui/use-toast"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "./components/ui/tooltip"
import { AuthScreen } from "./features/auth/AuthScreen"
import { LoginGateDialog } from "./features/auth/LoginGateDialog"
import { useDashboardAuth } from "./features/auth/useDashboardAuth"
import { useDashboardData } from "./features/dashboard/useDashboardData"
import { JobBanner } from "./features/dashboard/JobBanner"
import { ErrorNotice } from "./features/dashboard/ErrorNotice"
import { AuthServiceNotice } from "./features/auth/AuthServiceNotice"
import { AutostartNotice } from "./features/dashboard/AutostartNotice"
import type { MarketplaceInstallIntent, MarketplaceLoginRequest } from "./features/marketplace/MarketplaceOperations"
import type { RedeemRequest } from "./features/marketplace/RedeemDialog"
import type { RecommendationCard as MatcherCard } from "./features/recommendations/StrategyRecommendationPage"
import "./app/shell.scss"

const AccountHistory = lazy(() =>
	import("./features/account/AccountHistory").then((module) => ({
		default: module.AccountHistory,
	})),
)
const Credentials = lazy(() =>
	import("./features/credentials/Credentials").then((module) => ({
		default: module.Credentials,
	})),
)
const TradingPage = lazy(() =>
	import("./features/trading/TradingPage").then((module) => ({
		default: module.TradingPage,
	})),
)
const MarketplaceOperations = lazy(() =>
	import("./features/marketplace/MarketplaceOperations").then((module) => ({
		default: module.MarketplaceOperations,
	})),
)
const StrategyOperations = lazy(() =>
	import("./features/strategies/StrategyOperations").then((module) => ({
		default: module.StrategyOperations,
	})),
)
const CustomStrategiesPage = lazy(() =>
	import("./features/custom/CustomStrategiesPage").then((module) => ({
		default: module.CustomStrategiesPage,
	})),
)
const StrategyWorkspaceV1 = lazy(() =>
	import("./features/strategies/workspace/StrategyWorkspaceV1").then((module) => ({
		default: module.StrategyWorkspaceV1,
	})),
)
const StrategyRecommendationPage = lazy(() =>
	import("./features/recommendations/StrategyRecommendationPage").then((module) => ({
		default: module.StrategyRecommendationPage,
	})),
)

// The sidebar starts collapsed; an expanded choice is kept across pages and reloads.
const SIDEBAR_KEY = "algorover.sidebar"
const SIDEBAR_COMPACT_QUERY = "(max-width: 720px)"
const readSidebarCollapsed = () => {
	try {
		return window.localStorage.getItem(SIDEBAR_KEY) !== "expanded"
	} catch {
		return true
	}
}
const writeSidebarCollapsed = (collapsed: boolean) => {
	try {
		window.localStorage.setItem(SIDEBAR_KEY, collapsed ? "collapsed" : "expanded")
	} catch {
		// Private window: the choice lasts until the page closes.
	}
}

function useCompactSidebar(): boolean {
	const [compact, setCompact] = useState(() => window.matchMedia?.(SIDEBAR_COMPACT_QUERY).matches ?? false)
	useEffect(() => {
		const query = window.matchMedia?.(SIDEBAR_COMPACT_QUERY)
		if (!query) return
		const update = () => setCompact(query.matches)
		update()
		query.addEventListener("change", update)
		return () => query.removeEventListener("change", update)
	}, [])
	return compact
}

function routeRequiresAuth(route: DashboardRoute): boolean {
	return route !== "marketplace" && route !== "recommendations"
}

function routeLoginTarget(route: DashboardRoute): string {
	switch (route) {
		case "strategies":
			return tr("nav.strategies")
		case "custom":
			return tr("nav.custom")
		case "live":
			return tr("nav.live")
		case "credentials":
			return tr("nav.credentials")
		case "account":
			return tr("account.center")
		default:
			return tr("nav.workspace")
	}
}

function routeLoginTitle(route: DashboardRoute): string {
	return tr("auth.gateRouteTitle", { target: routeLoginTarget(route) })
}

const marketplaceRouteMemory = "marketplace.route"

const marketplaceIdentity = (strategy: MarketplaceStrategy) => `${strategy.slug}\u0000${strategy.version}`

function DashboardApp({ identity }: { identity: DashboardIdentity }) {
	const { resolvedLocale } = useLocale()
	const { route: page, navigate: setPage } = useDashboardRoute()
	const {
		accountUser,
		authNotice,
		authState,
		emailStep,
		emailCodeError,
		googleSetup,
		loginBusy,
		loginStatus,
		referralNotice,
		resendSeconds,
		unavailableKind,
		requestEmailCode,
		confirmEmailCode,
		clearEmailCodeError,
		clearReferralNotice,
		resendEmailCode,
		openGoogleLogin,
		markGoogleLinkOpened,
		renewGoogleLink,
		changeEmail,
		logout,
		recheck,
		retry,
	} = useDashboardAuth()
	const {
		error,
		job,
		loading,
		refreshAll,
		remove,
		reportError,
		runs,
		selectRecommendation: installRecommendation,
		startBacktest,
		deploy,
		strategies,
		strategiesLoaded,
	} = useDashboardData(authState, accountUser?.id ?? null, page, resolvedLocale)
	const [strategyFocus, setStrategyFocus] = useState("")
	// Raised to show a section's first page again: its pages remount with nothing remembered.
	const [sectionEpoch, setSectionEpoch] = useState(0)
	// The Marketplace section has two pages (the catalog and the strategy match); the sidebar returns to the last one.
	useEffect(() => {
		if (page === "marketplace" || page === "recommendations") rememberView(marketplaceRouteMemory, page)
	}, [page])
	const openSection = (id: DashboardRoute) => {
		const current = page === "recommendations" ? "marketplace" : page
		if (id !== current) {
			setPage(id === "marketplace" && recallView(marketplaceRouteMemory) === "recommendations" ? "recommendations" : id)
			return
		}
		const reset = () => {
			forgetViews(`${id}.`)
			setSectionEpoch((value) => value + 1)
		}
		if (page === id) requestLeave(reset)
		else {
			reset()
			setPage(id)
		}
	}
	// The sidebar starts as the narrow 60px icon rail; the toggle still expands it.
	const [sidebarCollapsed, setSidebarCollapsed] = useState(readSidebarCollapsed)
	const compactSidebar = useCompactSidebar()
	const showIconRail = compactSidebar || sidebarCollapsed
	const activities = useActivities()
	const [loginGate, setLoginGate] = useState<MarketplaceLoginRequest | null>(null)
	const [pendingInstall, setPendingInstall] = useState<MarketplaceInstallIntent | null>(null)
	const [pendingRecommendation, setPendingRecommendation] = useState<{
		card: MatcherCard
		installedName?: string
	} | null>(null)
	const [pendingRoute, setPendingRoute] = useState<DashboardRoute | null>(null)
	// The account the next visit to the Live page opens on (a deployment, a chat card's account).
	const [liveFocus, setLiveFocus] = useState<LiveTarget | null>(null)
	const [marketplaceStrategies, setMarketplaceStrategies] = useState<Record<string, MarketplaceStrategy>>({})
	const [handoffStrategy, setHandoffStrategy] = useState<StrategyHandoffTarget | null>(null)
	// The custom strategy a conversation link or a new copy opens on the custom strategies page.
	const [customFocus, setCustomFocus] = useState<CustomStrategyTarget | null>(null)
	// The redeem dialog to open on the Marketplace, and one waiting for sign-in to finish.
	const [redeemRequest, setRedeemRequest] = useState<RedeemRequest | null>(null)
	const [pendingRedeem, setPendingRedeem] = useState<RedeemRequest | null>(null)
	const confirm = useConfirm()
	const { toast } = useToast()
	const clearLiveFocus = useCallback(() => setLiveFocus(null), [])
	const openLive = useCallback((target: LiveTarget | null) => {
		setLiveFocus(target)
		setPage("live")
	}, [setPage])
	const deployAndOpen: Deploy = async (request) => {
		const deployed = await deploy(request)
		if (!deployed) return false
		const strategy = strategies.find((item) => item.name === request.strategy)
		toast({ description: tr("strategies.deployed", { name: strategy?.display_name || request.strategy, venue: request.venue,
			mode: tr(`enums.mode.${request.mode}`, { defaultValue: request.mode }) }) })
		openLive({ venue: request.venue, mode: request.mode, instanceId: deployed.instanceId })
		return true
	}
	const authenticated = authState === "authenticated"
	const rememberMarketplaceStrategies = useCallback((items: MarketplaceStrategy[]) => {
		setMarketplaceStrategies(Object.fromEntries(items.map((item) => [marketplaceIdentity(item), item])))
	}, [])
	const clearHandoffStrategy = useCallback(() => setHandoffStrategy(null), [])
	const clearRedeemRequest = useCallback(() => setRedeemRequest(null), [])
	const openRedeem = useCallback((request: RedeemRequest) => {
		setRedeemRequest(request)
		setPage("marketplace")
	}, [setPage])
	const clearCustomFocus = useCallback(() => setCustomFocus(null), [])
	const openCustom = useCallback((target: CustomStrategyTarget) => {
		setCustomFocus(target)
		setPage("custom")
	}, [setPage])
	const consumeHandoff = useCallback((target: StrategyHandoffTarget) => {
		setHandoffStrategy(target)
		window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#/marketplace`)
		setPage("marketplace")
	}, [setPage])

	useEffect(() => {
		const consume = () => {
			const custom = customStrategyTargetFromHash()
			if (custom) {
				window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#/custom`)
				openCustom(custom)
				return
			}
			const live = liveTargetFromHash()
			if (live) {
				window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#/live`)
				openLive(live)
				return
			}
			const code = redeemCodeFromHash()
			if (code) {
				// The code leaves the address bar at once; the dialog keeps it.
				window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#/marketplace`)
				openRedeem({ code })
				return
			}
			const target = strategyTargetFromHash()
			if (!target) return
			// A custom strategy revision is never in the Marketplace: open its own page.
			const revision = /^custom-([a-z0-9]{6})-r([1-9][0-9]{0,5})$/.exec(target.slug)
			if (revision) {
				window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#/custom`)
				openCustom({ customId: revision[1], revision: Number(revision[2]) })
				return
			}
			consumeHandoff(target)
		}
		consume()
		const onHashChange = () => consume()
		window.addEventListener("hashchange", onHashChange)
		return () => window.removeEventListener("hashchange", onHashChange)
		}, [consumeHandoff, openCustom, openLive, openRedeem, setPage])

	// Operations that change money or accounts ask the user here before the Host runs them.
	useEffect(() => {
		setConfirmationHandler((confirmation, request) => confirm(confirmationDialog(confirmation, request)))
		return () => setConfirmationHandler(async () => false)
	}, [confirm])

	useEffect(() => {
		if (error) toast({ description: error.message, variant: "destructive" })
	}, [error, toast])

	const requireLogin = (request: MarketplaceLoginRequest) => {
		if (request.pendingInstall) setPendingInstall(request.pendingInstall)
		if (request.pendingRedeem) setPendingRedeem(request.pendingRedeem)
		if (request.afterLoginRoute) setPendingRoute(request.afterLoginRoute)
		setLoginGate(request)
	}

	useEffect(() => {
		if (authenticated) {
			setLoginGate(null)
			if (pendingRedeem) {
				openRedeem(pendingRedeem)
				setPendingRedeem(null)
			}
			if (pendingRoute) {
				setPage(pendingRoute)
				setPendingRoute(null)
			}
			return
		}
		if (authState === "unauthenticated" && routeRequiresAuth(page)) {
			setPage("marketplace")
			requireLogin({
				title: routeLoginTitle(page),
				description: tr("auth.gateRouteDescription"),
				// A conversation's link to a trading account still opens there after signing in.
				...(page === "live" && liveFocus ? { afterLoginRoute: "live" as const } : {}),
			})
		}
	}, [authState, authenticated, liveFocus, openRedeem, page, pendingRedeem, pendingRoute, setPage])

	useEffect(() => {
		if (!authenticated || !pendingRecommendation) return
		const { card } = pendingRecommendation
		void installRecommendation(card, pendingRecommendation.installedName)
			.then((verified) => {
				setStrategyFocus(verified.name)
				setPage("strategies")
			})
			.catch((error: unknown) => {
				if (isEntitlementRequired(error)) openRedeem({ slug: card.slug, name: card.name, version: card.version })
				else reportError(error instanceof Error ? error.message : tr("marketplace.installError"), error)
			})
			.finally(() => setPendingRecommendation(null))
	}, [authenticated, installRecommendation, openRedeem, pendingRecommendation, reportError, setPage])

	const selectRecommendation = async (card: MatcherCard, installedName?: string) => {
		if (!authenticated) {
			setPendingRecommendation({ card, installedName })
			requireLogin({
				title: tr("auth.gateRecommendationInstallTitle"),
				description: tr("auth.gateRecommendationInstallDescription"),
			})
			return
		}
		let verified: Awaited<ReturnType<typeof installRecommendation>>
		try {
			verified = await installRecommendation(card, installedName)
		} catch (error) {
			// A recommended strategy can need an agent redeem code: open the redeem dialog instead of failing.
			if (!isEntitlementRequired(error)) throw error
			openRedeem({ slug: card.slug, name: card.name, version: card.version })
			return
		}
		setStrategyFocus(verified.name)
		setPage("strategies")
	}

	const nav = [
		{ id: "marketplace" as const, icon: MarketplaceIcon, label: tr("nav.marketplace") },
		{ id: "strategies" as const, icon: StrategiesIcon, label: tr("nav.strategies") },
		{ id: "custom" as const, icon: EditIcon, label: tr("nav.custom") },
		{ id: "live" as const, icon: MonitorIcon, label: tr("nav.live") },
		{
			id: "credentials" as const,
			icon: AccountLinkIcon,
			label: tr("nav.credentials"),
		},
	]
	// The account center has no entry among the pages: it opens from the account menu at the foot.
	const pageLabel = page === "recommendations"
		? `${tr("nav.marketplace")} / ${tr("marketplace.matcher")}`
		: page === "account" ? tr("account.center")
		: nav.find((item) => item.id === page)?.label ?? ""
	const environmentLabel = tr(identity.environment === "local" ? "nav.localEnvironment"
		: identity.environment === "production" ? "nav.productionEnvironment" : "nav.unknownEnvironment")
	const runtimeLabel = environmentLabel + (identity.version ? ` · v${identity.version}` : "")

	if (authState === "unavailable")
		return (
			<AuthScreen
				authState={authState}
				step={emailStep}
				busy={loginBusy}
				status={loginStatus}
				emailCodeError={emailCodeError}
				resendSeconds={resendSeconds}
				googleSetup={googleSetup}
				unavailableKind={unavailableKind}
				referralNotice={referralNotice}
				onReferralEdit={clearReferralNotice}
				onEmail={requestEmailCode}
				onCode={confirmEmailCode}
				onCodeEdit={clearEmailCodeError}
				onResend={resendEmailCode}
				onGoogleOpen={openGoogleLogin}
				onGoogleLinkOpened={markGoogleLinkOpened}
				onGoogleRenew={renewGoogleLink}
				onChangeEmail={changeEmail}
				onRetry={() => void retry()}
			/>
		)

	return (
		<div className={`app-shell${showIconRail ? " sidebar-collapsed" : ""}`}>
			<aside className="sidebar">
				<div className="brand">
					<span className="brand-link">
						<img className="brand-mark" src={`${import.meta.env.BASE_URL}brand/icon.png`} width="28" height="28" alt="" />
						<span className="brand-name">AlgoRover</span>
					</span>
					{!compactSidebar && (
						<button
							className="sidebar-toggle"
							aria-expanded={!sidebarCollapsed}
							aria-label={tr(sidebarCollapsed ? "nav.expand" : "nav.collapse")}
							onClick={() => {
								writeSidebarCollapsed(!sidebarCollapsed)
								setSidebarCollapsed(!sidebarCollapsed)
							}}
						>
							<MenuIcon size={16} />
						</button>
					)}
				</div>
				<p className="nav-label">{tr("nav.workspace")}</p>
				<nav>
					{nav.map(({ id, icon: Icon, label }) => (
						<RailTip key={id} label={label} show={showIconRail}>
							<button
								aria-label={label}
								className={page === id || (id === "marketplace" && page === "recommendations") ? "active" : ""}
								onClick={() => {
									if (!authenticated && routeRequiresAuth(id)) {
										requireLogin({
											title: routeLoginTitle(id),
											description: tr("auth.gateRouteDescription"),
											afterLoginRoute: id,
										})
										return
									}
									openSection(id)
								}}
							>
								<Icon size={19} />
								<span className="nav-text">{label}</span>
								{!authenticated && routeRequiresAuth(id) && (
									<span className="nav-login-badge">{tr("auth.signIn")}</span>
								)}
							</button>
						</RailTip>
					))}
				</nav>
				<ActivityCard activities={activities} collapsed={showIconRail} />
				<div className="sidebar-tools">
					<AccountMenu
						signedIn={authenticated}
						user={accountUser}
						version={identity.version ?? ""}
						environment={identity.environment === "production" ? null : { label: environmentLabel, origin: identity.marketplace_origin }}
						collapsed={showIconRail}
						active={page === "account"}
						onOpenAccount={() => setPage("account")}
						onSignIn={() =>
							requireLogin({
								title: tr("auth.gateGenericTitle"),
								description: tr("auth.gateGenericDescription"),
							})
						}
						onSignOut={() =>
							void logout().then((code) => {
								if (code) reportError(tr("auth.logoutFailed"))
							})
						}
					/>
				</div>
			</aside>
			<main className="main">
				<header>
					<div className="crumb">
						{tr("nav.workspace")} <span>/</span>{" "}
						<b>{pageLabel}</b>
					</div>
					{identity.placement !== undefined && (() => {
						const remote = identity.placement === "remote"
						const label = remote ? `${tr("nav.remotePlacement")}${identity.placement_host ? ` · ${identity.placement_host}` : ""}` : tr("nav.localPlacement")
						const hint = tr(remote ? "nav.remotePlacementHint" : "nav.localPlacementHint")
						return (
							<Tooltip>
								<TooltipTrigger asChild>
									<span className={`placement-badge${remote ? "" : " local"}`} tabIndex={0} aria-label={`${label}: ${hint}`}>
										{label}
									</span>
								</TooltipTrigger>
								<TooltipContent side="bottom" align="end">{hint}</TooltipContent>
							</Tooltip>
						)
					})()}
					{identity.autostart === false && (
						<Tooltip>
							<TooltipTrigger asChild>
								<span className="placement-badge warning" tabIndex={0} aria-label={`${tr("nav.noAutostart")}: ${tr("nav.noAutostartHint")}`}>
									{tr("nav.noAutostart")}
								</span>
							</TooltipTrigger>
							<TooltipContent side="bottom" align="end" className="max-w-[360px]">{tr("nav.noAutostartHint")}</TooltipContent>
						</Tooltip>
					)}
				</header>
				<div className="content">
					{authenticated && identity.autostart === false && <AutostartNotice />}
					{authenticated && authNotice && <AuthServiceNotice reason={authNotice} onRecheck={recheck} />}
					{error && <ErrorNotice error={error} context={{ page: pageLabel, version: runtimeLabel }} onDismiss={() => reportError("")}
						onRedeem={() => { reportError(""); openRedeem({}) }} />}
					<JobBanner job={job} context={{ page: pageLabel, version: runtimeLabel }} onRedeem={() => openRedeem({})} />
					<DashboardErrorBoundary key={`${accountUser?.id ?? ""}:${page}:${sectionEpoch}`} scope="page">
						<Suspense fallback={<div className="runtime-empty">{tr("common.loading")}</div>}>
							{authenticated && page === "strategies" && (
								<StrategyOperations
									strategies={strategies}
									runs={runs}
									startBacktest={startBacktest}
									deploy={deployAndOpen}
									job={job}
									remove={remove}
									loaded={strategiesLoaded || Boolean(error)}
									focusName={strategyFocus}
									onFocusHandled={() => setStrategyFocus("")}
									marketplaceStrategies={Object.values(marketplaceStrategies)}
									onCustomized={(customId, notice) => {
										toast({ description: notice })
										void refreshAll()
										openCustom({ customId, revision: null })
									}}
								/>
							)}
							{authenticated && page === "custom" && (
								<CustomStrategiesPage
									strategies={strategies}
									runs={runs}
									renderWorkspace={(strategy) => (
										<Suspense fallback={<div className="runtime-empty">{tr("common.loading")}</div>}>
											<StrategyWorkspaceV1 key={strategy.name} strategy={strategy} runs={runs} startBacktest={startBacktest}
												deploy={deployAndOpen} job={job} onBack={() => undefined} embedded
												memoryKey={`custom.detail.workspace.${strategy.name}`} />
										</Suspense>
									)}
									focus={customFocus}
									onFocusHandled={clearCustomFocus}
									onOpenLive={openLive}
									onChanged={refreshAll}
									onError={reportError}
								/>
							)}
							{page === "marketplace" && (
								<MarketplaceOperations
									authenticated={authenticated}
									installed={strategies}
									pendingInstall={pendingInstall}
									onInstalled={() => void refreshAll()}
									onLoginRequired={requireLogin}
									onPendingInstallSettled={() => setPendingInstall(null)}
									onOpenStrategies={(name) => {
										setStrategyFocus(name)
										setPage("strategies")
									}}
									onOpenRecommendations={() => setPage("recommendations")}
									onCatalogLoaded={rememberMarketplaceStrategies}
									handoffTarget={handoffStrategy}
									onHandoffHandled={clearHandoffStrategy}
									redeemRequest={redeemRequest}
									onRedeemRequestHandled={clearRedeemRequest}
								/>
							)}
							{page === "recommendations" && (
								<StrategyRecommendationPage
									installed={authenticated ? strategies : []}
									onBack={() => {
										// Leaving the match by its own back link ends it; switching sections keeps it.
										forgetViews("marketplace.match.")
										setPage("marketplace")
									}}
									onSelect={selectRecommendation}
								/>
							)}
							{authenticated && page === "live" && (
								<TradingPage accountRef={accountUser?.id ?? null} onNavigate={setPage} strategies={strategies}
									strategiesLoaded={strategiesLoaded && !loading} onRefreshStrategies={refreshAll}
									focus={liveFocus} onFocusHandled={clearLiveFocus} />
							)}
							{authenticated && page === "credentials" && <Credentials />}
							{authenticated && page === "account" && <AccountHistory user={accountUser} placement={identity.placement} onRedeem={(code) => openRedeem({ code })} />}
						</Suspense>
					</DashboardErrorBoundary>
				</div>
			</main>
			<LoginGateDialog
				open={Boolean(loginGate)}
				title={loginGate?.title ?? tr("auth.gateGenericTitle")}
				description={loginGate?.description ?? tr("auth.gateGenericDescription")}
				authState={authState}
				step={emailStep}
				busy={loginBusy}
				status={loginStatus}
				emailCodeError={emailCodeError}
				resendSeconds={resendSeconds}
				googleSetup={googleSetup}
				referralNotice={referralNotice}
				onReferralEdit={clearReferralNotice}
				onOpenChange={(open) => {
					if (open) return
					setLoginGate(null)
					clearReferralNotice()
					if (!authenticated) {
						setPendingInstall(null)
						setPendingRecommendation(null)
						setPendingRedeem(null)
						setPendingRoute(null)
						// Closing in the middle of the e-mail code step ends that attempt (the Host login too), so the
						// dialog reopens at the e-mail step and a code sent for an abandoned attempt is never asked for.
						if (emailStep === "code") void changeEmail()
					}
				}}
				onEmail={requestEmailCode}
				onCode={confirmEmailCode}
				onCodeEdit={clearEmailCodeError}
				onResend={resendEmailCode}
				onGoogleOpen={openGoogleLogin}
				onGoogleLinkOpened={markGoogleLinkOpened}
				onGoogleRenew={renewGoogleLink}
				onChangeEmail={changeEmail}
			/>
		</div>
	)
}

function App({ identity = {} }: { identity?: DashboardIdentity }) {
	return (
		<DashboardErrorBoundary scope="page">
			<TooltipProvider>
				<ToastProvider dismissLabel={tr("common.dismiss")}>
					<ConfirmProvider>
						<DashboardApp identity={identity} />
					</ConfirmProvider>
				</ToastProvider>
			</TooltipProvider>
		</DashboardErrorBoundary>
	)
}
export default App
