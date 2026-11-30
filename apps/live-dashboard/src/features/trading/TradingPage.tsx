import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type Ref } from "react"
import { allHoldersFailed, errorMessage, tr } from "../../api/client"
import { callOperation, OperationCancelled, OperationError } from "../../api/operations"
import type { CredentialTarget, DashboardRoute, LiveTarget } from "../../app/routes"
import { oneOf, useRemembered } from "../../app/viewMemory"
import { useToast } from "../../components/ui/use-toast"
import { Badge } from "../../components/ui/badge"
import { Button } from "../../components/ui/button"
import { Card } from "../../components/ui/card"
import { Empty } from "../../components/Empty"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../../components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "../../components/ui/tabs"
import type { Strategy } from "../../model/types"
import { marketName } from "../../model/markets"
import { amount, dateTime, dayLabel, money, price, quantity, signedMoney, time, tone, totals } from "../../model/format"
import { CaretIcon } from "../../components/icons"
import type { Account, Activity, Command, Engine, Exposure, Instance, Intent, Market, OrderFills, ReconcileProblem, ServiceStatus, StateObject, TradingAction } from "./store"
import { AccountSwitcher, AttentionBanner } from "./AccountSwitcher"
import { accountStatus, activeInstanceStates, defaultTile, isAccount, quietEngineStates, type AccountTile } from "./accountStatus"
import { LogsDialog } from "./LogsDialog"
import { MarketBreakdown } from "./MarketBreakdown"
import { ReconcileStatus } from "./ReconcileStatus"
import { credentialCheckHint, credentialCheckScope, credentialCheckSummary, credentialCheckWarnings } from "../../model/credentialChecks"
import type { CredentialCheck } from "../../model/types"
import { memoryWarning } from "../../model/tradingMemory"
import { navigationOperations, useTrading } from "./useTrading"
import { blockedOrderText, instanceNoticeLines, modeLabel, reasonLabel, reasonText, reconcileProblemCause, reconcileProblemText, riskActivityText, stateLabel, stoppingStates } from "./statusText"
import "./live-layout.scss"
import "./live.scss"

type Failure = { reference?: string | null; headline?: string | null; occurred_at?: string | null; code?: string | null;
	source?: string | null; kind?: string | null; diagnostic_id?: string | null; parameters?: Record<string, unknown> }
type Names = (instanceId: string | null | undefined) => string
const failureText = (item: Failure) => item.code
	? tr(`errors.codes.${item.code}`, { defaultValue: item.headline ?? item.code }) : item.headline ?? ""

const actionLabel = (action: TradingAction) => tr(`trading.actions.${action.action}`, { defaultValue: action.action })
const sideLabel = (side: string | null | undefined) => side ? tr(`trading.sides.${side}`, { defaultValue: side }) : "—"
const quoteStaleText = (row: { mark_updated_at?: string | null }) => row.mark_updated_at
	? tr("trading.quoteStale", { time: time(row.mark_updated_at) })
	: tr("trading.quoteMissing")
/** Engine processes the supervisor cannot run normally (shown by EngineProcessAlerts). */
const troubledProcesses = new Set(["crash_loop", "unresponsive"])
/** Accounts in a fixed order (exchange, then live before demo), not in the order their data arrived. */
const modeOrder = ["live", "demo"]
const modeRank = (mode: string) => (modeOrder.includes(mode) ? modeOrder.indexOf(mode) : modeOrder.length)
const byAccountOrder = (a: Account, b: Account) =>
	(a.venue < b.venue ? -1 : a.venue > b.venue ? 1 : 0) || modeRank(a.mode) - modeRank(b.mode) || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0)
/** The account the page shows, kept per browser (a convenience: any account the service lists can be chosen). */
const SELECTED_ACCOUNT_KEY = "algorover.live.selectedAccount"
/** How long an account stays shown before the page asks the Host to refresh its strategy entitlements. */
const ENTITLEMENT_REFRESH_DELAY_MS = 500
const readSelected = () => { try { return window.localStorage.getItem(SELECTED_ACCOUNT_KEY) } catch { return null } }
const writeSelected = (key: string) => { try { window.localStorage.setItem(SELECTED_ACCOUNT_KEY, key) } catch { /* private window */ } }

function StateBadge({ object }: { object: StateObject }) {
	const variant = ["failed", "unattributed"].includes(object.state) ? "destructive" : ["running", "ready", "owned"].includes(object.state) ? "default" : "secondary"
	return <Badge variant={variant}>{stateLabel(object.state)}</Badge>
}

const actionKey = (action: TradingAction, scope: string) =>
	`${String(action.arguments.instance_id ?? action.arguments.instrument_id ?? scope)}|${action.action}`
const busyScope = (busy: string) => busy.split("|")[0]

const blockedText = (blocked: { code: string; parameters: Record<string, unknown> }, names: Names) => {
	const ids = Array.isArray(blocked.parameters.instance_ids) ? blocked.parameters.instance_ids.map(String) : []
	// A failed instance holds its slot too, and is not "still running".
	const code = blocked.code === "instance_limit_reached" && allHoldersFailed(blocked.parameters) ? `${blocked.code}_failed` : blocked.code
	return tr(`trading.blocked.${code}`, { limit: blocked.parameters.limit ?? 1, names: ids.map((id) => names(id)).join("、"),
		defaultValue: reasonText(blocked.code, blocked.parameters) })
}

function Actions({ actions, busy, scope, onRun, names }: { actions: TradingAction[]; busy: string; scope: string; onRun: (action: TradingAction) => void; names?: Names }) {
	if (!actions.length) return null
	return <div className="flex flex-wrap gap-2">
		{actions.map((action) => {
			const key = actionKey(action, scope)
			// A blocked action stays visible but cannot be clicked; the engine refuses it anyway.
			return <Button key={`${action.action}:${action.operation}`} size="sm"
				disabled={Boolean(action.blocked) || (busy !== "" && busyScope(busy) === busyScope(key))}
				title={action.blocked && names ? blockedText(action.blocked, names) : undefined}
				variant={action.danger === "danger" ? "destructive" : "outline"} onClick={() => onRun(action)}>
				{busy === key ? tr("common.loading") : actionLabel(action)}
			</Button>
		})}
	</div>
}

function Metric({ label, value }: { label: string; value: string }) {
	return <div><span>{label}</span><b>{value}</b></div>
}

function Money({ entries }: { entries: Array<[string, number]> }) {
	if (!entries.length) return <>—</>
	return <>{entries.map(([currency, value], index) => <span key={currency} className={tone(value)}>
		{index > 0 ? " · " : ""}{signedMoney(value, currency)}</span>)}</>
}

function unverifiedDydxSnapshot(account: Account): boolean {
	if (!isAccount(account, { venue: "DYDX", mode: "demo" })) return false
	const market = account.market
	if (!market) return true
	// A new Runtime reports the two results separately; an old Runtime still uses the original fields to decide whether an empty list can be trusted.
	if (market.readonly_snapshot) return market.readonly_snapshot.state !== "available"
	return !market.readonly && market.reconcile?.healthy === false && market.account?.stale === true
}

