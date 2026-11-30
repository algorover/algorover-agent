import { useEffect, useMemo, useRef, useState } from "react"
import { createChart, CrosshairMode, LineStyle, type IChartApi, type ISeriesApi, type LineData, type Time } from "lightweight-charts"
import { RotateCcw, ZoomIn } from "lucide-react"
import { useTranslation } from "react-i18next"
import { themeColor, useTheme } from "@/app/theme"
import { prepareChartData } from "./chartData"
import "./performance.scss"

type Point = { timestamp: string; close: number }
type Position = { instrument_id?: string; ts_opened?: string; ts_closed?: string; avg_px_open?: string; avg_px_close?: string; entry?: string }
type Market = { instrument_id: string; series: Point[] }
type EquityPoint = { timestamp: string; equity: number }
type Props = { equity: EquityPoint[]; markets: Market[]; positions: Position[] }
type ChartRange = "ALL" | "365" | "90" | "30" | "15"

function chartColors() {
  const positive = themeColor("positive")
  return {
    background: themeColor("surface"),
    text: themeColor("text-muted"),
    grid: themeColor("divider"),
    line: themeColor("control-border"),
    // The equity curve is a gain/loss line: positive color, area fading 20% to 2.5% of the same color.
    equity: positive,
    equityFill: withAlpha(positive, 0.2),
    equityFillEnd: withAlpha(positive, 0.025),
    long: positive,
    short: themeColor("negative"),
    exit: themeColor("text-secondary"),
    // Market lines mark instruments, not rises or falls.
    markets: ["brand-text", "chart-2", "chart-3", "chart-4", "chart-5", "chart-6"].map(themeColor),
  }
}
function withAlpha(hex: string, alpha: number) {
  const digits = hex.replace("#", "")
  const full = digits.length === 3 ? [...digits].map((digit) => digit + digit).join("") : digits
  const [r, g, b] = [0, 2, 4].map((start) => parseInt(full.slice(start, start + 2), 16))
  return `rgba(${r}, ${g}, ${b}, ${alpha})`
}
const epoch = (timestamp: string) => Math.floor(new Date(timestamp).getTime() / 1000) as Time

export function chartOptions(container: HTMLElement, colors = chartColors()) {
  return { width: Math.max(container.clientWidth, 260), height: Math.max(container.clientHeight, 220), layout: { background: { color: colors.background }, textColor: colors.text, fontFamily: "Inter, ui-sans-serif, system-ui, sans-serif", fontSize: 12 }, grid: { vertLines: { color: colors.grid }, horzLines: { color: colors.grid } }, rightPriceScale: { borderColor: colors.line, minimumWidth: 64 }, timeScale: { borderColor: colors.line, timeVisible: true, secondsVisible: false, rightOffset: 4, barSpacing: 7, minBarSpacing: 0.01 }, crosshair: { mode: CrosshairMode.Normal, vertLine: { color: colors.line, style: LineStyle.Dashed, labelBackgroundColor: colors.line }, horzLine: { color: colors.line, style: LineStyle.Dashed, labelBackgroundColor: colors.line } }, handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false }, handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: false, axisDoubleClickReset: true } }
}
function rangeFor(days: number, latest: Time) { return { from: (Number(latest) - days * 86_400) as Time, to: latest } }

