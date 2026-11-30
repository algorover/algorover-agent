import { useEffect, useMemo, useRef, useState } from "react"
import { ArrowRight } from "lucide-react"
import { errorMessage, tr } from "../../api/client"
import {
	type CustomBasketChoice,
	type CustomBasketMarket,
	type CustomBasketPlan,
	applyCustomBasket,
	planCustomBasket,
} from "../../api/customStrategies"
import { Button } from "../../components/ui/button"
import { Select } from "../../components/ui/select"
import { useToast } from "../../components/ui/use-toast"
import { MarketPresets } from "./MarketPresets"

export function BasketMarketPicker({ customId, market, disabled, onApplied, onApplyStarted, onApplyFinished }: {
	customId: string
	market: CustomBasketMarket
	disabled: boolean
	onApplied: () => Promise<void>
	onApplyStarted: () => boolean
	onApplyFinished: () => void
}) {
	const { toast } = useToast()
	const current = useMemo(() => market.slots.map((slot) => slot.symbol), [market.slots])
	const signature = current.join(",")
	const [chosen, setChosen] = useState<Record<string, string>>({})
	const [removed, setRemoved] = useState<string[]>([])
	const [added, setAdded] = useState<string[]>([])
	const [adding, setAdding] = useState("")
	const [plan, setPlan] = useState<CustomBasketPlan | null>(null)
	const [confirmed, setConfirmed] = useState(false)
	const [busy, setBusy] = useState(false)
	// The failure itself, not its text: the text is made on render, so it follows the language in use.
	const [failure, setFailure] = useState<{ cause: unknown } | null>(null)
	const request = useRef(0)
	const replacements = useMemo(() => Object.fromEntries(current
		.filter((symbol) => !removed.includes(symbol) && chosen[symbol] && chosen[symbol] !== symbol)
		.map((symbol) => [symbol, chosen[symbol]])), [current, chosen, removed])
	const key = JSON.stringify({ replacements, add: added, remove: removed } satisfies CustomBasketChoice)
	const changed = Object.keys(replacements).length > 0 || added.length > 0 || removed.length > 0

	const reset = () => {
		setChosen({})
		setRemoved([])
		setAdded([])
		setAdding("")
	}
	// The draft changed underneath (applied here, edited by hand, discarded): start from what it trades now.
	useEffect(() => {
		setChosen({})
		setRemoved([])
		setAdded([])
	}, [signature])

	useEffect(() => {
		const id = ++request.current
		setPlan(null)
		setConfirmed(false)
		setFailure(null)
		if (!changed) return
		planCustomBasket(customId, JSON.parse(key) as CustomBasketChoice)
			.then((value) => { if (id === request.current) setPlan(value) })
			.catch((cause) => { if (id === request.current) setFailure({ cause }) })
	}, [customId, key, changed])

	const apply = async () => {
		if (!plan || busy || disabled || !onApplyStarted()) return
		setBusy(true)
		try {
			await applyCustomBasket(customId, plan)
			// Clear the applied choices before refreshing the draft, so old operations are not used to preview the new slots.
			reset()
			toast({ description: tr("custom.market.applied") })
			await onApplied()
		} catch (cause) {
			setFailure({ cause })
		} finally {
			setBusy(false)
			onApplyFinished()
		}
	}

	const target = (symbol: string) => chosen[symbol] ?? symbol
	const held = (except?: string) => new Set([
		...current.filter((other) => other !== except && !removed.includes(other)).map(target), ...added,
	])
	const options = (symbol: string) => {
		const taken = held(symbol)
		return [symbol, ...market.symbols.filter((item) => item !== symbol)].filter((item) => !taken.has(item))
			.map((item) => ({ value: item, label: `${item}/${market.quote}` }))
	}
	const occupied = held()
	const addable = market.symbols.filter((item) => !occupied.has(item))
	const next = addable.includes(adding) ? adding : addable[0] ?? ""
	// The slots to remove and to add together decide how many coins remain after apply.
	const remaining = current.length - removed.length + added.length
	const error = failure ? errorMessage(failure.cause, tr("custom.market.planError")) : ""
	const removedVenues = plan?.remove_venues ?? []
	const planned = new Map((plan?.changes ?? []).filter((item) => item.symbol?.from).map((item) => [item.symbol!.from!, item]))
	const plannedAdds = new Map((plan?.changes ?? []).filter((item) => item.action === "add").map((item) => [item.symbol!.to!, item]))
	const following = market.variant_venues.filter((venue) => !removedVenues.includes(venue))
	const bars = (instrument: string, values: string[]) => values.map((bar) => bar.slice(instrument.length + 1)).join(" · ")
	return (
		<section className="custom-market" aria-label={tr("custom.market.basket.title")}>
			<div className="custom-market-head">
				<b>{tr("custom.market.basket.title")}</b>
				<span className="custom-muted">{tr("custom.market.basket.hint")}</span>
			</div>
			<table className="custom-market-venues">
				<thead>
					<tr><th>{tr("custom.market.basket.slot")}</th><th>{tr("custom.market.basket.replaceWith")}</th>
						<th>instrument_id</th><th>{tr("custom.market.basket.bars")}</th>{market.resizable && <th />}</tr>
				</thead>
				<tbody>
					{market.slots.map((slot) => {
						if (removed.includes(slot.symbol))
							return (
								<tr key={slot.symbol} className="removed">
									<th scope="row">{slot.symbol}/{market.quote}</th>
									<td><em>{tr("custom.market.basket.removed")}</em></td>
									<td><code>{slot.instrument_id}</code></td>
									<td><code>{bars(slot.instrument_id, slot.bar_types)}</code></td>
									<td>
										<Button variant="outline" size="sm" disabled={disabled || busy || occupied.has(target(slot.symbol))}
											onClick={() => setRemoved((values) => values.filter((value) => value !== slot.symbol))}>
											{tr("custom.market.basket.undoRemove")}
										</Button>
									</td>
								</tr>
							)
						const change = planned.get(slot.symbol)
						const to = change?.instrument_id?.to ?? slot.instrument_id
						return (
							<tr key={slot.symbol}>
								<th scope="row">{slot.symbol}/{market.quote}</th>
								<td>
									<Select ariaLabel={`${tr("custom.market.basket.replaceWith")} ${slot.symbol}`} value={target(slot.symbol)}
										disabled={disabled || busy} options={options(slot.symbol)}
										onValueChange={(value) => setChosen((values) => ({ ...values, [slot.symbol]: value }))} />
								</td>
								<td>{to === slot.instrument_id ? <code>{slot.instrument_id}</code>
									: <span className="custom-market-change"><code>{slot.instrument_id}</code><ArrowRight size={12} aria-label="→" /><code>{to}</code></span>}</td>
								<td><code>{bars(to, change?.bar_types?.to ?? slot.bar_types)}</code></td>
								{market.resizable && (
									<td>
										<Button variant="outline" size="sm" disabled={disabled || busy || remaining <= 1}
											aria-label={`${tr("custom.market.basket.remove")} ${slot.symbol}`}
											onClick={() => setRemoved((values) => [...values, slot.symbol])}>
											{tr("custom.market.basket.remove")}
										</Button>
									</td>
								)}
							</tr>
						)
					})}
					{added.map((symbol) => {
						const change = plannedAdds.get(symbol)
						const instrument = change?.instrument_id?.to
						return (
							<tr key={`add-${symbol}`}>
								<th scope="row">{symbol}/{market.quote}</th>
								<td><span className="custom-muted">{tr("custom.market.basket.added")}</span></td>
								<td>{instrument ? <code>{instrument}</code> : "—"}</td>
								<td>{instrument ? <code>{bars(instrument, change?.bar_types?.to ?? [])}</code> : "—"}</td>
								<td>
									<Button variant="outline" size="sm" disabled={disabled || busy || remaining <= 1}
										aria-label={`${tr("custom.market.basket.remove")} ${symbol}`}
										onClick={() => setAdded((values) => values.filter((value) => value !== symbol))}>
										{tr("custom.market.basket.remove")}
									</Button>
								</td>
							</tr>
						)
					})}
				</tbody>
			</table>
			{market.resizable ? (
				addable.length > 0 && (
					<div className="custom-market-fields">
						<Select ariaLabel={tr("custom.market.basket.addSymbol")} value={next} disabled={disabled || busy}
							options={addable.map((item) => ({ value: item, label: `${item}/${market.quote}` }))} onValueChange={setAdding} />
						<Button variant="outline" size="sm" disabled={disabled || busy || !next}
							onClick={() => { setAdded((values) => [...values, next]); setAdding("") }}>
							{tr("custom.market.basket.add")}
						</Button>
					</div>
				)
			) : market.resize_reason && (
				<p className="custom-muted">{tr(`custom.market.basket.fixed.${market.resize_reason}`)}</p>
			)}
			{following.length > 0 && <p className="custom-muted">{tr("custom.market.basket.venueFollows", { venue: following.join(", ") })}</p>}
			{plan && <MarketPresets presets={plan.presets} quote={market.quote} />}
			{changed && !plan && !error && <p className="custom-muted">{tr("common.loading")}</p>}
			{error && <p className="custom-invalid" role="alert">{error}</p>}
			{removedVenues.length > 0 && (
				<label className="custom-market-confirm">
					<input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
					{tr("custom.market.basket.confirmRemove", { venues: removedVenues.join(", ") })}
				</label>
			)}
			{plan && (
				<div className="custom-market-actions">
					<span className="custom-muted">{tr("custom.market.applyHint")}</span>
					<Button variant="outline" onClick={reset} disabled={busy}>{tr("common.cancel")}</Button>
					<Button onClick={() => void apply()} disabled={disabled || busy || (removedVenues.length > 0 && !confirmed)}>
						{tr("custom.market.apply")}
					</Button>
				</div>
			)}
		</section>
	)
}