export function InstanceCard({ instance, account, name, names, busy, packageMissing = false, focus = null, onRun }: {
	instance: Instance; account: Account; name: string; names: Names; busy: string
	/** The strategy was deleted or uninstalled after this instance stopped: it cannot run again. */
	packageMissing?: boolean
	/** The request that opened the page at this instance: each new one brings it back into view. */
	focus?: LiveTarget | null; onRun: (action: TradingAction) => void
}) {
	const cardRef = useRef<HTMLDivElement>(null)
	const focused = focus !== null
	useEffect(() => { if (focus) cardRef.current?.scrollIntoView?.({ block: "nearest", behavior: "smooth" }) }, [focus])
	const market = account.market
	const [logsOpen, setLogsOpen] = useState(false)
	const running = activeInstanceStates.has(instance.actual.state)
	const positions = (market?.positions ?? []).filter((item) => item.instance_id === instance.instance_id)
	const realized = totals((market?.realized_pnl ?? []).filter((item) => item.instance_id === instance.instance_id))
	const fresh = positions.filter((item) => item.mark_stale !== true)
	const stalePosition = positions.find((item) => item.mark_stale === true)
	const unrealized = totals(fresh.map((item) => ({ amount: item.unrealized_pnl, currency: item.currency })))
	// Read-only account positions have no strategy ownership; the unmatched instance position count must not be shown as zero.
	const unverified = unverifiedDydxSnapshot(account)
		|| (account.venue.toUpperCase() === "DYDX" && account.mode === "demo" && !!market?.readonly)
	const stale = running && (!market || !market.node_running || unverified)
	const notice = [...instanceNoticeLines(instance, account.engine, Object.values(account.intents)), ...(packageMissing ? [tr("trading.packageMissing.notice")] : [])]
	// Running it again would only be refused: what is left is closing its position and deleting the record.
	const actions = packageMissing ? instance.actual.actions.filter((action) => action.operation !== "trading.instance.resume")
		: instance.actual.actions
	const blocked = actions.flatMap((action) => action.blocked ? [blockedText(action.blocked, names)] : [])
	return <Card ref={cardRef} className={`runtime-panel gap-0${stale ? " stale" : ""}${focused ? " focused" : ""}`} aria-current={focused ? "true" : undefined}
		data-testid={`instance-${instance.instance_id}`}>
		<div className="card-head">
			<div>
				<h2>{name} <span className="text-xs font-normal text-muted-foreground">{instance.strategy.version}</span>
					{packageMissing && <span className="ml-2 text-xs font-normal text-muted-foreground" data-testid="package-missing">{tr("trading.packageMissing.tag")}</span>}</h2>
				<p>{(instance.instruments ?? []).map(marketName).join(" · ") || "—"}
					{" · "}{stale ? tr("live.stale") : market?.updated_at ? tr("live.updated", { time: time(market.updated_at) }) : tr("trading.notRunningNow")}
					{instance.created_at && <span data-testid="instance-deployed">{" · "}{tr("trading.deployedAt", { time: dateTime(instance.created_at) })}</span>}</p>
			</div>
			<StateBadge object={instance.actual} />
		</div>
			{notice.length > 0 && <div className="runtime-warning" role="status">
				{notice.map((line) => <p key={line}>{line}</p>)}
			</div>}
		<div className="runtime-metrics" data-testid="instance-money">
			<div className="runtime-pnl"><span>{tr("live.realized")}</span><b><Money entries={realized} /></b></div>
			<div><span>{tr("live.unrealized")}</span><b>{stalePosition && unrealized.length === 0
				? <span className="text-muted-foreground">{quoteStaleText(stalePosition)}</span>
				: <><Money entries={unrealized} />{stalePosition ? <span className="text-muted-foreground"> {quoteStaleText(stalePosition)}</span> : null}</>}</b></div>
			<Metric label={tr("live.positions")} value={unverified ? "—" : String(positions.length)} />
			<Metric label={tr("trading.desired")} value={stateLabel(instance.desired.state)} />
		</div>
		<MarketBreakdown instance={instance} market={market} />
		<div className="flex flex-wrap items-center gap-2 p-4 pt-0">
			<Actions actions={actions} busy={busy} scope={account.key} onRun={onRun} names={names} />
			<Button size="sm" variant="ghost" onClick={() => setLogsOpen(true)}>{tr("trading.logs.button")}</Button>
		</div>
		{blocked.length > 0 && <p className="runtime-note" data-testid="blocked-hint">{[...new Set(blocked)].join(" ")}</p>}
		{logsOpen && <LogsDialog open onClose={() => setLogsOpen(false)} venue={account.venue} mode={account.mode}
			instanceId={instance.instance_id} name={name} />}
	</Card>
}

function TableCard({ title, empty, note, children, count }: { title: string; empty: string; note?: React.ReactNode; children: React.ReactNode; count: number }) {
	return <div className="runtime-table"><div className="runtime-table-head"><h3>{title}</h3></div>{note}{count ? children : <p>{empty}</p>}</div>
}

/** What a quantity of each instrument counts, from the account's money view; undefined until it answers. */
type Units = Market["quantity_units"]

function PositionsTable({ market, names, unverified }: { market: Market | null; names: Names; unverified: boolean }) {
	const rows = market?.positions ?? []
	return <TableCard title={tr("live.positions")} empty={tr(unverified ? "live.dydxSnapshotUnverified" : market?.readonly ? "live.dydxReadonlyEmpty" : "live.noPositions")} count={rows.length}>
		<Table><TableHeader><TableRow>
			<TableHead>{tr("live.market")}</TableHead><TableHead>{tr("live.side")}</TableHead><TableHead>{tr("live.size")}</TableHead>
			<TableHead>{tr("live.entryPrice")}</TableHead><TableHead>{tr("trading.markPrice")}</TableHead>
			<TableHead>{tr("live.unrealized")}</TableHead><TableHead>{tr("live.opened")}</TableHead><TableHead>{tr("trading.owner")}</TableHead>
		</TableRow></TableHeader>
		<TableBody>{rows.map((row) => <TableRow key={`${row.instrument_id}:${row.side}:${row.instance_id ?? ""}`}>
			<TableCell>{marketName(row.instrument_id)}</TableCell><TableCell>{sideLabel(row.side)}</TableCell>
			<TableCell>{quantity(row.quantity, market?.quantity_units?.[row.instrument_id])}</TableCell><TableCell>{price(row.avg_px_open)}</TableCell>
			<TableCell>{row.mark_stale ? quoteStaleText(row) : price(row.mark_price)}</TableCell>
			<TableCell className={tone(row.unrealized_pnl)}>{row.mark_stale ? "—" : signedMoney(row.unrealized_pnl, row.currency)}</TableCell>
			<TableCell>{dateTime(row.ts_opened)}</TableCell><TableCell>{market?.readonly ? tr("live.dydxReadonlyOwner") : row.owner_unverified ? tr("trading.ownerUnverified") : names(row.instance_id)}</TableCell>
		</TableRow>)}</TableBody></Table>
	</TableCard>
}

/** Healthy cycles in a row an order must be missing at the exchange before the engine concludes it (``ABSENT_CYCLES_REQUIRED``). */
const absenceCyclesRequired = 3

function absenceNote(intent: Intent) {
	const count = Number(intent.absent_cycles ?? 0)
	if (!(count > 0)) return null
	return <span className="block text-xs text-warning">{tr("trading.intents.absentAtVenue", { count, required: absenceCyclesRequired })}</span>
}

function OrdersTable({ intents, names, unverified, units }: { intents: Intent[]; names: Names; unverified: boolean; units: Units }) {
	const note = unverified && intents.length > 0 ? <p role="status">{tr("live.dydxOrdersUnknown")}</p> : undefined
	return <TableCard title={tr("live.orders")} empty={tr(unverified ? "live.dydxOrdersUnknown" : "live.noOrders")} note={note} count={intents.length}>
		<Table><TableHeader><TableRow>
			<TableHead>{tr("live.market")}</TableHead><TableHead>{tr("live.side")}</TableHead><TableHead>{tr("live.type")}</TableHead>
			<TableHead>{tr("live.size")}</TableHead><TableHead>{tr("live.price")}</TableHead><TableHead>{tr("live.status")}</TableHead>
			<TableHead>{tr("trading.owner")}</TableHead>
		</TableRow></TableHeader>
		<TableBody>{intents.map((intent) => <TableRow key={intent.intent_id}>
			<TableCell>{marketName(intent.instrument_id)}</TableCell><TableCell>{sideLabel(intent.side)}</TableCell>
			<TableCell>{tr(`trading.orderTypes.${String(intent.order_type ?? "")}`, { defaultValue: String(intent.order_type ?? "—") })}</TableCell>
			<TableCell>{quantity(intent.quantity as string | undefined, units?.[intent.instrument_id ?? ""])}</TableCell><TableCell>{price(intent.price as string | undefined)}</TableCell>
			<TableCell>{tr(`trading.intents.${intent.state}`, { defaultValue: intent.state })}{absenceNote(intent)}</TableCell>
			<TableCell>{intent.instance_id ? names(intent.instance_id) : tr("trading.platform")}</TableCell>
		</TableRow>)}</TableBody></Table>
	</TableCard>
}

/** Settlement currencies lead the account table, in this order; every other coin follows by name. */
const leadingCurrencies = ["USDT", "USDC", "BTC", "ETH"]
const isSummary = (row: { account_scope?: string }) => row.account_scope === "unified" || row.account_scope === "cross_margin"
const isEmptyRow = (row: { total?: string | null; free?: string | null; margin_used?: string | null; unrealized_pnl?: string | null }) =>
	[row.total, row.free, row.margin_used, row.unrealized_pnl].every((value) => value == null || Number(value) === 0)
