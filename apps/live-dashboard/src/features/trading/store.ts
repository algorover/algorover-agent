/**
 * Trading state as the engines report it (docs/architecture/design/12 sections 2-3).
 *
 * The store only holds what snapshots and events carry: every event payload is the
 * complete object and replaces the entity with the same id. Nothing here derives a
 * state or decides which buttons exist -- those come from each object's `actions`.
 */

import type { QuantityUnit } from "@algorover/ui-kit"
import type { TradingEventMessage } from "../../api/events"
import type { CommandState, EngineState, ExposureState, InstanceActual, InstanceDesired, IntentState, RiskMode, ServiceState, StopPolicy } from "./protocolStates"

export type TradingAction = {
	action: string
	operation: string
	arguments: Record<string, unknown>
	requires_confirmation: boolean
	danger: string
	/** Set when the engine would refuse the action right now (protocol 1.4): shown disabled with this reason. */
	blocked?: { code: string; parameters: Record<string, unknown> } | null
}

/** ``S`` is the state's vocabulary (``protocolStates.ts``); a plain ``StateObject`` is one whose vocabulary the code does not care about. */
export type StateObject<S extends string = string> = {
	state: S
	reason: { code: string; parameters: Record<string, unknown> } | null
	since: string
	actions: TradingAction[]
}

export type Instance = {
	instance_id: string
	/** The tag of the instance's strategy id and order ids in the logs; absent from an older Runtime. */
	short_code?: string | null
	/** When the instance was deployed; absent from an older Runtime. */
	created_at?: string | null
	strategy: { slug: string; version: string }
	mode: string
	desired: { state: InstanceDesired; stop_policy?: StopPolicy | null }
	actual: StateObject<InstanceActual> & { recovery?: { mode: "automatic" | "manual"; exhausted: boolean } }
	risk: { mode: RiskMode; reasons: Array<{ code: string; scope?: string }>; restrictions?: Array<{ scope: string; mode: string }> }
	/** Markets and preset the instance was deployed with (its name on the page). */
	instruments?: string[]
	/** Markets the strategy reads and never trades (a package's multi-market declaration); absent without one. */
	signal_instruments?: string[]
	preset?: string | null
}

export type Exposure = StateObject<ExposureState> & {
	instrument_id: string
	instance_id: string | null
	position_qty: string
	open_orders: number
	detail: Record<string, unknown>
}

export type Fill = { trade_id: string; instrument_id: string; side: string; quantity: string; price: string; commission?: string | null;
	ts_event: string; instance_id?: string | null; order_type?: string | null; liquidity_side?: string | null
	/** Set on the fill that closed a position: that position's realized P&L, after fees. */
	realized_pnl?: string | null; realized_currency?: string | null }

/** One order of ``trading.fills.list`` with ``group: "order"`` (protocol 1.16): its fills (newest first) summed up. */
export type OrderFills = Omit<Fill, "trade_id" | "commission" | "price"> & {
	client_order_id?: string | null
	/** Average fill price. */
	price: string | null
	/** Fee totals, one per currency; null when a fill's fee is unknown. */
	commissions: string[] | null
	/** Set when one of its fills closed a position: that position's realized P&L, after fees. */
	realized_pnl?: string | null
	fills: Fill[]
}

/** An open position with its mark price and P&L (``trading.market.get``). */
export type MarketPosition = {
	instrument_id: string
	instance_id: string | null
	/** No instance could be proven to own it (the node holds it as an outside position and the journal's owner
	 * does not match): the page says the owner is unverified rather than naming the platform. */
	owner_unverified?: boolean
	side: string
	quantity: string
	avg_px_open: string | null
	mark_price: string | null
	unrealized_pnl: string | null
	/** When the mark was last received. Set even after it has gone stale. */
	mark_updated_at?: string | null
	/** The mark is missing or older than the runtime will present as the current price. */
	mark_stale?: boolean
	realized_pnl: string | null
	currency: string | null
	ts_opened: string | null
}

export type AccountBalance = { currency: string; total: string | null; free: string | null; margin_used: string | null;
	unrealized_pnl: string | null;
	/** Balance plus unrealized P&L as the exchange reports it (protocol 1.16); null where it reports none
	 * (cash accounts), absent from an older Runtime. */
	equity?: string | null; balance_kind?: string; account_scope?: string }

