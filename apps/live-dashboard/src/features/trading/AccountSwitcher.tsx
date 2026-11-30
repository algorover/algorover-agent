import { tr } from "../../api/client"
import { activeInstanceStates, byTileOrder, defaultTile, modeRank, ownershipUnproven, quietEngineStates, windingDownStates, type AccountTile } from "./accountStatus"
import { amount, signedMoney, tone } from "../../model/format"
import { modeLabel, stateLabel } from "./statusText"
import type { Account } from "./store"

function workingSummary(account: Account): string {
	const winding = Object.values(account.instances).find((instance) => windingDownStates.has(instance.actual.state))
	if (winding) return stateLabel(winding.actual.state)
	if (!quietEngineStates.has(account.engine.state)) return stateLabel(account.engine.state)
	if (Object.values(account.exposures).some((exposure) => exposure.state === "unattributed" && ownershipUnproven(exposure)))
		return tr("trading.switcher.confirmingPosition")
	if (account.market?.reconcile?.pending) return tr("live.dydxAwaitingReconcile")
	return tr("trading.switcher.reconciling")
}

function tileSummary(tile: AccountTile): string {
	if (!tile.account) return tr("trading.switcher.unreadable")
	const instances = Object.values(tile.account.instances)
	const failed = instances.filter((instance) => instance.actual.state === "failed").length
	if (tile.status === "attention") return failed ? tr("trading.switcher.failed", { count: failed }) : tr("trading.switcher.attention")
	if (tile.status === "working") return workingSummary(tile.account)
	const running = instances.filter((instance) => activeInstanceStates.has(instance.actual.state)).length
	if (running) return tr("trading.switcher.running", { count: running })
	if (tile.status !== "holding") {
		// Only dYdX demo returns this field; read-only query progress does not raise the trading reconciliation state.
		const readonlyState = tile.account.market?.readonly_snapshot?.state
		if (readonlyState === "loading") return tr("live.dydxReadonlyLoading")
		if (readonlyState === "failed") return tr("live.dydxReadonlyFailed")
		if (readonlyState === "available") return tr("live.dydxIdleReadonly")
		return tr("trading.switcher.idle")
	}
	// No strategy runs here, yet money is at stake: say so, with what remains. Orders are the engine's
	// own journal and nothing verifies them against the venue while no strategy runs.
	const positions = (tile.account.market?.positions ?? []).length
	const orders = Object.keys(tile.account.intents).length
	// A stop that closes positions while the market is closed: the orders left are its close orders, which
	// the exchange accepted and fills at the open. Nothing about them is unverified.
	const closePending = instances.some((instance) => instance.actual.reason?.code === "close_pending")
	return [
		tr(instances.length ? "trading.switcher.stopped" : "trading.switcher.noStrategy"),
		positions ? tr("trading.switcher.positions", { count: positions }) : null,
		closePending ? tr("trading.switcher.closePending")
			: orders ? tr("trading.switcher.ordersUnverified", { count: orders }) : null,
	].filter(Boolean).join(" · ")
}

/** The main figure of an account card: equity (balance plus unrealized P&L, moving with the market; the Runtime
 * reads the exchange about every 6 seconds while a strategy runs). Accounts for which the exchange reports no
 * equity (spot cash) and an old Runtime show the balance. A non-zero unrealized P&L gets its own line below.
 * The wallet currency the Runtime names is used; when that wallet is missing the figure stays unknown, and an
 * old Runtime keeps the original display. */
/** When the Runtime names no wallet currency, the fallback quote currency per exchange: cash on Korean won exchanges is KRW, not USDT. */
const venueCashCurrency: Record<string, string> = { BITHUMB: "KRW", UPBIT: "KRW" }