const currencyRank = (currency: string) => {
	const index = leadingCurrencies.indexOf(currency.toUpperCase())
	return index === -1 ? leadingCurrencies.length : index
}

function BalancesTable({ market, unverified }: { market: Market | null; unverified: boolean }) {
	const account = market?.account
	const seen = new Set<string>()
	const rows = (account?.rows ?? [])
		.filter((row) => {
			const currency = String(row.currency ?? "").toUpperCase()
			const key = `${currency}:${row.account_scope ?? ""}`
			if (!currency || seen.has(key) || (isEmptyRow(row) && !isSummary(row))) return false
			seen.add(key)
			return true
		})
		.sort((a, b) => Number(isSummary(b)) - Number(isSummary(a))
			|| currencyRank(a.currency) - currencyRank(b.currency)
			|| a.currency.toUpperCase().localeCompare(b.currency.toUpperCase()))
	const note = <p role="status" className={`mb-3 text-xs ${account?.stale ? "text-warning" : "text-muted-foreground"}`}>
		{tr("live.accountExchange")} · {account?.read_at ? tr("live.accountUpdated", { time: dateTime(account.read_at) })
			: unverified && account?.last_success_at ? tr("live.dydxLastSuccessfulQuery", { time: dateTime(account.last_success_at) })
				: tr("live.accountNotFetched")}
		{account?.read_at && account.stale ? ` · ${tr("live.accountOutdated")}` : ""}
		{rows.some((row) => row.account_scope === "unified") ? ` · ${tr("live.accountSummaryNote")}` : ""}
		{rows.some((row) => row.account_scope === "cross_margin") ? ` · ${tr("live.deribitSummaryNote")}` : ""}
	</p>
	return <TableCard title={tr("live.accounts")} empty={tr(unverified ? "live.dydxSnapshotUnverified" : "live.noAccounts")} note={note} count={rows.length}>
		<Table><TableHeader><TableRow>
			<TableHead>{tr("live.currency")}</TableHead><TableHead title={tr("live.equityHelp")}>{tr("live.equity")}</TableHead>
			<TableHead>{tr("live.balance")}</TableHead><TableHead>{tr("live.available")}</TableHead>
			<TableHead>{tr("live.marginUsed")}</TableHead><TableHead>{tr("live.unrealized")}</TableHead>
		</TableRow></TableHeader>
		<TableBody>{rows.map((row) => <TableRow key={`${row.currency}:${row.account_scope ?? ""}`}>
			<TableCell>{row.account_scope === "cross_margin" ? tr("live.deribitSummary") : isSummary(row) ? tr("live.accountSummary") : row.currency}</TableCell><TableCell>{amount(row.equity)}</TableCell>
			<TableCell>{amount(row.total)}</TableCell><TableCell>{amount(row.free)}</TableCell>
			<TableCell>{amount(row.margin_used)}</TableCell><TableCell className={tone(row.unrealized_pnl)}>{amount(row.unrealized_pnl)}</TableCell>
		</TableRow>)}</TableBody></Table>
	</TableCard>
}

const fillPageSize = 10
const liquidityLabel = (side: string | null | undefined) =>
	side ? tr(`trading.liquidity.${side}`, { defaultValue: side }) : "—"
const orderKey = (order: OrderFills) => order.client_order_id ?? `trade:${order.fills[0]?.trade_id}`

function OrderRows({ order, names, units, open, onToggle }: { order: OrderFills; names: Names; units: Units; open: boolean; onToggle: () => void }) {
	const several = order.fills.length > 1
	return <>
		<TableRow>
			<TableCell>{dateTime(order.ts_event)}
				{several && <Button variant="ghost" size="sm" className="runtime-fill-toggle" aria-expanded={open} onClick={onToggle}>
					{tr("live.fillCount", { count: order.fills.length })}
					<CaretIcon size={10} className={open ? undefined : "collapsed"} aria-hidden="true" />
				</Button>}</TableCell>
			<TableCell>{marketName(order.instrument_id)}</TableCell>
			<TableCell>{sideLabel(order.side)}</TableCell>
			<TableCell>{order.order_type ? tr(`trading.orderTypes.${order.order_type}`, { defaultValue: order.order_type }) : tr("trading.unknownOrderType")}</TableCell>
			<TableCell>{quantity(order.quantity, units?.[order.instrument_id])}</TableCell><TableCell>{price(order.price)}</TableCell>
			<TableCell>{liquidityLabel(order.liquidity_side)}</TableCell>
			<TableCell>{order.commissions?.length ? order.commissions.map(money).join(" · ") : "—"}</TableCell>
			<TableCell className={tone(order.realized_pnl)}>{signedMoney(order.realized_pnl, order.realized_currency)}</TableCell>
			<TableCell>{order.instance_id ? names(order.instance_id) : tr("trading.platform")}</TableCell>
		</TableRow>
		{several && open && order.fills.map((fill) => <TableRow key={fill.trade_id} className="runtime-fill-detail">
			<TableCell>{dateTime(fill.ts_event)}</TableCell><TableCell /><TableCell /><TableCell />
			<TableCell>{quantity(fill.quantity, units?.[order.instrument_id])}</TableCell><TableCell>{price(fill.price)}</TableCell>
			<TableCell>{liquidityLabel(fill.liquidity_side)}</TableCell><TableCell>{money(fill.commission)}</TableCell>
			<TableCell /><TableCell />
		</TableRow>)}
	</>
}

function FillsTable({ account, names }: { account: Account; names: Names }) {
	const [offset, setOffset] = useState(0)
	const [page, setPage] = useState<{ items: OrderFills[]; has_more: boolean } | null>(null)
	const [failed, setFailed] = useState(false)
	const [opened, setOpened] = useState<ReadonlySet<string>>(new Set())
	const version = offset === 0 ? account.fills : 0
	useEffect(() => {
		let cancelled = false
		callOperation<{ items: OrderFills[]; has_more: boolean }>("trading.fills.list",
			{ venue: account.venue, mode: account.mode, limit: fillPageSize, offset, group: "order" })
			.then((value) => { if (!cancelled) { setPage(value); setFailed(false) } })
			.catch(() => { if (!cancelled) setFailed(true) })
		return () => { cancelled = true }
	}, [account.venue, account.mode, offset, version])
	const toggle = (key: string) => setOpened((current) => {
		const next = new Set(current)
		if (!next.delete(key)) next.add(key)
		return next
	})
	if (!page && !failed) return null
	return <section className="runtime-table" aria-label={tr("live.recentFills")}>
		<div className="runtime-table-head"><h3>{tr("live.recentFills")}</h3>
			{page && (offset > 0 || page.has_more) && <nav className="runtime-pagination" aria-label={tr("live.tablePagination", { title: tr("live.recentFills") })}>
				<Button size="sm" variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - fillPageSize))}>{tr("live.previousPage")}</Button>
				<Button size="sm" variant="outline" disabled={!page.has_more} onClick={() => setOffset(offset + fillPageSize)}>{tr("live.nextPage")}</Button>
			</nav>}
		</div>
		{failed && <p role="alert" className="runtime-pagination-error">{tr("live.paginationError")}</p>}
		{page && page.items.length === 0 && offset === 0 ? <p>{tr("live.noFills")}</p> : page && <Table>
			<TableHeader><TableRow>
				<TableHead>{tr("live.time")}</TableHead><TableHead>{tr("live.market")}</TableHead><TableHead>{tr("live.side")}</TableHead>
				<TableHead>{tr("live.type")}</TableHead><TableHead>{tr("live.size")}</TableHead><TableHead>{tr("live.price")}</TableHead>
				<TableHead>{tr("live.liquidity")}</TableHead><TableHead>{tr("live.fee")}</TableHead>
				<TableHead title={tr("live.closedPnlHelp")}>{tr("live.closedPnl")}</TableHead><TableHead>{tr("trading.owner")}</TableHead>
			</TableRow></TableHeader>
			<TableBody>{page.items.map((order) => <OrderRows key={orderKey(order)} order={order} names={names} units={account.market?.quantity_units}
				open={opened.has(orderKey(order))} onToggle={() => toggle(orderKey(order))} />)}</TableBody>
		</Table>}
	</section>
}

function isLocallyExpired(item: Activity, account: Account): boolean {
	return account.venue.toUpperCase() === "DYDX" && account.mode === "demo" && item.payload.state === "rejected"
		&& item.payload.reason === "client_inferred_gtb_expired_no_fills"
}

