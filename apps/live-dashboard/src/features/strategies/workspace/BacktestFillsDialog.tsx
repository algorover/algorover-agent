import { useEffect, useState } from "react"
import { tr } from "../../../api/client"
import { callOperation } from "../../../api/operations"
import { Button } from "../../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../../components/ui/dialog"
import { Select } from "../../../components/ui/select"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../../../components/ui/table"
import i18n from "../../../i18n"
import { marketName } from "../../../model/markets"
import type { BacktestFillPage } from "../../../model/types"
import { money, price, quantity, signedMoney, tone } from "../../../model/format"

const pageSize = 50
/** Quantities, prices and money line up by digit. */
const numeric = "text-right tabular-nums"
/** The instrument filter's "every market" choice; instrument ids always contain a dot. */
const allMarkets = "*"

const utcTime = (value: string | null) => {
	if (!value) return "—"
	const date = new Date(value)
	return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString(i18n.language, { timeZone: "UTC" })
}
const label = (group: string, value: string | null) => (value ? tr(`${group}.${value}`, { defaultValue: value }) : "—")
const pnl = (value: string | null) => {
	if (!value) return { text: "—", tone: undefined }
	const [figure, currency] = value.trim().split(/\s+/)
	return { text: signedMoney(figure, currency), tone: tone(figure) }
}

export function BacktestFillsDialog({ runId, open, onOpenChange }: { runId: string; open: boolean; onOpenChange: (open: boolean) => void }) {
	const [instrument, setInstrument] = useState(allMarkets)
	const [offset, setOffset] = useState(0)
	const [page, setPage] = useState<BacktestFillPage | null>(null)
	const [failed, setFailed] = useState(false)

	useEffect(() => {
		if (!open) return
		let cancelled = false
		setFailed(false)
		callOperation<BacktestFillPage>("backtest.result.fills", {
			run_ref: runId,
			limit: pageSize,
			offset,
			...(instrument === allMarkets ? {} : { instrument_id: instrument }),
		})
			.then((value) => {
				if (!cancelled) setPage(value)
			})
			.catch(() => {
				if (!cancelled) setFailed(true)
			})
		return () => {
			cancelled = true
		}
	}, [open, runId, offset, instrument])

	const pages = page ? Math.max(1, Math.ceil(page.total / pageSize)) : 1
	return (
		<Dialog open={open} onOpenChange={onOpenChange}>
			<DialogContent className="flex max-h-[calc(100vh-2rem)] max-w-5xl flex-col gap-3 p-5">
				<DialogHeader>
					<DialogTitle>{tr("strategies.fills.title")}</DialogTitle>
					<DialogDescription className="text-xs">
						{page ? tr("strategies.fills.summary", { count: page.total }) : tr("strategies.fills.help")}
					</DialogDescription>
				</DialogHeader>
				{page && page.instruments.length > 1 && (
					<Select
						ariaLabel={tr("strategies.fills.market")}
						value={instrument}
						options={[
							{ value: allMarkets, label: tr("strategies.fills.allMarkets") },
							...page.instruments.map((value) => ({ value, label: marketName(value) })),
						]}
						onValueChange={(value) => {
							setInstrument(value)
							setOffset(0)
						}}
						className="w-max"
					/>
				)}
				{failed && <p role="alert" className="text-xs text-destructive">{tr("strategies.fills.failed")}</p>}
				{!page && !failed && <p className="text-xs text-muted-foreground">{tr("common.loading")}</p>}
				{page && page.total === 0 && <p className="text-xs text-muted-foreground">{tr("strategies.fills.empty")}</p>}
				{page && page.total > 0 && (
					<div className="min-h-0 flex-1 overflow-auto rounded-md border [&>[data-slot=table-container]]:overflow-visible">
						<Table className="text-xs">
							<TableHeader className="sticky top-0 z-10 bg-surface shadow-[inset_0_-1px_0_var(--border)]">
								<TableRow className="hover:bg-transparent [&>th]:h-8 [&>th]:px-3 [&>th]:text-xs">
									<TableHead>{tr("strategies.fills.timeUtc")}</TableHead>
									<TableHead>{tr("live.market")}</TableHead>
									<TableHead>{tr("live.side")}</TableHead>
									<TableHead>{tr("strategies.fills.action")}</TableHead>
									<TableHead>{tr("live.type")}</TableHead>
									<TableHead className={numeric}>{tr("live.size")}</TableHead>
									<TableHead className={numeric}>{tr("strategies.fills.averagePrice")}</TableHead>
									<TableHead>{tr("live.liquidity")}</TableHead>
									<TableHead className={numeric}>{tr("live.fee")}</TableHead>
									<TableHead className={numeric} title={tr("strategies.fills.realizedPnlHelp")}>{tr("strategies.fills.realizedPnl")}</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{page.items.map((fill) => {
									const result = pnl(fill.realized_pnl)
									return (
										<TableRow key={fill.order_id} className="hover:bg-hover [&>td]:px-3 [&>td]:py-1.5">
											<TableCell className="tabular-nums whitespace-nowrap">{utcTime(fill.ts)}</TableCell>
											<TableCell>{marketName(fill.instrument_id)}</TableCell>
											<TableCell>{label("trading.sides", fill.side)}</TableCell>
											<TableCell>{tr(`strategies.fills.actions.${fill.action}`)}</TableCell>
											<TableCell>{label("trading.orderTypes", fill.order_type)}</TableCell>
											<TableCell className={`${numeric} whitespace-nowrap`}>{quantity(fill.quantity, fill.quantity_unit)}</TableCell>
											<TableCell className={numeric}>{price(fill.price)}</TableCell>
											<TableCell>{label("trading.liquidity", fill.liquidity_side)}</TableCell>
											<TableCell className={numeric}>{fill.fees.length ? fill.fees.map(money).join(" + ") : "—"}</TableCell>
											<TableCell className={`${numeric} ${result.tone ?? ""}`}>{result.text}</TableCell>
										</TableRow>
									)
								})}
							</TableBody>
						</Table>
					</div>
				)}
				{page && page.total > pageSize && (
					<nav className="flex items-center justify-end gap-2 text-xs text-muted-foreground" aria-label={tr("live.tablePagination", { title: tr("strategies.fills.title") })}>
						<span>{tr("strategies.fills.page", { page: Math.floor(offset / pageSize) + 1, pages })}</span>
						<Button size="sm" variant="outline" className="h-7 text-xs!" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - pageSize))}>
							{tr("live.previousPage")}
						</Button>
						<Button size="sm" variant="outline" className="h-7 text-xs!" disabled={!page.has_more} onClick={() => setOffset(offset + pageSize)}>
							{tr("live.nextPage")}
						</Button>
					</nav>
				)}
			</DialogContent>
		</Dialog>
	)
}
