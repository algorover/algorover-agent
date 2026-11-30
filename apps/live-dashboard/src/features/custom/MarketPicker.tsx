import { useEffect, useRef, useState } from "react"
import { ArrowRight } from "lucide-react"
import { errorMessage, tr } from "../../api/client"
import { type CustomMarketPlan, type CustomSingleMarket, applyCustomMarket, planCustomMarket } from "../../api/customStrategies"
import { Button } from "../../components/ui/button"
import { Select } from "../../components/ui/select"
import { useToast } from "../../components/ui/use-toast"
import { MarketPresets } from "./MarketPresets"
import { timeframeLabel } from "./markets"

export function MarketPicker({ customId, market, disabled, onApplied, onApplyStarted, onApplyFinished }: {
	customId: string
	market: CustomSingleMarket
	disabled: boolean
	onApplied: () => Promise<void>
	onApplyStarted: () => boolean
	onApplyFinished: () => void
}) {
	const { toast } = useToast()
	const [symbol, setSymbol] = useState(market.symbol)
	const [timeframe, setTimeframe] = useState(market.timeframe)
	const [plan, setPlan] = useState<CustomMarketPlan | null>(null)
	const [confirmed, setConfirmed] = useState(false)
	const [busy, setBusy] = useState(false)
	// The failure itself, not its text: the text is made on render, so it follows the language in use.
	const [failure, setFailure] = useState<{ cause: unknown } | null>(null)
	const request = useRef(0)
	const changed = symbol !== market.symbol || timeframe !== market.timeframe

	// The draft changed underneath (applied here, edited by hand, discarded): start from what it trades now.
	useEffect(() => {
		setSymbol(market.symbol)
		setTimeframe(market.timeframe)
	}, [market.symbol, market.timeframe])

	useEffect(() => {
		const id = ++request.current
		setPlan(null)
		setConfirmed(false)
		setFailure(null)
		if (!changed) return
		planCustomMarket(customId, symbol, timeframe)
			.then((value) => { if (id === request.current) setPlan(value) })
			.catch((cause) => { if (id === request.current) setFailure({ cause }) })
	}, [customId, symbol, timeframe, changed])

	const apply = async () => {
		if (!plan || busy || disabled || !onApplyStarted()) return
		setBusy(true)
		try {
			await applyCustomMarket(customId, plan)
			toast({ description: tr("custom.market.applied") })
			await onApplied()
		} catch (cause) {
			setFailure({ cause })
		} finally {
			setBusy(false)
			onApplyFinished()
		}
	}

	const error = failure ? errorMessage(failure.cause, tr("custom.market.planError")) : ""
	const removed = plan?.remove_venues ?? []
	const rows = plan?.changes ?? market.venues.map((item) => ({
		venue: item.venue, action: "unchanged" as const,
		instrument_id: { from: item.instrument_id, to: item.instrument_id }, bar_type: { from: item.bar_type, to: item.bar_type },
	}))
	return (
		<section className="custom-market" aria-label={tr("custom.market.title")}>
			<div className="custom-market-head">
				<b>{tr("custom.market.title")}</b>
				<span className="custom-muted">{tr("custom.market.hint")}</span>
			</div>
			<div className="custom-market-fields">
				<div className="custom-market-field">
					<span>{tr("custom.market.symbol")}</span>
					<Select ariaLabel={tr("custom.market.symbol")} value={symbol} disabled={disabled || busy}
						options={market.symbols.map((item) => ({ value: item.symbol, label: `${item.symbol}/${market.quote}` }))}
						onValueChange={setSymbol} />
				</div>
				<div className="custom-market-field">
					<span>{tr("custom.market.timeframe")}</span>
					<Select ariaLabel={tr("custom.market.timeframe")} value={timeframe} disabled={disabled || busy}
						options={market.timeframes.map((item) => ({ value: item, label: timeframeLabel(item) }))}
						onValueChange={setTimeframe} />
				</div>
			</div>
			<table className="custom-market-venues">
				<thead>
					<tr><th>{tr("custom.market.venue")}</th><th>instrument_id</th><th>bar_type</th></tr>
				</thead>
				<tbody>
					{rows.map((row) => (
						<tr key={row.venue} className={row.action === "remove" ? "removed" : undefined}>
							<th scope="row">{row.venue}</th>
							<td><MarketValue from={row.instrument_id.from} to={row.instrument_id.to} action={row.action} /></td>
							<td><MarketValue from={row.bar_type.from} to={row.bar_type.to} action={row.action} /></td>
						</tr>
					))}
				</tbody>
			</table>
			{plan && <MarketPresets presets={plan.presets} quote={market.quote} />}
			{changed && !plan && !error && <p className="custom-muted">{tr("common.loading")}</p>}
			{error && <p className="custom-invalid" role="alert">{error}</p>}
			{removed.length > 0 && (
				<label className="custom-market-confirm">
					<input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
					{tr("custom.market.confirmRemove", { symbol: `${symbol}/${market.quote}`, venues: removed.join(", ") })}
				</label>
			)}
			{plan && (
				<div className="custom-market-actions">
					<span className="custom-muted">{tr("custom.market.applyHint")}</span>
					<Button variant="outline" onClick={() => { setSymbol(market.symbol); setTimeframe(market.timeframe) }} disabled={busy}>
						{tr("common.cancel")}
					</Button>
					<Button onClick={() => void apply()} disabled={disabled || busy || (removed.length > 0 && !confirmed)}>
						{tr("custom.market.apply")}
					</Button>
				</div>
			)}
		</section>
	)
}

function MarketValue({ from, to, action }: { from: string; to: string | null; action: "update" | "unchanged" | "remove" }) {
	if (action === "remove") return <span><code>{from}</code> <em>{tr("custom.market.removed")}</em></span>
	if (from === to) return <code>{from}</code>
	return <span className="custom-market-change"><code>{from}</code><ArrowRight size={12} aria-label="→" /><code>{to}</code></span>
}