function activityText(item: Activity, names: Names, account: Account): string {
	const payload = item.payload
	switch (item.type) {
		case "instance.state_changed": {
			const instance = payload as unknown as Instance
			const reason = reasonLabel(instance.actual)
			return tr("trading.activity.instance", { name: names(instance.instance_id), state: stateLabel(instance.actual.state) }) + (reason ? ` · ${reason}` : "")
		}
		case "instance.risk_changed":
			return riskActivityText(payload, names(String(payload.instance_id)))
		case "strategy.order_blocked":
			return blockedOrderText(payload, names(String(payload.instance_id)))
		case "fill.recorded":
			return tr("trading.activity.fill", { side: sideLabel(String(payload.side)), quantity: quantity(String(payload.quantity), account.market?.quantity_units?.[String(payload.instrument_id)]),
				market: marketName(String(payload.instrument_id)), price: price(String(payload.price)) })
		case "intent.changed": {
			const locallyExpired = isLocallyExpired(item, account)
			const state = locallyExpired ? tr("trading.intents.clientInferredExpiryNoFills") : tr(`trading.intents.${String(payload.state)}`, { defaultValue: String(payload.state) })
			const text = tr("trading.activity.order", { state,
				side: sideLabel(String(payload.side ?? "")), quantity: quantity(String(payload.quantity ?? ""), account.market?.quantity_units?.[String(payload.instrument_id ?? "")]), market: marketName(String(payload.instrument_id ?? "")) })
			// Why it was refused: a risk or platform reason code, or the exchange's own words. A cancellation
			// carries a reason only when the platform concluded it (the exchange no longer had the order).
			return !locallyExpired && ["rejected", "cancelled"].includes(String(payload.state)) && typeof payload.reason === "string" && payload.reason
				? `${text} · ${reasonText(payload.reason)}` : text
		}
		case "command.state_changed": {
			const command = payload as unknown as Command
			const state = tr(`trading.commandStates.${command.state}`, { defaultValue: command.state })
			const instrument = command.progress?.instrument_id
			const text = command.name === "exposure.flatten" && typeof instrument === "string"
				? tr("trading.activity.flatten", { market: marketName(instrument), state })
				: tr("trading.activity.command", { command: tr(`trading.commands.${command.name.replace(/\./g, "_")}`, { defaultValue: command.name }), state })
			return command.reason ? `${text} · ${reasonText(command.reason)}` : text
		}
		case "reconcile.completed": {
			if (payload.healthy) return tr("trading.activity.reconcileHealthy")
			const problem = reconcileProblemText(payload.problem as ReconcileProblem | undefined)
			return tr("trading.activity.reconcileUnhealthy") + (problem ? ` · ${problem}` : "")
		}
		case "reconcile.check":
			return checkText(payload)
		case "reconcile.discrepancy":
			return discrepancyText(payload)
		default:
			return tr(`trading.activity.${item.type.replace(/\./g, "_")}`, { defaultValue: item.type })
	}
}

function checkText(payload: Record<string, unknown>): string {
	const market = marketName(String(payload.instrument_id ?? ""))
	const venue = String(payload.venue_qty ?? "0"), recorded = String(payload.recorded_qty ?? "0")
	const values = { market, venue: amount(venue), expected: amount(String(payload.expected_qty ?? "0")) }
	const flat = Number(venue) === 0, held = Number(recorded) !== 0
	if (payload.result === "pending") {
		if (payload.explained) return tr(held ? "trading.activity.check.closing" : "trading.activity.check.ordersCleared", values)
		return tr(flat ? "trading.activity.check.emptyReport" : "trading.activity.check.otherReport", values)
	}
	return tr(!flat ? "trading.activity.check.matched" : held ? "trading.activity.check.closed" : "trading.activity.check.empty", values)
}

/** Kinds a venue view settles: the pending check before them is answered. */
const settlingKinds = new Set(["position_closed_outside_platform", "position_changed_outside_platform"])

function discrepancyText(payload: Record<string, unknown>): string {
	const kind = String(payload.kind ?? "")
	const values = { market: marketName(String(payload.instrument_id ?? "")), venue: amount(String(payload.venue_qty ?? "0")),
		expected: amount(String(payload.expected_qty ?? "0")),
		from: tr(`trading.intents.${String(payload.from)}`, { defaultValue: String(payload.from) }),
		to: tr(`trading.intents.${String(payload.to)}`, { defaultValue: String(payload.to) }) }
	return tr(`trading.activity.discrepancies.${kind}`, { ...values, defaultValue: tr("trading.activity.discrepancy", values) })
}

/** How a line reads: a problem to look at, something to notice, an ordinary event, or routine housekeeping. */
type Tone = "error" | "warning" | "normal" | "routine"
const toneClass: Record<Tone, string> = { error: "text-negative", warning: "text-warning", normal: "", routine: "text-muted-foreground" }

function activityTone(item: Activity, account: Account): Tone {
	const payload = item.payload
	switch (item.type) {
		case "instance.state_changed":
			return (payload as unknown as Instance).actual?.state === "failed" ? "error" : "normal"
		case "instance.risk_changed":
			return payload.mode === "normal" ? "normal" : "warning"
		case "strategy.order_blocked":
			return "warning"
		case "intent.changed":
			if (isLocallyExpired(item, account)) return "normal"
			return ["rejected", "unresolved"].includes(String(payload.state)) ? "error" : "normal"
		case "reconcile.completed":
			return payload.healthy ? "normal" : "error"
		case "command.state_changed":
			return ["failed", "rejected"].includes(String(payload.state)) ? "error" : "normal"
		case "contract_violation":
			return "error"
		case "reconcile.check":
			// Our own close waiting for its second look is routine; a view our fills do not explain is worth noticing.
			return payload.result !== "pending" ? "normal" : payload.explained ? "routine" : "warning"
		case "reconcile.discrepancy":
		case "stop_policy_suppressed":
			return "warning"
		default:
			return "normal"
	}
}

function answeredChecks(activity: Activity[]): Set<number> {
	const answered = new Set<string>()
	const seqs = new Set<number>()
	for (const item of activity) {
		const instrument = String(item.payload.instrument_id ?? "")
		if (item.type === "reconcile.check" && item.payload.result === "pending") {
			if (answered.delete(instrument)) seqs.add(item.seq)
		} else if (item.type === "reconcile.check" || (item.type === "reconcile.discrepancy" && settlingKinds.has(String(item.payload.kind)))) {
			answered.add(instrument)
		}
	}
	return seqs
}

function meaningful(activity: Activity[]): Activity[] {
	const last = new Map<string, string>()
	const kept: Activity[] = []
	const answered = answeredChecks(activity)
	for (const item of [...activity].reverse()) {  // oldest first
		if (answered.has(item.seq)) continue
		if (item.type === "intent.changed" && !["accepted", "rejected", "cancelled", "expired", "unresolved"].includes(String(item.payload.state))) continue
		// Absence checks only update the orders table; they are not an order outcome.
		if (item.type === "intent.changed" && item.payload.absence_check === true) continue
		// Commands on an instance show as its state; a line is worth it for a platform close
		// (its progress) and for any command that failed after it was accepted.
		if (item.type === "command.state_changed" && !(item.payload.name === "exposure.flatten" && item.payload.state !== "accepted")
			&& !["failed", "rejected"].includes(String(item.payload.state))) continue
		if (item.type === "instance.state_changed") {
			const instance = item.payload as unknown as Instance
			const signature = `${instance.actual?.state}|${instance.actual?.reason?.code ?? ""}|${(item.payload as { deleted?: boolean }).deleted ?? false}`
			if (last.get(instance.instance_id) === signature) continue
			last.set(instance.instance_id, signature)
		}
		kept.push(item)
	}
	return kept.reverse()
}

type ActivityLine = { key: number; ts: string; text: string; tone: Tone }

/** Exchange connection changes this close together are one step (a restart, an update, connecting). */
const engineRunMs = 2 * 60_000

function engineLine(run: Activity[]): ActivityLine {
	const states = run.map((item) => item.payload as unknown as StateObject)
	const path = states.map((item) => stateLabel(item.state)).filter((label, index, all) => index === 0 || label !== all[index - 1])
	const last = states[states.length - 1]
	// Waiting for an AlgoRover update is what the whole run was about: it leads the line instead.
	const upgrade = states.some((item) => item.reason?.code === "upgrade_pending")
	const reason = last.reason?.code === "upgrade_pending" ? "" : reasonLabel(last)
	return {
		key: run[run.length - 1].seq, ts: run[0].ts,
		text: (upgrade ? `${tr("trading.activity.upgrade")} · ` : "") + tr("trading.activity.engine", { state: path.join(" → ") })
			+ (reason ? ` · ${reason}` : ""),
		tone: last.state === "failed" ? "error" : last.state === "degraded" ? "warning" : "routine",
	}
}

