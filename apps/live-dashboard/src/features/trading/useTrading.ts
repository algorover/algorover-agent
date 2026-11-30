import { useCallback, useEffect, useRef, useState } from "react"
import { openTradingEvents, type TradingStream } from "../../api/events"
import { callOperation, effectUnknown, newIdempotencyKey, OperationCancelled, OperationError } from "../../api/operations"
import {
	accountKeyOf,
	activityKept,
	activityTypes,
	applyActivity,
	applyEvent,
	applyMarket,
	applyService,
	applyServiceEvent,
	applySnapshot,
	cursorOf,
	emptyTradingState,
	failAccount,
	failActivity,
	type Account,
	type Activity,
	type ActivityPage,
	type Market,
	type ServiceStatus,
	type Snapshot,
	type TradingAction,
	type TradingState,
} from "./store"

/** Service-wide operations: they take no trading account locator. */
export const serviceOperations = new Set(["trading.service.start", "trading.service.restart"])

/** How often the money view (prices, P&L, balances) refreshes while the page is visible. */
export const MARKET_REFRESH_MS = 3000
/** Accounts other than the one on screen refresh every this many ticks (15 s): the request count
 * must not grow with the number of trading accounts running at once (ADR 0032). */
export const BACKGROUND_MARKET_TICKS = 5

/** Failure codes meaning the trading service itself is not there (the page offers to start it).
 * ``trading_service_busy`` is not one of them: the service runs and its connections are in use. */
const serviceDownCodes = new Set(["trading_service_unavailable", "trading_service_version_mismatch"])

/** Operations an action names that read or navigate instead of changing trading state. */
export const navigationOperations = new Set(["credentials.list", "diagnostics.failure.list", "trading.service.status",
	"trading.instance.prepare"])

const accountSet = (state: TradingState) => Object.keys(state.accounts).sort().join(",")

/**
 * How long the same action keeps its idempotency key after an unknown outcome. Longer than
 * the service may still deliver the first request (it waits for an engine that is starting);
 * short enough that a later, deliberate repeat (stop, resume, stop again) is a new command
 * and not a replay of the first one.
 */
export const PENDING_KEY_TTL_MS = 120_000

const actionSignature = (action: TradingAction, account: Pick<Account, "venue" | "mode">, args: Record<string, unknown>) =>
	JSON.stringify([action.action, action.operation, account.venue, account.mode,
		Object.keys(args).sort().map((name) => [name, args[name]])])