/** Money view of one trading account: positions, realized P&L per instance, balances. */
export type Market = {
	node_running: boolean
	updated_at: string | null
	positions: MarketPosition[]
	realized_pnl: Array<{ instance_id: string | null; currency: string; amount: string }>
	/** The same amounts per market (protocol 1.14); absent from an older Runtime. */
	realized_pnl_by_market?: Array<{ instance_id: string | null; instrument_id: string; currency: string; amount: string }>
	/** What a quantity of each instrument counts (protocol 1.20): coins, contracts of so many coins, or shares.
	 * Holds every instrument a node of the account has loaded; absent from an older Runtime. */
	quantity_units?: Record<string, QuantityUnit>
	account: { rows: AccountBalance[]; read_at: string | null; stale: boolean; preferred_currency?: string | null;
		/** dYdX demo only: the time of a past successful query; it does not mean the account or trading is ready now. */
		last_success_at?: string | null }
	readonly?: { source: string; response_age_seconds: number | null; indexer_height: number }
	/** While dYdX demo has not finished trading reconciliation, the read-only query state is reported separately. */
	readonly_snapshot?: { state: "loading" | "available" } | { state: "failed"; problem: ReconcileProblem }
	/** The trading reconciliation result; may be marked pending while there is no result yet, and is null when no reconciliation is currently needed. */
	reconcile: { at: string; healthy: boolean; stale: boolean; last_success_at?: string | null; pending?: boolean; problem?: ReconcileProblem } | null
}

/** Why a reconciliation was unhealthy (protocol 1.8): the failed step, its class, the exchange's
 * code, a safe detail and the reference of the matching engine log line. */
export type ReconcileProblem = {
	step: string
	stage?: string
	code: string
	venue_code?: string | null
	venue_message?: string | null
	detail?: string
	diagnostic_ref?: string
	via_company_proxy?: boolean
}

/** One recent journal event, kept for the activity list. */
export type Activity = { seq: number; type: string; ts: string; payload: Record<string, unknown> }

/** One page of past activity: the newest events before a sequence, and whether older ones exist. */
export type ActivityPage = { events: Activity[]; has_more: boolean }

/** Event types the activity list shows (``command.state_changed``: platform commands such as closing a position). */
export const activityTypes = new Set(["instance.state_changed", "instance.risk_changed", "fill.recorded", "intent.changed",
	"engine.state_changed", "reconcile.completed", "reconcile.check", "reconcile.discrepancy", "contract_violation", "stop_policy_suppressed",
	"command.state_changed", "strategy.order_blocked"])

/** A command as ``command.state_changed`` reports it; ``progress`` is what the command acts on. */
export type Command = { command_id: string; name: string; state: CommandState; reason: string | null;
	progress: Record<string, unknown> | null; updated_at: string }
/** Events one page loads, and how many live events the list keeps beyond what pages loaded. */
export const activityKept = 100

export type Intent = { intent_id: string; instance_id?: string | null; instrument_id?: string; side?: string; state: IntentState; [key: string]: unknown }

export type Engine = { trading_account_key: string; account_ref: string; venue: string; mode: string; process: string; engine: StateObject<EngineState> | null; actions: TradingAction[] }

export type ServiceStatus = {
	state: ServiceState
	/** Why ``state`` is degraded: ``sleep_prevention_partial`` | ``sleep_prevention_unavailable`` |
	 * ``engine_crash_loop`` | ``engine_unresponsive`` (the last two name the account). Absent from an older Runtime. */
	degraded_reasons?: { code: string; trading_account_key?: string }[]
	/** The supervisor's sleep prevention: ``inhibit`` is active | partial | inactive | unavailable. */
	power?: { inhibit?: string; reason?: string | null }
	/** This computer's free memory as the supervisor last read it; ``low`` asks for a warning, nothing is refused. */
	memory?: { available_bytes?: number | null; low?: boolean }
	settings?: { prevent_sleep?: boolean }
	engines: Engine[]
}