function activityLines(activity: Activity[], names: Names, account: Account): ActivityLine[] {
	const lines: ActivityLine[] = []
	let run: Activity[] = []
	const flush = () => {
		if (run.length) lines.push(engineLine(run))
		run = []
	}
	for (const item of [...meaningful(activity)].reverse()) {  // oldest first
		if (item.type === "engine.state_changed") {
			const previous = run[run.length - 1]
			if (previous && Date.parse(item.ts) - Date.parse(previous.ts) > engineRunMs) flush()
			run.push(item)
			continue
		}
		flush()
		lines.push({ key: item.seq, ts: item.ts, text: activityText(item, names, account), tone: activityTone(item, account) })
	}
	flush()
	return lines.reverse()
}

const activityPageLines = 15

function ActivityList({ account, names, onLoadEarlier }: { account: Account; names: Names; onLoadEarlier: (key: string) => Promise<void> }) {
	const [count, setCount] = useState(activityPageLines)
	const [loading, setLoading] = useState(false)
	const lines = useMemo(() => activityLines(account.activity, names, account), [account.activity, account.venue, account.mode, names])
	const days: Array<[string, ActivityLine[]]> = []
	for (const line of lines.slice(0, count)) {
		const day = new Date(line.ts).toDateString()
		const current = days[days.length - 1]
		if (current?.[0] === day) current[1].push(line)
		else days.push([day, [line]])
	}
	const loadEarlier = async () => {
		setLoading(true)
		try {
			if (lines.length < count + activityPageLines && account.activityHasMore) await onLoadEarlier(account.key)
			setCount((value) => value + activityPageLines)
		} finally {
			setLoading(false)
		}
	}
	return <div className="runtime-table" aria-label={tr("live.activity")}>
		<div className="runtime-table-head"><h3>{tr("live.activity")}</h3></div>
		{account.activityFailed && <p role="status" className="mb-3 text-xs text-warning">{tr("trading.activityFailed")}</p>}
		{days.length ? <div className="grid gap-3">{days.map(([day, items]) => <section key={day} className="grid gap-1">
			<h4 className="text-xs font-medium text-muted-foreground">{dayLabel(items[0].ts)}</h4>
			<ul className="grid gap-1 text-sm">{items.map((line) =>
				<li key={line.key} className={toneClass[line.tone]}><span className="text-muted-foreground">{time(line.ts)}</span> {line.text}</li>)}</ul>
		</section>)}</div>
			: !account.activityFailed && <p>{tr("trading.noActivity")}</p>}
		{(lines.length > count || account.activityHasMore) && <Button size="sm" variant="ghost" className="mt-2" disabled={loading}
			onClick={() => void loadEarlier()}>{loading ? tr("common.loading") : tr("trading.loadEarlierActivity")}</Button>}
	</div>
}

type DataTab = "positions" | "orders" | "balances" | "fills" | "activity"

function AccountSection({ account, names, packageMissing, busy, focus, failure, onRetry, onRun, onLoadEarlier, onNavigate }: { account: Account; names: Names; busy: string;
	packageMissing?: (instance: Instance) => boolean
	focus: LiveTarget | null; failure: unknown; onRetry: () => Promise<void>
	onRun: (account: Account, action: TradingAction) => void; onLoadEarlier: (key: string) => Promise<void>; onNavigate: (route: DashboardRoute, credentials?: CredentialTarget) => void }) {
	const [logsOpen, setLogsOpen] = useState(false)
	const instances = Object.values(account.instances)
	const unattributed = Object.values(account.exposures).filter((item) => item.state === "unattributed")
	const intents = Object.values(account.intents)
	const run = (action: TradingAction) => onRun(account, action)
	const engineNeedsAttention = !quietEngineStates.has(account.engine.state)
	const notice = account.market?.reconcile && (!account.market.reconcile.healthy || account.market.reconcile.stale)
	const reconcile = <ReconcileStatus status={account.market?.reconcile} venue={account.venue} mode={account.mode} onOpenLogs={() => setLogsOpen(true)} />
	// Strategies that run or need the user first; stopped ones are one click away instead of in between.
	const current = instances.filter((instance) => instance.actual.state !== "stopped")
	const stopped = instances.filter((instance) => instance.actual.state === "stopped")
	const isFocused = (instance: Instance) => instance.instance_id === focus?.instanceId
	// Each account remembers its group and data tab across sections and reloads; a link to an instance still picks its group.
	const [group, setGroup] = useRemembered<"current" | "stopped">(`live.account.${account.key}.group`,
		!current.length && stopped.length > 0 ? "stopped" : "current", oneOf("current", "stopped"),
		focus?.instanceId ? (stopped.some(isFocused) ? "stopped" : "current") : undefined)
	// A request that arrives while this account is shown (a conversation's link) can name either group.
	// Only a new request moves the group; an instance stopping later does not.
	const focusState = focus?.instanceId ? account.instances[focus.instanceId]?.actual.state : undefined
	const focusStateRef = useRef(focusState)
	focusStateRef.current = focusState
	useEffect(() => {
		if (focus?.instanceId) setGroup(focusStateRef.current === "stopped" ? "stopped" : "current")
	}, [focus, setGroup])
	const shownGroup = group === "stopped" && stopped.length ? "stopped" : current.length ? "current" : "stopped"
	const shown = shownGroup === "current" ? current : stopped
	const [tab, setTab] = useRemembered<DataTab>(`live.account.${account.key}.tab`, "positions",
		oneOf("positions", "orders", "balances", "fills", "activity"))
	const positions = account.market?.positions ?? []
	const readonlySnapshot = account.market?.readonly_snapshot
	const unverified = unverifiedDydxSnapshot(account)
	// The read-only account response does not include active orders; the list only shows orders recorded locally.
	const ordersUnverified = account.venue.toUpperCase() === "DYDX" && account.mode === "demo"
		&& (!account.market || !!account.market.readonly || unverified)
	const idle = !unverified && instances.length === 0 && positions.length === 0 && intents.length === 0 && unattributed.length === 0
	return <section className="grid grid-cols-[minmax(0,1fr)] gap-3" aria-label={`${account.venue} ${account.mode}`}>
		<header className="flex flex-wrap items-center gap-3">
			<h3 className="text-base font-semibold">{account.venue} · {modeLabel(account.mode)}</h3>
			<span className={`live-mode-tag ${account.mode}`}>{modeLabel(account.mode)}</span>
			{!notice && reconcile}
			{engineNeedsAttention && <>
				<StateBadge object={account.engine} />
				{reasonLabel(account.engine) && <span className="text-sm text-text-secondary">{reasonLabel(account.engine)}</span>}
				<Actions actions={account.engine.actions} busy={busy} scope={account.key} onRun={run} />
			</>}
		</header>
		{notice && reconcile}
		{readonlySnapshot?.state === "loading" && <p role="status">{tr("live.dydxReadonlyLoading")}</p>}
		{readonlySnapshot?.state === "failed" && <p role="alert" className="runtime-warning">
			{tr("live.dydxReadonlyFailed")}
			{readonlySnapshot.problem.code !== "readonly_query_failed" && ` · ${reconcileProblemCause(readonlySnapshot.problem)}`}
			{" · "}<code>{readonlySnapshot.problem.code}</code>
			{readonlySnapshot.problem.diagnostic_ref && ` · ${tr("trading.reconcile.reference", { ref: readonlySnapshot.problem.diagnostic_ref })}`}
		</p>}
		{unverified && <p role="alert" className="runtime-warning">{tr("live.dydxSnapshotUnverified")}</p>}
		{account.market?.readonly && <p role="status" className="runtime-warning">
			{tr("live.dydxReadonlySnapshot")} {account.market.account.read_at && tr("live.accountUpdated", { time: dateTime(account.market.account.read_at) })} {account.market.readonly.response_age_seconds === null && tr("live.dydxReadonlyUnknownAge")}
		</p>}
		{failure !== undefined && <RetryState stale error={failure} onRetry={onRetry} />}
		{logsOpen && <LogsDialog open onClose={() => setLogsOpen(false)} venue={account.venue} mode={account.mode}
			name={`${account.venue} · ${modeLabel(account.mode)}`} />}
		{idle ? <div className="live-idle" data-testid="idle-account">
			<Empty art="wait" label={tr("trading.idleAccount.title")}
				detail={tr(ordersUnverified ? "trading.idleAccount.readonlyHint" : "trading.idleAccount.hint", { account: `${account.venue} ${modeLabel(account.mode)}` })}>
				<Button size="sm" onClick={() => onNavigate("strategies")}>{tr("trading.idleAccount.deploy")}</Button>
				<Button size="sm" variant="outline" onClick={() => onNavigate("credentials", { venue: account.venue, mode: account.mode })}>{tr("trading.idleAccount.credentials")}</Button>
			</Empty>
		</div> : <>
			{current.length > 0 && stopped.length > 0 && <div className="live-groups" role="group" aria-label={tr("trading.groups.label")}>
				<button type="button" aria-pressed={shownGroup === "current"} onClick={() => setGroup("current")}>
					{tr("trading.groups.current")} <span>{current.length}</span></button>
				<button type="button" aria-pressed={shownGroup === "stopped"} onClick={() => setGroup("stopped")}>
					{tr("trading.groups.stopped")} <span>{stopped.length}</span></button>
			</div>}
			{instances.length === 0
				? <p className="runtime-empty">{tr("trading.noInstances")}</p>
				: <div className="grid gap-3 md:grid-cols-2">{shown.map((instance) =>
					<InstanceCard key={instance.instance_id} instance={instance} account={account} name={names(instance.instance_id)} names={names} busy={busy}
						packageMissing={packageMissing?.(instance) ?? false}
						focus={isFocused(instance) ? focus : null} onRun={run} />)}</div>}
		</>}
		{[
			{ rows: unattributed.filter((exposure: Exposure) => exposure.detail?.ownership === "unproven"), title: "trading.unprovenTitle", hint: "trading.unprovenHint" },
			{ rows: unattributed.filter((exposure: Exposure) => exposure.detail?.ownership !== "unproven"), title: "trading.unattributedTitle", hint: "trading.unattributedHint" },
		].filter((group) => group.rows.length > 0).map((group) => <Card key={group.title} className="gap-0" aria-label={tr("trading.exposures")}>
			<div className="card-head"><div><h2>{tr(group.title)}</h2><p>{tr(group.hint)}</p></div></div>
			<Table><TableBody>{group.rows.map((exposure: Exposure) => <TableRow key={exposure.instrument_id}>
				<TableCell>{marketName(exposure.instrument_id)}</TableCell><TableCell>{amount(exposure.position_qty)}</TableCell>
				<TableCell><Actions actions={exposure.actions} busy={busy} scope={account.key} onRun={run} /></TableCell>
			</TableRow>)}</TableBody></Table>
		</Card>)}
		{/* The account's data, one table at a time instead of five stacked ones. */}
		<Card className="gap-0"><Tabs value={tab} onValueChange={(value) => setTab(value as DataTab)} className="live-data-tabs gap-0">
			<TabsList variant="line" className="live-data-tablist" aria-label={tr("trading.dataTabs")}>
				<TabsTrigger value="positions">{tr("live.positions")}<span>{unverified ? "—" : positions.length}</span></TabsTrigger>
				<TabsTrigger value="orders">{tr("live.orders")}<span>{ordersUnverified ? "—" : intents.length}</span></TabsTrigger>
				<TabsTrigger value="balances">{tr("live.accounts")}</TabsTrigger>
				<TabsTrigger value="fills">{tr("live.recentFills")}</TabsTrigger>
				<TabsTrigger value="activity">{tr("live.activity")}</TabsTrigger>
			</TabsList>
			<div className="runtime-data">
				<TabsContent value="positions"><PositionsTable market={account.market} names={names} unverified={unverified} /></TabsContent>
				<TabsContent value="orders"><OrdersTable intents={intents} names={names} unverified={ordersUnverified} units={account.market?.quantity_units} /></TabsContent>
				<TabsContent value="balances"><BalancesTable market={account.market} unverified={unverified} /></TabsContent>
				<TabsContent value="fills"><FillsTable account={account} names={names} /></TabsContent>
				<TabsContent value="activity"><ActivityList account={account} names={names} onLoadEarlier={onLoadEarlier} /></TabsContent>
			</div>
		</Tabs></Card>
	</section>
}

