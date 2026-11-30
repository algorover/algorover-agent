import { tr } from "../../api/client"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../../components/ui/table"
import { marketName } from "../../model/markets"
import { quantity, signedMoney, tone, totals } from "../../model/format"
import type { Instance, Market } from "./store"

/** One market of a strategy that runs on several: what it holds there and what that market earned. */
export type MarketRow = {
	instrument_id: string
	/** The strategy reads this market and never trades it. */
	signal: boolean
	/** `reduce_only` or `halted` while the market is restricted. */
	restriction: string | null
	positions: Array<{ side: string; quantity: string }>
	unrealized: Array<[string, number]>
	/** A position's mark is missing or old: its unrealized P&L is left out of `unrealized`. */
	markStale: boolean
	/** null: the Runtime does not report realized P&L per market. */
	realized: Array<[string, number]> | null
}

export function marketRows(instance: Instance, market: Market | null): MarketRow[] {
	const signal = new Set(instance.signal_instruments ?? [])
	const positions = (market?.positions ?? []).filter((item) => item.instance_id === instance.instance_id)
	const realized = market?.realized_pnl_by_market
	return (instance.instruments ?? []).map((instrument) => {
		const held = positions.filter((item) => item.instrument_id === instrument)
		return {
			instrument_id: instrument,
			signal: signal.has(instrument),
			restriction: instance.risk.restrictions?.find((item) => item.scope === instrument)?.mode ?? null,
			positions: held.map((item) => ({ side: item.side, quantity: item.quantity })),
			unrealized: totals(held.filter((item) => item.mark_stale !== true).map((item) => ({ amount: item.unrealized_pnl, currency: item.currency }))),
			markStale: held.some((item) => item.mark_stale === true),
			realized: realized ? totals(realized.filter((item) => item.instance_id === instance.instance_id && item.instrument_id === instrument)) : null,
		}
	})
}

function Amounts({ entries }: { entries: Array<[string, number]> }) {
	if (!entries.length) return <>—</>
	return <>{entries.map(([currency, value], index) => <span key={currency} className={tone(value)}>
		{index > 0 ? " · " : ""}{signedMoney(value, currency)}</span>)}</>
}

export function MarketBreakdown({ instance, market }: { instance: Instance; market: Market | null }) {
	const rows = marketRows(instance, market)
	if (rows.length < 2) return null
	const side = (value: string) => tr(`trading.sides.${value}`, { defaultValue: value })
	return <div className="runtime-markets" data-testid={`markets-${instance.instance_id}`}>
		<Table><TableHeader><TableRow>
			<TableHead>{tr("trading.markets.market")}</TableHead><TableHead>{tr("trading.markets.position")}</TableHead>
			<TableHead>{tr("trading.markets.unrealized")}</TableHead><TableHead>{tr("trading.markets.realized")}</TableHead>
			<TableHead>{tr("trading.markets.status")}</TableHead>
		</TableRow></TableHeader>
		<TableBody>{rows.map((row) => <TableRow key={row.instrument_id}>
			<TableCell>{marketName(row.instrument_id)}</TableCell>
			<TableCell>{row.positions.length ? row.positions.map((item) => `${side(item.side)} ${quantity(item.quantity, market?.quantity_units?.[row.instrument_id])}`).join(" · ")
				: <span className="text-muted-foreground">{tr("trading.markets.flat")}</span>}</TableCell>
			<TableCell>{row.markStale && row.unrealized.length === 0 ? "—" : <Amounts entries={row.unrealized} />}</TableCell>
			<TableCell>{row.realized === null ? <span className="text-muted-foreground" title={tr("trading.markets.realizedUnknown")}>—</span>
				: <Amounts entries={row.realized} />}</TableCell>
			<TableCell>{row.signal ? <span title={tr("trading.markets.signalHelp")}>{tr("trading.markets.signal")}</span>
				: row.restriction ? <span className="text-warning">{tr(`trading.risk.${row.restriction}`, { defaultValue: row.restriction })}</span>
					: tr("trading.markets.normal")}</TableCell>
		</TableRow>)}</TableBody></Table>
	</div>
}
