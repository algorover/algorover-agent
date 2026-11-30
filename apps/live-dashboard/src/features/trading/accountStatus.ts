import type { Account, Exposure, Instance, StateObject } from "./store"

/** Engine states that need no attention; anything else is shown with its reason. */
export const quietEngineStates = new Set(["ready", "standby"])
export const activeInstanceStates = new Set(["running", "starting", "stopping", "flattening", "pending"])
/** An instance the platform is winding down: cancelling, flattening, confirming. */
export const windingDownStates = new Set(["stopping", "flattening"])
const exhaustedReasons = new Set(["stop_retry_exhausted", "flatten_retry_exhausted"])
/** Engine actions that exist only because the user has to act (a credential to fix or restore). */
const userEngineActions = new Set(["test_credentials", "restore_credentials", "archive_and_rebind"])

/** How an account reads at a glance: something only the user can move, something the platform is
 * busy with, a strategy trading, money left behind (positions or orders with no strategy running), or nothing. */
export type AccountStatus = "attention" | "working" | "active" | "holding" | "idle"
/** One account of the switcher: a read account, or one whose state could not be read (``account`` null). */
export type AccountTile = { key: string; venue: string; mode: string; status: AccountStatus; account: Account | null }

const statusRank: Record<AccountStatus, number> = { attention: 0, working: 1, active: 2, holding: 3, idle: 4 }
const modeOrder = ["live", "demo"]
export const modeRank = (mode: string) => (modeOrder.includes(mode) ? modeOrder.indexOf(mode) : modeOrder.length)

export const ownershipUnproven = (exposure: Exposure) => exposure.detail?.ownership === "unproven"

export const retriesExhausted = (instance: Instance) =>
	instance.actual.recovery?.exhausted === true || exhaustedReasons.has(instance.actual.reason?.code ?? "")

export const engineNeedsUser = (engine: StateObject) =>
	engine.state === "failed" || engine.actions.some((action) => userEngineActions.has(action.action))

export function accountStatus(account: Account | null, readFailed: boolean): AccountStatus {
	if (!account || readFailed) return "attention"
	const instances = Object.values(account.instances)
	const exposures = Object.values(account.exposures)
	const reconcile = account.market?.reconcile
	if (instances.some((instance) => instance.actual.state === "failed")
		|| instances.some((instance) => windingDownStates.has(instance.actual.state) && retriesExhausted(instance))
		|| engineNeedsUser(account.engine)
		|| exposures.some((exposure) => exposure.state === "unattributed" && !ownershipUnproven(exposure))) return "attention"
	if (instances.some((instance) => windingDownStates.has(instance.actual.state))
		|| !quietEngineStates.has(account.engine.state)
		|| (reconcile && (!reconcile.healthy || reconcile.stale))
		|| exposures.some((exposure) => exposure.state === "unattributed" && ownershipUnproven(exposure))) return "working"
	if (instances.some((instance) => activeInstanceStates.has(instance.actual.state))) return "active"
	if ((account.market?.positions ?? []).length > 0 || Object.keys(account.intents).length > 0) return "holding"
	return "idle"
}

export const isAccount = (account: { venue: string; mode: string }, target: { venue: string; mode: string }) =>
	account.mode === target.mode && account.venue.toUpperCase() === target.venue.toUpperCase()

export const byTileOrder = (a: AccountTile, b: AccountTile) =>
	statusRank[a.status] - statusRank[b.status] || modeRank(a.mode) - modeRank(b.mode) || a.venue.localeCompare(b.venue) || a.key.localeCompare(b.key)

export function defaultTile(tiles: AccountTile[], mode?: string): AccountTile | undefined {
	return [...tiles].filter((tile) => !mode || tile.mode === mode).sort(byTileOrder)[0]
}