export type Snapshot = {
	trading_account_key: string
	venue: string
	mode: string
	engine: StateObject<EngineState>
	instances: Instance[]
	exposures: Exposure[]
	open_intents: Intent[]
	seq: number
}

export type Account = {
	key: string
	venue: string
	mode: string
	engine: StateObject<EngineState>
	instances: Record<string, Instance>
	exposures: Record<string, Exposure>
	intents: Record<string, Intent>
	seq: number
	/** Counts ``fill.recorded``, ``fill.commission_corrected`` and ``position.closed``
	 * so the fills table reloads its first page. A fee correction is not a new trade. */
	fills: number
	/** Latest money view; null until the first ``trading.market.get`` answers. */
	market: Market | null
	/** Recent events, newest first. */
	activity: Activity[]
	/** The last load of past activity failed; live events still arrive. */
	activityFailed: boolean
	/** The journal has older activity than the oldest kept here. */
	activityHasMore: boolean
}

export type TradingState = {
	service: ServiceStatus | null
	accounts: Record<string, Account>
	/** The trading service does not answer (not the same as "still loading"). */
	unavailable: boolean
	/** The first service status has been read (or failed). */
	loaded: boolean
	/** Accounts whose last state read failed, by key: the page keeps them with the failure and a retry
	 * (a strategy there may still run), instead of leaving them out as if they did not exist. */
	failures: Record<string, unknown>
}

export const emptyTradingState: TradingState = { service: null, accounts: {}, unavailable: false, loaded: false, failures: {} }

const terminalIntents = new Set(["filled", "cancelled", "rejected", "expired"])

const byId = <T>(items: T[], id: (item: T) => string): Record<string, T> =>
	Object.fromEntries(items.map((item) => [id(item), item]))

export function applyService(state: TradingState, service: ServiceStatus): TradingState {
	const keys = new Set(service.engines.map((engine) => engine.trading_account_key))
	const accounts = Object.fromEntries(Object.entries(state.accounts).filter(([key]) => keys.has(key)))
	const failures = Object.fromEntries(Object.entries(state.failures).filter(([key]) => keys.has(key)))
	return { ...state, service, accounts, failures, unavailable: false, loaded: true }
}

export function accountKeyOf(state: TradingState, venue: string, mode: string): string | undefined {
	return state.service?.engines.find((engine) => engine.venue === venue && engine.mode === mode)?.trading_account_key
}

export function failAccount(state: TradingState, key: string, error: unknown): TradingState {
	return { ...state, failures: { ...state.failures, [key]: error } }
}

export function applyServiceEvent(state: TradingState, eventType: string, payload: Record<string, unknown>): TradingState {
	const current = state.service
	if (eventType === "service.state_changed" && Array.isArray(payload.engines)) return applyService(state, payload as unknown as ServiceStatus)
	if (!current) return state
	if (eventType === "service.engine_changed" && Array.isArray(payload.engines))
		return applyService(state, { ...current, engines: payload.engines as Engine[] })
	if (eventType === "service.power_changed") return { ...state, service: { ...current, power: payload as ServiceStatus["power"] } }
	if (eventType === "service.memory_changed") return { ...state, service: { ...current, memory: payload as ServiceStatus["memory"] } }
	return state
}

export function applySnapshot(state: TradingState, snapshot: Snapshot, force = false): TradingState {
	const previous = state.accounts[snapshot.trading_account_key]
	if (previous && !force && snapshot.seq < previous.seq) return state
	const account: Account = {
		key: snapshot.trading_account_key,
		venue: snapshot.venue,
		mode: snapshot.mode,
		engine: snapshot.engine,
		instances: byId(snapshot.instances, (item) => item.instance_id),
		exposures: byId(snapshot.exposures, (item) => item.instrument_id),
		intents: byId(snapshot.open_intents, (item) => item.intent_id),
		seq: snapshot.seq,
		fills: (state.accounts[snapshot.trading_account_key]?.fills ?? 0) + 1,
		market: state.accounts[snapshot.trading_account_key]?.market ?? null,
		activity: state.accounts[snapshot.trading_account_key]?.activity ?? [],
		activityFailed: state.accounts[snapshot.trading_account_key]?.activityFailed ?? false,
		activityHasMore: state.accounts[snapshot.trading_account_key]?.activityHasMore ?? false,
	}
	const failures = { ...state.failures }
	delete failures[account.key]
	return { ...state, accounts: { ...state.accounts, [account.key]: account }, failures, unavailable: false }
}