export function PerformanceCharts({ equity, markets, positions }: Props) {
  const { t, i18n } = useTranslation()
  const theme = useTheme()
  const pricesRef = useRef<HTMLDivElement>(null), equityRef = useRef<HTMLDivElement>(null)
  const chartsRef = useRef<{ price?: IChartApi; equity?: IChartApi; syncing: boolean }>({ syncing: false })
  const [range, setRange] = useState<ChartRange>("ALL")
  const chartData = useMemo(() => prepareChartData(equity, markets), [equity, markets])
  const marketData = chartData.markets
  const latestTime = marketData.flatMap((market) => market.points).at(-1)?.time
  const applyRange = (value: ChartRange, price = chartsRef.current.price, pnl = chartsRef.current.equity) => { setRange(value); if (!price || !pnl || !latestTime || value === "ALL") { price?.timeScale().fitContent(); pnl?.timeScale().fitContent(); return }; const visible = rangeFor(Number(value), latestTime); price.timeScale().setVisibleRange(visible); pnl.timeScale().setVisibleRange(visible) }
  const resetView = () => { chartsRef.current.price?.priceScale("right").applyOptions({ autoScale: true }); chartsRef.current.equity?.priceScale("right").applyOptions({ autoScale: true }); applyRange("ALL") }

  useEffect(() => {
    const priceContainer = pricesRef.current, pnlContainer = equityRef.current
    if (!priceContainer || !pnlContainer || !marketData.length || !chartData.equity.length) return
    const colors = chartColors()
    const priceChart = createChart(priceContainer, chartOptions(priceContainer, colors)), pnlChart = createChart(pnlContainer, chartOptions(pnlContainer, colors))
    chartsRef.current = { price: priceChart, equity: pnlChart, syncing: false }
    const seriesByInstrument = new Map<string, ISeriesApi<"Line">>()
    for (const [index, market] of marketData.entries()) { const series = priceChart.addLineSeries({ color: colors.markets[index % colors.markets.length], lineWidth: 2, title: markets.length === 1 ? market.instrument : `${market.instrument} · ${t("charts.index")}`, lastValueVisible: true, priceLineVisible: false }); series.setData(market.points as LineData[]); seriesByInstrument.set(market.instrument, series) }
    for (const [instrument, series] of seriesByInstrument) {
      const markers = positions.filter((position) => position.instrument_id === instrument).flatMap((position) => {
        const openTime = position.ts_opened ? Number(epoch(position.ts_opened)) : NaN
        const closeTime = position.ts_closed ? Number(epoch(position.ts_closed)) : NaN
        const open = position.avg_px_open && Number.isFinite(openTime) ? [{ time: openTime as Time, position: position.entry === "SELL" ? "aboveBar" as const : "belowBar" as const, color: position.entry === "SELL" ? colors.short : colors.long, shape: position.entry === "SELL" ? "arrowDown" as const : "arrowUp" as const }] : []
        const close = position.avg_px_close && Number.isFinite(closeTime) ? [{ time: closeTime as Time, position: "inBar" as const, color: colors.exit, shape: "circle" as const }] : []
        return [...open, ...close]
      }).sort((a, b) => Number(a.time) - Number(b.time)); series.setMarkers(markers)
    }
    const equitySeries = pnlChart.addAreaSeries({ lineColor: colors.equity, topColor: colors.equityFill, bottomColor: colors.equityFillEnd, lineWidth: 2, title: t("charts.equity"), priceLineVisible: false }); equitySeries.setData(chartData.equity as LineData[])
    const sync = (target: IChartApi) => (visible: { from: Time; to: Time } | null) => { if (!visible || chartsRef.current.syncing) return; chartsRef.current.syncing = true; target.timeScale().setVisibleRange(visible); chartsRef.current.syncing = false }
    priceChart.timeScale().subscribeVisibleTimeRangeChange(sync(pnlChart)); pnlChart.timeScale().subscribeVisibleTimeRangeChange(sync(priceChart)); priceChart.timeScale().fitContent(); pnlChart.timeScale().fitContent()
    const observer = new ResizeObserver(() => { priceChart.applyOptions({ width: Math.max(priceContainer.clientWidth, 260), height: Math.max(priceContainer.clientHeight, 220) }); pnlChart.applyOptions({ width: Math.max(pnlContainer.clientWidth, 260), height: Math.max(pnlContainer.clientHeight, 220) }) }); observer.observe(priceContainer); observer.observe(pnlContainer)
    return () => { observer.disconnect(); priceChart.remove(); pnlChart.remove() }
  }, [marketData, markets, positions, chartData.equity, i18n.language, t, theme])
  if (!chartData.equity.length || !marketData.length) return <div className="empty">{t("charts.empty")}</div>
  return <div className="performance-charts"><div className="chart-toolbar"><div className="chart-controls">{(["15", "30", "90", "365", "ALL"] as const).map((value) => <button key={value} className={range === value ? "selected" : ""} onClick={() => applyRange(value)}>{value === "ALL" ? t("charts.all") : t("charts.days", { count: Number(value) })}</button>)}<button className="chart-icon" onClick={resetView} title={t("charts.resetTitle")} aria-label={t("charts.reset")}><RotateCcw size={14} /></button></div></div><div className="chart-help"><span><ZoomIn size={13} /> {t("charts.help")}</span><span><i className="long" /> {t("charts.long")} <i className="short" /> {t("charts.short")} <i className="exit" /> {t("charts.exit")}</span></div><div className="tv-pane" ref={pricesRef} /><div className="equity-label"><span>{t("charts.equity")}</span><span>{t("charts.linked")}</span></div><div className="tv-pane equity-pane" ref={equityRef} /></div>
}
