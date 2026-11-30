import { ChevronDown, Info } from "lucide-react"
import { useEffect, useState } from "react"
import { tr } from "@/api/client"
import { callOperation } from "@/api/operations"
import { estimatedPercentile } from "@/model/metrics"
import { useLocale } from "@/i18n/LocaleProvider"
import styles from "./MarketVolatility.module.scss"

const assets = ["BTC", "ETH"] as const
type Asset = (typeof assets)[number]
type Snapshot = {
	asset: Asset
	ts: number
	thresholds: number[]
	forecast: { q10: number; q50: number; q90: number; daily_sigma: number }
	headline: string
	advice: string
	p_hi: number
	now: { rv_24h: number | null; dvol: number | null }
}

const label = (key: string) => tr(`volatility.${key}`)
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value)
const percent = (value: unknown) => finite(value) ? `${value.toFixed(2)}%` : "—"

function Gauge({ score }: { score: number }) {
	const angle = (100 - score) * Math.PI / 100
	const marks = [0, 25, 75, 95, 100]
	return <div className={styles.gauge}>
		<svg viewBox="0 0 300 143" aria-hidden="true">
			{["var(--positive)", "var(--divider)", "var(--chart-3)", "var(--negative)"].map((color, i) =>
				<path key={color} d="M 30 128 A 120 120 0 0 1 270 128" fill="none" stroke={color} strokeWidth="13"
					pathLength="100" strokeDasharray={`0 ${marks[i]} ${marks[i + 1] - marks[i]} 101`} />)}
			{marks.map(mark => {
				const a = (100 - mark) * Math.PI / 100
				return <text key={mark} x={150 + 139 * Math.cos(a)} y={132 - 139 * Math.sin(a)} textAnchor="middle">{mark}</text>
			})}
			<line x1="150" y1="128" x2={150 + 114 * Math.cos(angle)} y2={128 - 114 * Math.sin(angle)}
				stroke="currentColor" strokeWidth="3.5" strokeLinecap="round" />
			<circle cx="150" cy="128" r="6" fill="currentColor" />
		</svg>
		<div><strong>{(Math.floor(score * 10) / 10).toFixed(1)}</strong> / 100</div>
		<small>{label("percentile")}</small>
	</div>
}

function AssetForecast({ asset, choose }: { asset: Asset; choose: (asset: Asset) => void }) {
	const { resolvedLocale } = useLocale()
	const [snapshots, setSnapshots] = useState<Partial<Record<Asset, Snapshot | null>>>({})
	const [previousAsset, setPreviousAsset] = useState(asset)
	useEffect(() => {
		const controller = new AbortController()
		const pending = new Set<Asset>()
		const read = async (symbol: Asset) => {
			if (pending.has(symbol)) return
			pending.add(symbol)
			let snapshot: Snapshot | null = null
			try {
				const next = await callOperation<Snapshot>("market.volatility.get", { asset: symbol }, { signal: controller.signal })
				const f = next?.forecast
				if (next?.asset === symbol && finite(next.ts) && finite(new Date(next.ts).getTime()) && f &&
					[f.q10, f.q50, f.q90, f.daily_sigma].every(v => finite(v) && v >= 0) &&
					f.q10 <= f.q50 && f.q50 <= f.q90 && typeof next.advice === "string" && typeof next.headline === "string") {
					snapshot = next
				}
			} catch {
				// A failed refresh only clears the affected asset.
			} finally {
				pending.delete(symbol)
			}
			if (!controller.signal.aborted) setSnapshots(current => ({ ...current, [symbol]: snapshot }))
		}
		const refresh = () => {
			if (!document.hidden) assets.forEach(read)
		}
		refresh()
		const timer = window.setInterval(refresh, 60_000)
		document.addEventListener("visibilitychange", refresh)
		return () => {
			controller.abort()
			window.clearInterval(timer)
			document.removeEventListener("visibilitychange", refresh)
		}
	}, [])

	const displayedAsset = snapshots[asset] === undefined ? previousAsset : asset
	const snapshot = snapshots[displayedAsset]
	const score = snapshot ? estimatedPercentile(snapshot.forecast.q50, snapshot.thresholds) : null
	const band = score === null ? null : score < 25 ? "low" : score < 75 ? "normal" : "high"
	return <div className={styles.body} data-band={band} aria-busy={snapshots[asset] === undefined}>
		<div className={styles.summary}>
			<div className={styles.assets}>{assets.map(item =>
				<button key={item} aria-pressed={displayedAsset === item} onClick={() => { setPreviousAsset(displayedAsset); choose(item) }}>{item}</button>)}</div>
			{band && <><b className={styles.badge}>{label(band)}</b><p>{label(`${band}Summary`)}</p></>}
		</div>
		{snapshot ? <>
			{score !== null ? <Gauge score={score} /> : <p>{label("noScore")}</p>}
			<div className={styles.forecast}>
				<b>{label("forecast")}</b><strong>{percent(snapshot.forecast.daily_sigma)}</strong>
				<span>P10–P90 · {percent(snapshot.forecast.q10 / Math.sqrt(365))}–{percent(snapshot.forecast.q90 / Math.sqrt(365))}</span>
				<small>{label("updated")} <time dateTime={new Date(snapshot.ts).toISOString()}>{new Date(snapshot.ts).toLocaleString(resolvedLocale, {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit"})}</time></small>
				<a className={styles.link} href="https://www.algorover.ai/en/tools/volatility/" target="_blank" rel="noopener noreferrer">
					{label("analysis")} →
				</a>
			</div>
			{band && <p className={styles.note}><b>{label("reference")}</b> {label(`${band}Advice`)}</p>}
		</> : <p role="status" className={styles.status}>{snapshot === undefined ? tr("common.loading") : label("unavailable")}</p>}
	</div>
}

export function MarketVolatility() {
	const [open, setOpen] = useState(true)
	const [asset, setAsset] = useState<Asset>("BTC")
	return <section className={styles.panel}>
		<button className={styles.header} aria-expanded={open} onClick={() => setOpen(!open)}>
			<b>{label("title")} <Info size={14} aria-hidden="true"><title>{label("method")}</title></Info></b><span>{label("horizon")}</span><ChevronDown size={16} />
		</button>
		{open && <AssetForecast asset={asset} choose={setAsset} />}
	</section>
}