function tileMoney(venue: string, account: Account | null): { figure: string; isEquity: boolean; unrealized: string | null } | null {
	const rows = account?.market?.account.rows ?? []
	const preferred = account?.market?.account.preferred_currency
	const byCurrency = (currency: string) => rows.find((item) => item.currency.toUpperCase() === currency.toUpperCase())
	const fallback = venueCashCurrency[venue.toUpperCase()] ?? "USDT"
	const row = preferred ? byCurrency(preferred) : byCurrency(fallback) ?? rows[0]
	const figure = row?.equity ?? row?.total
	if (!row || figure == null) return null
	return { figure: `${amount(figure)} ${row.currency}`, isEquity: row.equity != null,
		unrealized: tone(row.unrealized_pnl) ? row.unrealized_pnl : null }
}

export function AccountSwitcher({ tiles, selected, onSelect }: { tiles: AccountTile[]; selected: AccountTile; onSelect: (tile: AccountTile) => void }) {
	const modes = [...new Set(tiles.map((tile) => tile.mode))].sort((a, b) => modeRank(a) - modeRank(b))
	const shown = tiles.filter((tile) => tile.mode === selected.mode).sort(byTileOrder)
	return <section className="live-switcher" aria-label={tr("trading.switcher.label")}>
		{modes.length > 1 && <div className="live-switcher-row">
			<div className="live-segment" role="group" aria-label={tr("trading.switcher.modes")}>
				{modes.map((mode) => {
					const inMode = tiles.filter((tile) => tile.mode === mode)
					const attention = inMode.some((tile) => tile.status === "attention")
					const working = inMode.some((tile) => tile.status === "working")
					const running = inMode.reduce((count, tile) => count + Object.values(tile.account?.instances ?? {})
						.filter((instance) => activeInstanceStates.has(instance.actual.state)).length, 0)
					return <button key={mode} type="button" aria-pressed={mode === selected.mode}
						onClick={() => { const tile = defaultTile(tiles, mode); if (tile) onSelect(tile) }}>
						{modeLabel(mode)}
						{attention ? <span className="live-segment-count attention">{tr("trading.switcher.attention")}</span>
							: working ? <span className="live-segment-count working">{tr("trading.switcher.working")}</span>
							: running ? <span className="live-segment-count">{tr("trading.switcher.running", { count: running })}</span> : null}
					</button>
				})}
			</div>
			<span className="live-switcher-hint">{tr(`trading.switcher.modeHint.${selected.mode}`, { defaultValue: "" })}</span>
		</div>}
		<div className="live-accounts" role="tablist" aria-label={tr("trading.switcher.label")}>
			{shown.map((tile) => {
				const money = tileMoney(tile.venue, tile.account)
				return <button key={tile.key} type="button" role="tab" aria-selected={tile.key === selected.key}
					className={`live-account ${tile.status}`} data-testid={`account-tile-${tile.key}`} onClick={() => onSelect(tile)}>
					<span className="live-account-top"><b>{tile.venue}</b><span className={`live-mode-tag ${tile.mode}`}>{modeLabel(tile.mode)}</span></span>
					<span className="live-account-state"><i aria-hidden="true" />{tileSummary(tile)}</span>
					<span className="live-account-equity" title={money ? tr(money.isEquity ? "trading.switcher.equityHelp" : "trading.switcher.balanceHelp") : undefined}>{money?.figure ?? "—"}</span>
					{money?.unrealized && <span className={`live-account-pnl ${tone(money.unrealized)}`}>
						{tr("trading.switcher.unrealized", { amount: signedMoney(money.unrealized) })}</span>}
				</button>
			})}
		</div>
	</section>
}

export function AttentionBanner({ tiles, selected, onSelect }: { tiles: AccountTile[]; selected: AccountTile; onSelect: (tile: AccountTile) => void }) {
	const elsewhere = tiles.filter((tile) => tile.status === "attention" && tile.key !== selected.key).sort(byTileOrder)
	if (!elsewhere.length) return null
	return <div className="grid gap-2">
		{elsewhere.map((tile) => <div key={tile.key} role="alert" className="live-attention">
			<i aria-hidden="true" />
			<span>{tr("trading.switcher.elsewhere", { account: `${tile.venue} ${modeLabel(tile.mode)}` })}</span>
			<button type="button" onClick={() => onSelect(tile)}>{tr("trading.switcher.view")}</button>
		</div>)}
	</div>
}