function RetryState({ error, stale = false, onRetry, onOpenLogs }: { error: unknown; stale?: boolean; onRetry: () => Promise<void>; onOpenLogs?: () => void }) {
	const [retrying, setRetrying] = useState(false)
	const retry = async () => {
		setRetrying(true)
		try {
			await onRetry()
		} catch {
			// The failure is kept with the account and shown here again.
		} finally {
			setRetrying(false)
		}
	}
	// The Host reports a read that timed out as trading_service_unavailable, whose text says the service is not
	// running; here the service answered for the account list, so say that this account did not answer.
	const message = error instanceof OperationError && error.code === "trading_service_unavailable"
		? tr("trading.accountNoAnswer") : errorMessage(error, tr("trading.loadFailed"))
	return <Card role="alert" className="grid gap-2 p-4">
		<p className="text-sm">{message}</p>
		<p className="text-sm text-text-secondary">{tr(stale ? "trading.accountStale" : "trading.accountUnreadableHint")}</p>
		<div className="flex flex-wrap gap-2">
			<Button size="sm" disabled={retrying} onClick={() => void retry()}>{retrying ? tr("common.loading") : tr("trading.retryState")}</Button>
			{onOpenLogs && <Button size="sm" variant="ghost" onClick={onOpenLogs}>{tr("trading.logs.button")}</Button>}
		</div>
	</Card>
}

function UnreadableAccount({ engine, error, onRetry }: { engine: Engine; error: unknown; onRetry: () => Promise<void> }) {
	const [logsOpen, setLogsOpen] = useState(false)
	return <section className="grid grid-cols-[minmax(0,1fr)] gap-3" aria-label={`${engine.venue} ${engine.mode}`}>
		<header className="flex flex-wrap items-center gap-3">
			<h3 className="text-base font-semibold">{engine.venue} · {modeLabel(engine.mode)}</h3>
			<Badge variant="destructive">{tr("trading.accountUnreadable")}</Badge>
		</header>
		<RetryState error={error} onRetry={onRetry} onOpenLogs={() => setLogsOpen(true)} />
		{logsOpen && <LogsDialog open onClose={() => setLogsOpen(false)} venue={engine.venue} mode={engine.mode}
			name={`${engine.venue} · ${modeLabel(engine.mode)}`} />}
	</section>
}

function EngineProcessAlerts({ engines, busy, onRun, cardRef }: { engines: Engine[]; busy: string; onRun: (engine: Engine, action: TradingAction) => void
	cardRef?: Ref<HTMLDivElement> }) {
	const troubled = engines.filter((engine) => troubledProcesses.has(engine.process))
	if (!troubled.length) return null
	return <Card ref={cardRef} role="region" className="grid gap-2 p-4" aria-label={tr("trading.engineProcesses")}>
		{troubled.map((engine) => <div key={engine.trading_account_key} className="flex flex-wrap items-center gap-3">
			<b>{engine.venue} · {modeLabel(engine.mode)}</b>
			<Badge variant="destructive">{tr(`trading.process.${engine.process}`, { defaultValue: engine.process })}</Badge>
			<Actions actions={engine.actions} busy={busy} scope={engine.trading_account_key} onRun={(action) => onRun(engine, action)} />
		</div>)}
	</Card>
}

function DegradedReasons({ service, onShowEngine }: { service: ServiceStatus; onShowEngine: () => void }) {
	const reasons = service.state === "degraded" ? service.degraded_reasons ?? [] : []
	if (!reasons.length) return null
	return <span data-testid="degraded-reasons"> ({reasons.map((reason, index) => {
		const engine = service.engines.find((item) => item.trading_account_key === reason.trading_account_key)
		const text = tr(`trading.degradedReasons.${reason.code}`, { defaultValue: reason.code,
			account: engine ? `${engine.venue} ${modeLabel(engine.mode)}` : "" })
		return <Fragment key={`${reason.code}:${reason.trading_account_key ?? ""}`}>{index > 0 && "; "}
			{engine ? <button type="button" className="underline" onClick={onShowEngine}>{text}</button> : text}</Fragment>
	})})</span>
}