export function useTrading(accountRef: string | null) {
	const [state, setState] = useState<TradingState>(emptyTradingState)
	const stateRef = useRef(state)
	const [error, setError] = useState<unknown>(null)
	/** Idempotency keys of actions whose outcome was unknown, by signature (see PENDING_KEY_TTL_MS). */
	const pendingKeys = useRef(new Map<string, { key: string; at: number }>())
	const streamRef = useRef<TradingStream | null>(null)
	const subscribedRef = useRef<string | null>(null)
	/** The account on screen (null before the page chose one: every account counts as shown). */
	const focusRef = useRef<string | null>(null)
	const marketInFlight = useRef(new Set<string>())
	const update = useCallback((change: (current: TradingState) => TradingState) => {
		const next = change(stateRef.current)
		stateRef.current = next
		setState(next)
		const accounts = accountSet(next)
		if (streamRef.current && subscribedRef.current !== null && accounts !== subscribedRef.current) {
			subscribedRef.current = accounts
			streamRef.current.reconnect()
		}
	}, [])

	const loadMarket = useCallback(async (key: string, venue: string, mode: string) => {
		const market = await callOperation<Market>("trading.market.get", { venue, mode })
		update((current) => applyMarket(current, key, market))
	}, [update])

	const refreshMarket = useCallback((account: Pick<Account, "key" | "venue" | "mode">) => {
		const pending = marketInFlight.current
		if (pending.has(account.key)) return
		pending.add(account.key)
		void loadMarket(account.key, account.venue, account.mode).catch(() => undefined).finally(() => pending.delete(account.key))
	}, [loadMarket])

	const setFocus = useCallback((key: string | null) => {
		if (focusRef.current === key) return
		focusRef.current = key
		const account = key ? stateRef.current.accounts[key] : undefined
		if (account && document.visibilityState !== "hidden") refreshMarket(account)
	}, [refreshMarket])

	const loadActivity = useCallback(async (key: string, venue: string, mode: string, before: number) => {
		try {
			// Only the types the list shows: frequent other events must not push them out.
			const page = await callOperation<ActivityPage>("trading.events.list",
				{ venue, mode, before_seq: before, types: [...activityTypes], limit: activityKept })
			const events = page.events.map((item): Activity => ({ seq: item.seq, type: item.type, ts: item.ts, payload: item.payload }))
			update((current) => applyActivity(current, key, { events, has_more: page.has_more }, before))
		} catch {
			update((current) => failActivity(current, key))
		}
	}, [update])

	const loadEarlierActivity = useCallback(async (key: string) => {
		const account = stateRef.current.accounts[key]
		const oldest = account?.activity.at(-1)?.seq
		if (account && oldest !== undefined) await loadActivity(key, account.venue, account.mode, oldest)
	}, [loadActivity])

	const loadAccount = useCallback(async (venue: string, mode: string, force = false) => {
		let snapshot: Snapshot
		try {
			snapshot = await callOperation<Snapshot>("trading.state.get", { venue, mode })
		} catch (failure) {
			// Kept with the account (shown on its card with a retry), not as a page-wide error.
			const key = accountKeyOf(stateRef.current, venue, mode)
			if (key) update((current) => failAccount(current, key, failure))
			throw failure
		}
		update((current) => applySnapshot(current, snapshot, force))
		const key = snapshot.trading_account_key
		await loadActivity(key, venue, mode, snapshot.seq + 1)
		await loadMarket(key, venue, mode).catch(() => undefined)
	}, [loadActivity, loadMarket, update])

	const load = useCallback(async (force = false) => {
		if (!accountRef) return
		try {
			const service = await callOperation<ServiceStatus>("trading.service.status")
			const engines = service.engines.filter((engine) => engine.account_ref === accountRef)
			update((current) => applyService(current, { ...service, engines }))
			// An account that cannot be read is recorded on its own (failAccount); the service answered.
			await Promise.all(engines.map((engine) => loadAccount(engine.venue, engine.mode, force).catch(() => undefined)))
			setError(null)
		} catch (failure) {
			const down = failure instanceof OperationError ? serviceDownCodes.has(failure.code)
				: failure instanceof Error && serviceDownCodes.has(failure.message)
			update((current) => ({ ...current, unavailable: down, loaded: true }))
			setError(failure)
		}
	}, [accountRef, loadAccount, update])

	useEffect(() => {
		if (!accountRef) return
		let closed = false
		// Open the stream once the accounts are known (an empty cursor subscribes to none).
		void load().then(() => {
			if (closed) return
			subscribedRef.current = accountSet(stateRef.current)
			streamRef.current = openTradingEvents(() => cursorOf(stateRef.current), {
				onEvent: (message) => update((current) => applyEvent(current, message)),
				onResync: (key) => {
					const account = key ? stateRef.current.accounts[key] : undefined
					void (account ? loadAccount(account.venue, account.mode, true).catch(() => undefined) : load(true))
				},
				onService: (eventType, payload) => {
					const engines = Array.isArray(payload.engines)
						? (payload.engines as ServiceStatus["engines"]).filter((engine) => engine.account_ref === accountRef) : undefined
					const known = new Set(Object.keys(stateRef.current.accounts))
					update((current) => applyServiceEvent(current, eventType, engines ? { ...payload, engines } : payload))
					for (const engine of engines ?? [])
						if (!known.has(engine.trading_account_key)) void loadAccount(engine.venue, engine.mode).catch(() => undefined)
				},
				onUnavailable: () => update((current) => ({ ...current, unavailable: true })),
			})
		})
		return () => {
			closed = true
			streamRef.current?.close()
			streamRef.current = null
			subscribedRef.current = null
		}
	}, [accountRef, load, loadAccount, update])

	// Prices and P&L change continuously and are not journal events: poll them (D53).
	useEffect(() => {
		if (!accountRef) return
		let tick = 0
		const timer = window.setInterval(() => {
			if (document.visibilityState === "hidden") return
			tick += 1
			const focus = focusRef.current
			for (const account of Object.values(stateRef.current.accounts))
				if (focus === null || account.key === focus || tick % BACKGROUND_MARKET_TICKS === 0) refreshMarket(account)
		}, MARKET_REFRESH_MS)
		return () => window.clearInterval(timer)
	}, [accountRef, refreshMarket])

	const runAction = useCallback(async (account: Pick<Account, "venue" | "mode">, action: TradingAction, context: Record<string, string> = {}) => {
		if (serviceOperations.has(action.operation)) return callOperation(action.operation, {}, { context })
		const argumentsWithoutKey = Object.fromEntries(
			Object.entries(action.arguments).filter(([name]) => name !== "trading_account_key"))
		// A repeat after an unknown outcome reuses the key: the engine replays the first command
		// instead of running it twice. Success or a definite failure forgets it.
		const signature = actionSignature(action, account, argumentsWithoutKey)
		const pending = pendingKeys.current.get(signature)
		const key = pending && Date.now() - pending.at < PENDING_KEY_TTL_MS ? pending.key : newIdempotencyKey(action.action)
		let result: unknown
		try {
			result = await callOperation(action.operation, {
				...argumentsWithoutKey,
				venue: account.venue,
				mode: account.mode,
				idempotency_key: key,
			}, { context })
			pendingKeys.current.delete(signature)
		} catch (failure) {
			if (effectUnknown(failure)) {
				pendingKeys.current.set(signature, { key, at: Date.now() })
				void loadAccount(account.venue, account.mode).catch(() => undefined)  // show what did happen
			} else if (!(failure instanceof OperationCancelled)) pendingKeys.current.delete(signature)
			throw failure
		}
		// The command is recorded; show its effect now (events keep it current afterwards).
		await loadAccount(account.venue, account.mode).catch(() => undefined)
		return result
	}, [loadAccount])

	const reload = useCallback(() => load(), [load])
	return { state, error, reload, loadAccount, loadEarlierActivity, runAction, setFocus }
}