export function applyEvent(state: TradingState, message: TradingEventMessage): TradingState {
	const current = state.accounts[message.trading_account_key]
	if (!current || message.seq <= current.seq) return state
	const payload = message.payload
	const account: Account = { ...current, seq: message.seq }
	if (activityTypes.has(message.event_type))
		account.activity = [{ seq: message.seq, type: message.event_type, ts: message.ts, payload }, ...current.activity]
			.slice(0, Math.max(activityKept, current.activity.length))
	switch (message.event_type) {
		case "engine.state_changed":
			account.engine = payload as unknown as Account["engine"]
			break
		case "instance.state_changed": {
			const instance = payload as unknown as Instance & { deleted?: boolean }
			const instances = { ...current.instances }
			if (instance.deleted) delete instances[instance.instance_id]
			else instances[instance.instance_id] = instance
			account.instances = instances
			break
		}
		case "instance.admission_changed": {
			// The account's slot changed: whether resuming each listed (stopped) instance is admitted now
			// (protocol 1.9). One event for all of them instead of every stopped instance's whole view.
			const blocked = (payload.resume_blocked ?? null) as TradingAction["blocked"]
			const instances = { ...current.instances }
			for (const id of (payload.instance_ids as string[] | undefined) ?? []) {
				const instance = instances[id]
				if (!instance) continue
				const actions = instance.actual.actions.map((item) => item.action === "resume" ? { ...item, blocked } : item)
				instances[id] = { ...instance, actual: { ...instance.actual, actions } }
			}
			account.instances = instances
			break
		}
		case "instance.risk_changed": {
			const id = String(payload.instance_id)
			const instance = current.instances[id]
			if (instance) account.instances = { ...current.instances, [id]: { ...instance, risk: {
				mode: payload.mode as Instance["risk"]["mode"], reasons: payload.reasons as Instance["risk"]["reasons"],
				restrictions: payload.restrictions as Instance["risk"]["restrictions"] } } }
			break
		}
		case "exposure.changed": {
			const exposure = payload as unknown as Exposure
			account.exposures = { ...current.exposures, [exposure.instrument_id]: exposure }
			break
		}
		case "fill.recorded":
		case "fill.commission_corrected":
		case "position.closed":
			account.fills = current.fills + 1
			break
		case "intent.changed": {
			const intent = payload as unknown as Intent
			const intents = { ...current.intents }
			if (terminalIntents.has(intent.state)) delete intents[intent.intent_id]
			else intents[intent.intent_id] = intent
			account.intents = intents
			break
		}
		default:
			break
	}
	return { ...state, accounts: { ...state.accounts, [account.key]: account } }
}

export function applyMarket(state: TradingState, key: string, market: Market): TradingState {
	const current = state.accounts[key]
	if (!current) return state
	return { ...state, accounts: { ...state.accounts, [key]: { ...current, market } } }
}

export function applyActivity(state: TradingState, key: string, page: ActivityPage, before: number): TradingState {
	const current = state.accounts[key]
	if (!current) return state
	const known = new Set(current.activity.map((item) => item.seq))
	const added = page.events.filter((item) => activityTypes.has(item.type) && !known.has(item.seq))
	const activity = [...current.activity, ...added].sort((a, b) => b.seq - a.seq)
	const oldest = current.activity.at(-1)?.seq
	const activityHasMore = oldest === undefined || before <= oldest ? Boolean(page.has_more) : current.activityHasMore
	return { ...state, accounts: { ...state.accounts, [key]: { ...current, activity, activityFailed: false, activityHasMore } } }
}

export function failActivity(state: TradingState, key: string): TradingState {
	const current = state.accounts[key]
	if (!current) return state
	return { ...state, accounts: { ...state.accounts, [key]: { ...current, activityFailed: true } } }
}

export function cursorOf(state: TradingState): Record<string, number> {
	return Object.fromEntries(Object.values(state.accounts).map((account) => [account.key, account.seq]))
}