function conflictMessage(error: unknown, action: TradingAction, instance: Instance | undefined, names: Names): string | null {
	if (!(error instanceof OperationError)) return null
	const parameters = error.failure?.parameters as Record<string, unknown> | undefined
	// The engine refused a resume (or retry) because the account's slot is taken, e.g. the button was not refreshed yet.
	if (error.code === "instance_limit_reached" && action.operation === "trading.instance.resume")
		return blockedText({ code: error.code, parameters: parameters ?? {} }, names)
	const actual = typeof parameters?.actual === "string" ? parameters.actual : instance?.actual.state
	if (error.code === "instance_state_conflict" && action.operation === "trading.instance.resume" && stoppingStates.has(actual ?? ""))
		return tr("trading.conflicts.resumeWhileStopping")
	if (error.code === "exposure_conflict" && action.operation === "trading.instance.delete")
		return tr("trading.conflicts.deleteWithExposure")
	// The installed package is gone (the strategy was deleted or uninstalled after it stopped).
	if (error.code === "strategy_not_installed" && action.operation === "trading.instance.resume")
		return tr("trading.conflicts.resumeDeleted")
	return null
}

export function TradingPage({ accountRef, onNavigate, strategies = [], strategiesLoaded = false, onRefreshStrategies, focus = null, onFocusHandled }: { accountRef: string | null
	onNavigate: (route: DashboardRoute, credentials?: CredentialTarget) => void; strategies?: Strategy[]
	/** ``strategies`` is the installed list as last read (not a list still loading or never read). */
	strategiesLoaded?: boolean
	/** Reads the installed list again: asked once before an instance is said to be of a deleted strategy. */
	onRefreshStrategies?: () => void
	/** What to open on: a deployment, or a conversation's link, which can arrive while the page is open. */
	focus?: LiveTarget | null; onFocusHandled?: () => void }) {
	const { state, error, reload, loadAccount, loadEarlierActivity, runAction, setFocus } = useTrading(accountRef)
	const [togglingSleep, setTogglingSleep] = useState(false)
	const { toast } = useToast()
	const [busy, setBusy] = useState("")
	const [failures, setFailures] = useState<Failure[]>([])
	const accounts = useMemo(() => Object.values(state.accounts).sort(byAccountOrder), [state.accounts])
	const service = state.service
	// Accounts the service lists whose state could not be read; crash-looping or unresponsive engines
	// are shown by EngineProcessAlerts with their own recovery actions.
	const unreadable = (service?.engines ?? []).filter((engine) => !state.accounts[engine.trading_account_key]
		&& state.failures[engine.trading_account_key] !== undefined && !troubledProcesses.has(engine.process))
	const instances = useMemo(() => accounts.flatMap((account) => Object.values(account.instances)), [accounts])
	const runningCount = instances.filter((instance) => instance.actual.state === "running").length
	// One card per account (read or not); the page shows the selected one, problems elsewhere stay visible.
	const tiles = useMemo<AccountTile[]>(() => [
		...accounts.map((account) => ({ key: account.key, venue: account.venue, mode: account.mode, account,
			status: accountStatus(account, state.failures[account.key] !== undefined) })),
		...unreadable.map((engine) => ({ key: engine.trading_account_key, venue: engine.venue, mode: engine.mode, account: null,
			status: accountStatus(null, true) })),
	], [accounts, unreadable, state.failures])
	const [chosen, setChosen] = useState<string | null>(readSelected)
	// The account this visit was opened on outranks the remembered one until the user picks an account.
	const [target, setTarget] = useState<LiveTarget | null>(focus)
	useEffect(() => {
		if (!focus) return
		setTarget(focus)
		onFocusHandled?.()
	}, [focus, onFocusHandled])
	const targetTile = target ? tiles.find((tile) => isAccount(tile, target)) : undefined
	const targetKey = targetTile?.key
	useEffect(() => { if (targetKey) writeSelected(targetKey) }, [targetKey])
	// Listed but not read yet: wait rather than flash another account. A read that failed, or a troubled
	// engine, has its own display; an account not listed yet may never come, so the page stays usable.
	const targetEngine = target && !targetTile ? service?.engines.find((engine) => isAccount(engine, target)) : undefined
	const waitingForTarget = targetEngine !== undefined && state.failures[targetEngine.trading_account_key] === undefined
		&& !troubledProcesses.has(targetEngine.process)
	const selected = waitingForTarget ? undefined : targetTile ?? tiles.find((tile) => tile.key === chosen) ?? defaultTile(tiles)
	const attentionCount = tiles.filter((tile) => tile.status === "attention").length
	const workingCount = tiles.filter((tile) => tile.status === "working").length
	const select = (tile: AccountTile) => { setTarget(null); setChosen(tile.key); writeSelected(tile.key) }
	// The account on screen refreshes its prices every 3 s, the others every 15 s (useTrading).
	const selectedKey = selected?.key ?? null
	useEffect(() => { setFocus(selectedKey) }, [selectedKey, setFocus])
	const memory = memoryWarning(service)
	// A redeem-code renewal reaches running strategies when the Host pushes fresh entitlements; ask for that
	// when an account is shown instead of waiting for the Host's own refresh. Best effort, no UI; the
	// delay skips accounts only passed through while the page loads.
	const selectedVenue = selected?.venue
	const selectedMode = selected?.mode
	useEffect(() => {
		if (!selectedVenue || !selectedMode) return
		const timer = window.setTimeout(() => void callOperation("trading.entitlement.refresh",
			{ venue: selectedVenue, mode: selectedMode }).catch(() => undefined), ENTITLEMENT_REFRESH_DELAY_MS)
		return () => window.clearTimeout(timer)
	}, [selectedVenue, selectedMode])
	// Instances are named like the strategy list names the installed package (display name).
	const names = useMemo<Names>(() => {
		const bySlug = new Map(strategies.filter((item) => item.marketplace?.slug).map((item) => [item.marketplace?.slug as string, item.display_name || item.name]))
		// Only a custom strategy's current revision is listed; an instance of an older one is
		// named after it ("Netting DCA · ATR scaling r1").
		const customNames = new Map(strategies.filter((item) => item.custom).map((item) =>
			[item.custom?.id as string, (item.display_name || item.name).replace(/ r\d+$/, "")]))
		const strategyName = (slug: string) => {
			const custom = /^custom-([a-z0-9]{6})-r(\d+)$/.exec(slug)
			const customName = custom ? customNames.get(custom[1]) : undefined
			return bySlug.get(slug) ?? (customName ? `${customName} r${custom?.[2]}` : slug)
		}
		// Two instances of one strategy version on one account read the same everywhere (card, slot hint,
		// activity, owner columns): each then carries its short code, the tag its log lines have.
		const byInstance = new Map<string, string>()
		for (const account of accounts) {
			const rows = Object.values(account.instances).map((instance) => ({ instance, name: strategyName(instance.strategy.slug) }))
			const count = new Map<string, number>()
			for (const row of rows) count.set(row.name, (count.get(row.name) ?? 0) + 1)
			for (const { instance, name } of rows)
				byInstance.set(instance.instance_id, (count.get(name) ?? 0) > 1 && instance.short_code ? `${name} #${instance.short_code}` : name)
		}
		return (instanceId) => instanceId ? byInstance.get(instanceId) ?? tr("trading.deletedStrategy") : tr("trading.platform")
	}, [accounts, strategies])
	// Strategies of instances that the installed list does not hold: deleted or uninstalled after they
	// stopped. The list may predate an install made in a conversation, so it is read once more first.
	const absentSlugs = useMemo(() => {
		if (!strategiesLoaded) return []
		const slugs = new Set(strategies.map((item) => item.marketplace?.slug).filter(Boolean))
		const directories = new Set(strategies.map((item) => item.name))
		const customIds = new Set(strategies.map((item) => item.custom?.id).filter(Boolean))
		const installed = (slug: string) => slugs.has(slug) || directories.has(slug.replace(/-/g, "_"))
			|| customIds.has(/^custom-([a-z0-9]{6})-r\d+$/.exec(slug)?.[1])
		return [...new Set(instances.map((instance) => instance.strategy.slug))].filter((slug) => !installed(slug)).sort()
	}, [instances, strategies, strategiesLoaded])
	const absentKey = absentSlugs.join(",")
	const [recheckedKey, setRecheckedKey] = useState("")
	useEffect(() => {
		if (!absentKey || absentKey === recheckedKey) return
		setRecheckedKey(absentKey)
		onRefreshStrategies?.()
	}, [absentKey, recheckedKey, onRefreshStrategies])
	const packageMissing = useCallback((instance: Instance) => absentKey === recheckedKey
		&& absentSlugs.includes(instance.strategy.slug) && ["stopped", "failed"].includes(instance.actual.state),
	[absentKey, recheckedKey, absentSlugs])

	const failuresRef = useRef<HTMLDivElement>(null)
	const enginesRef = useRef<HTMLDivElement>(null)
	const loadFailures = async (): Promise<Failure[]> => {
		const value = await callOperation<{ failures?: Failure[] }>("diagnostics.failure.list", { since_hours: 72, limit: 20 })
			.catch(() => ({ failures: [] }))
		// The diagnostics owner marks trading failures by source (trading_engine, trading_instance).
		const trading = (value.failures ?? []).filter((item) => String(item.source ?? "").startsWith("trading_")).slice(0, 5)
		setFailures(trading)
		return trading
	}
	const showFailures = async () => {
		if ((await loadFailures()).length) failuresRef.current?.scrollIntoView({ block: "start", behavior: "smooth" })
		else toast({ description: tr("trading.noFailures") })
	}
	useEffect(() => { if (accountRef) void loadFailures() }, [accountRef])

	const onRun = async (account: Pick<Account, "venue" | "mode"> & { key?: string; trading_account_key?: string }, action: TradingAction) => {
		if (navigationOperations.has(action.operation)) {
			if (action.operation === "credentials.list") onNavigate("credentials", { venue: account.venue, mode: account.mode })
			else if (action.operation === "trading.instance.prepare") onNavigate("strategies")
			else if (action.operation === "trading.service.status") void reload()
			else await showFailures()
			return
		}
		setBusy(actionKey(action, account.key ?? account.trading_account_key ?? ""))
		if (action.operation === "credentials.test") {
			// The account's saved API key: the answer is the result, not a trading state change.
			try {
				const check = await callOperation<CredentialCheck>("credentials.test", { venue: account.venue, mode: account.mode })
				toast({ title: credentialCheckSummary(check, account.venue),
					description: [credentialCheckHint(check, account.venue), credentialCheckScope(check), ...credentialCheckWarnings(check, account.venue)].filter(Boolean).join(" "),
					variant: check.result === "ok" || check.result === "partial" ? undefined : "destructive" })
			} catch (error) {
				toast({ description: errorMessage(error, tr("credentials.check.failed")), variant: "destructive" })
			} finally {
				setBusy("")
			}
			return
		}
		const instanceId = typeof action.arguments.instance_id === "string" ? action.arguments.instance_id : null
		const instance = instanceId ? instances.find((item) => item.instance_id === instanceId) : undefined
		try {
			await runAction(account, action, { name: names(instanceId), venue: account.venue, mode: account.mode,
				state: instance?.actual.state ?? "", action: action.action })
		} catch (error) {
			if (!(error instanceof OperationCancelled))
				toast({ description: conflictMessage(error, action, instance, names) ?? errorMessage(error, tr("trading.actionFailed")), variant: "destructive" })
		} finally {
			setBusy("")
		}
	}

	const startService = async () => {
		setBusy("start_service")
		try {
			await runAction({ venue: "", mode: "" }, { action: "start_service", operation: "trading.service.start", arguments: {}, requires_confirmation: true, danger: "normal" })
			await reload()
		} catch (error) {
			if (!(error instanceof OperationCancelled)) toast({ description: errorMessage(error, tr("trading.actionFailed")), variant: "destructive" })
		} finally {
			setBusy("")
		}
	}

	const togglePreventSleep = async () => {
		if (!service?.settings || togglingSleep) return
		setTogglingSleep(true)
		try {
			await callOperation("trading.settings.set", { prevent_sleep: !service.settings.prevent_sleep, idempotency_key: `settings-${Date.now()}` })
			await reload()
		} catch (error) {
			if (!(error instanceof OperationCancelled)) toast({ description: errorMessage(error, tr("trading.actionFailed")), variant: "destructive" })
		} finally {
			setTogglingSleep(false)
		}
	}

	return <section className="live-page">
		<div className="live-intro">
			<div><p className="eyebrow">{tr("live.eyebrow")}</p><h2>{tr("live.title")}</h2><p>{tr("trading.intro")}</p></div>
			<div className="live-intro-status">
				<span className="live-count"><i />{tr("live.running", { count: runningCount })}</span>
				{attentionCount > 0 && <span className="live-count attention"><i />{tr("trading.switcher.attentionCount", { count: attentionCount })}</span>}
				{workingCount > 0 && <span className="live-count working"><i />{tr("trading.switcher.workingCount", { count: workingCount })}</span>}
			</div>
		</div>
		{!state.loaded && <Card className="gap-0"><div className="runtime-empty">{tr("common.loading")}</div></Card>}
		{state.loaded && !state.unavailable && !service && error != null && <Card role="alert" className="p-4">
			<Empty art="error" label={errorMessage(error, tr("trading.loadFailed"))} /></Card>}
		{state.loaded && state.unavailable && <Card role="alert" className="flex flex-wrap items-center gap-3 p-4" aria-label={tr("trading.service")}>
			<b>{tr("trading.serviceDown")}</b>
			<Button size="sm" disabled={busy !== ""} onClick={() => void startService()}>
				{busy === "start_service" ? tr("common.loading") : tr("trading.startService")}
			</Button>
		</Card>}
		{memory && <div role="status" className="live-attention working" data-testid="memory-low">
			<i aria-hidden="true" /><span>{tr("trading.memoryLow", memory)}</span>
		</div>}
		{service && <EngineProcessAlerts cardRef={enginesRef} engines={service.engines} busy={busy} onRun={(engine, action) => void onRun(engine, action)} />}
		{waitingForTarget && <Card className="gap-0"><div className="runtime-empty">{tr("common.loading")}</div></Card>}
		{state.loaded && service && accounts.length === 0 && unreadable.length === 0 && !waitingForTarget
			&& !service.engines.some((engine) => troubledProcesses.has(engine.process))
			&& <Card className="gap-0"><Empty art="wait" label={tr("trading.empty")} /></Card>}
		{selected && <AttentionBanner tiles={tiles} selected={selected} onSelect={select} />}
		{selected && <AccountSwitcher tiles={tiles} selected={selected} onSelect={select} />}
		{selected && (selected.account
			? <AccountSection key={selected.key} account={selected.account} names={names} packageMissing={packageMissing} busy={busy} focus={target} onRun={(target, action) => void onRun(target, action)}
				failure={state.failures[selected.key]} onRetry={() => loadAccount(selected.venue, selected.mode)}
				onLoadEarlier={loadEarlierActivity} onNavigate={onNavigate} />
			: unreadable.filter((engine) => engine.trading_account_key === selected.key).map((engine) =>
				<UnreadableAccount key={engine.trading_account_key} engine={engine}
					error={state.failures[engine.trading_account_key]} onRetry={() => loadAccount(engine.venue, engine.mode)} />))}
		{failures.length > 0 && <Card ref={failuresRef} className="gap-0" aria-label={tr("live.recentFailures")}>
			<div className="card-head"><div><h2>{tr("live.recentFailures")}</h2><p>{tr("trading.failuresHint")}</p></div></div>
			<ul className="grid gap-1 p-4 text-sm">{failures.map((item, index) =>
				<li key={item.reference ?? index}>{dateTime(item.occurred_at)} · {failureText(item)}
					{(item.diagnostic_id ?? item.reference) ? <code className="ml-2 text-xs text-muted-foreground">{item.diagnostic_id ?? item.reference}</code> : null}</li>)}</ul>
		</Card>}
		{service && <p className="text-xs leading-5 text-muted-foreground" aria-label={tr("trading.service")}>
			{tr("trading.service")}: {stateLabel(service.state)}
			<DegradedReasons service={service} onShowEngine={() => enginesRef.current?.scrollIntoView({ block: "start", behavior: "smooth" })} />
			{service.power?.inhibit && <> · {tr("trading.sleepPrevention")}: {tr(`trading.power.${service.power.inhibit}`, { defaultValue: service.power.inhibit })}</>}
			{service.settings && <> · <button type="button" className="underline disabled:opacity-50" disabled={togglingSleep} onClick={() => void togglePreventSleep()}>
				{service.settings.prevent_sleep ? tr("trading.disableSleepPrevention") : tr("trading.enableSleepPrevention")}</button></>}
			{" · "}<button type="button" className="underline" onClick={() => void reload()}>{tr("common.refresh")}</button>
		</p>}
	</section>
}
