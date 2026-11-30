import { ArrowUpRight, Check, KeyRound, Trash2 } from "lucide-react"
import { BitcoinCircle, EthereumCircle, Hyperliquid, SolanaCircle } from "react-web3-icons"
import type { ReactNode } from "react"
import i18n from "../i18n"
import { tr } from "../api/client"
import { accessTime } from "../api/strategyAccess"
import type { Metrics } from "../model/types"
import { Button } from "./ui/button"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "./ui/tooltip"
import styles from "./StrategyCard.module.scss"

const metricNumber = (value?: number) => (value == null ? "—" : value.toFixed(2))

function MetricValue({
	label,
	value,
	fullValue = value,
	className,
}: {
	label: string
	value: string
	fullValue?: string
	className?: string
}) {
	return (
		<Tooltip delayDuration={0}>
			<TooltipTrigger asChild>
				<dd className={className} tabIndex={0} aria-label={`${label}: ${fullValue}`}>
					{value}
				</dd>
			</TooltipTrigger>
			<TooltipContent className={styles.metricTooltip}>{`${label}: ${fullValue}`}</TooltipContent>
		</Tooltip>
	)
}

function MetricLabel({ label, value }: { label: string; value: string }) {
	return (
		<Tooltip delayDuration={0}>
			<TooltipTrigger asChild>
				<dt tabIndex={0}>{label}</dt>
			</TooltipTrigger>
			<TooltipContent className={styles.metricTooltip}>{`${label}: ${value}`}</TooltipContent>
		</Tooltip>
	)
}

type StrategyCardProps = {
	equalHeight?: boolean
	fixedHeight?: boolean
	name: string
	description: string
	assets: string
	period: string
	metrics: Metrics
	status: "installed" | "available"
	/** Text of the status chip instead of installed/available (a custom strategy says "Custom"). */
	statusLabel?: string
	/**
	 * The strategy needs an agent redeem code, whether this account has unlocked it, and until when:
	 * an expiry with ``unlocked`` false is access that has lapsed.
	 */
	redeemCode?: { unlocked: boolean; expiresAt?: string | null }
	riskProfile?: string
	capacityUsd?: number
	installing?: boolean
	actionDisabled?: boolean
	actionLabel?: string
	detailLabel?: string
	onOpen?: () => void
	onInstall?: () => void
	onDetails?: () => void
	onAnalyze?: () => void
	onCardClick?: () => void
	onDelete?: () => void
	versionControl?: ReactNode
	tags?: ReactNode
	showReturn?: boolean
	catalogStyle?: boolean
	marketAssets?: string[]
	venues?: string[]
	/** What the listed exchanges mean, shown when hovering them; the plain list when omitted. */
	venuesHint?: string
	timeframe?: string
	evidence?: { closedPositions?: number | null; tradesPer30d?: number | null }
}

export function StrategyCard({
	equalHeight = false,
	fixedHeight = false,
	name,
	description,
	assets,
	period,
	metrics,
	status,
	statusLabel,
	redeemCode,
	riskProfile,
	capacityUsd,
	installing = false,
	actionDisabled = false,
	actionLabel,
	detailLabel,
	onOpen,
	onInstall,
	onDetails,
	onAnalyze,
	onCardClick,
	onDelete,
	versionControl,
	tags,
	showReturn = true,
	catalogStyle = false,
	marketAssets = [],
	venues = [],
	venuesHint,
	timeframe,
	evidence,
}: StrategyCardProps) {
	const riskLabel = riskProfile
		? tr("marketplace.risk", { value: tr(`marketplace.${riskProfile}`, { defaultValue: riskProfile }) })
		: undefined
	const capacityValue =
		capacityUsd == null
			? undefined
			: new Intl.NumberFormat(i18n.language, {
					style: "currency",
					currency: "USD",
					notation: "compact",
					maximumFractionDigits: 1,
				}).format(capacityUsd)
	const capacityLabel = capacityValue == null ? undefined : tr("marketplace.capacity", { value: capacityValue })
	const deleteLabel = tr("common.deleteItem", { name })
	const returnIsNegative = metrics.annualized_return_pct != null && metrics.annualized_return_pct < 0
	const sharpeIsNegative = metrics.sharpe != null && metrics.sharpe < 0
	const returnLabel = tr("marketplace.return")
	const drawdownLabel = tr("marketplace.drawdown")
	const sharpeLabel = tr("marketplace.sharpe")
	const fullReturnValue =
		metrics.annualized_return_pct == null ? "—" : `${metricNumber(metrics.annualized_return_pct)}%`
	const returnValue =
		catalogStyle && metrics.annualized_return_pct != null && Math.abs(metrics.annualized_return_pct) >= 1_000_000
			? `${new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 2 }).format(metrics.annualized_return_pct)}%`
			: fullReturnValue
	const drawdownValue = metrics.max_drawdown_pct == null ? "—" : `${metricNumber(metrics.max_drawdown_pct)}%`
	const sharpeValue = metricNumber(metrics.sharpe)
	const redeemLocked = Boolean(redeemCode && !redeemCode.unlocked)
	const redeemExpiry = redeemCode?.expiresAt ? accessTime(redeemCode.expiresAt) : ""
	const firstAsset = marketAssets[0]?.toUpperCase()
	const AssetIcon =
		firstAsset === "BTC"
			? BitcoinCircle
			: firstAsset === "ETH"
				? EthereumCircle
				: firstAsset === "SOL"
					? SolanaCircle
					: firstAsset === "HYPE"
						? Hyperliquid
						: null

	return (
		<TooltipProvider delayDuration={0}>
			<article
				className={`${styles.root} ${equalHeight ? styles.equalHeight : ""} ${fixedHeight ? styles.fixedHeight : ""} ${redeemCode ? styles.redeemCard : ""} ${catalogStyle ? styles.catalogCard : ""}`}
				role={onCardClick ? "button" : undefined}
				tabIndex={onCardClick ? 0 : undefined}
				aria-label={onCardClick ? `${tr("marketplace.viewDetails")}: ${name}` : undefined}
				onClick={(event) => {
					const control = event.target instanceof Element ? event.target.closest("button, a, [role='button']") : null
					if (onCardClick && (!control || control === event.currentTarget)) onCardClick()
				}}
				onKeyDown={(event) => {
					if (onCardClick && event.target === event.currentTarget && (event.key === "Enter" || event.key === " ")) {
						event.preventDefault()
						onCardClick()
					}
				}}
			>
				<header className={styles.header}>
					<div className={styles.statusRow}>
						<div className={styles.versionStatus}>
							{versionControl}
							<span className={status === "installed" ? styles.installed : styles.available}>
								{statusLabel ?? tr(`common.${status}`)}
							</span>
						</div>
						{redeemCode && (
							<div className={styles.accessBadges}>
								<span className={styles.redeemBadge}>
									{!catalogStyle && <KeyRound size={12} aria-hidden="true" />}
									{catalogStyle
										? tr(redeemCode.unlocked ? "marketplace.access.unlocked" : "marketplace.access.requiresRedeem")
										: tr("marketplace.access.badge")}
								</span>
								{redeemCode.unlocked && !catalogStyle && (
									<span className={styles.unlockedBadge}>
										<Check size={12} aria-hidden="true" />
										{tr("marketplace.access.unlocked")}
									</span>
								)}
							</div>
						)}
						{onDelete && (
							<Tooltip>
								<TooltipTrigger asChild>
									<Button
										className={styles.deleteButton}
										variant="ghost"
										size="icon"
										aria-label={deleteLabel}
										onClick={onDelete}
									>
										<Trash2 size={14} />
									</Button>
								</TooltipTrigger>
								<TooltipContent>{deleteLabel}</TooltipContent>
							</Tooltip>
						)}
					</div>
					<div>
						<h3 className={styles.title}>{name}</h3>
						<p className={styles.description}>{description}</p>
					</div>
				</header>
				<div className={styles.content}>
					<div className={styles.facts}>
						{assets && <span title={assets}>{assets}</span>}
						{catalogStyle && timeframe && <span title={timeframe}>{timeframe}</span>}
						{!catalogStyle && <span title={period}>{period}</span>}
						{riskLabel && (
							<span className={riskProfile === "aggressive" ? styles.riskAggressive : undefined}>{riskLabel}</span>
						)}
						{capacityLabel && !catalogStyle && <span className={styles.capacity}>{capacityLabel}</span>}
					</div>
					{catalogStyle && (marketAssets.length > 0 || venues.length > 0) && (
						<div className={styles.venue}>
							{firstAsset && (
								<span className={styles.assetIcon} aria-hidden="true">
									{AssetIcon ? <AssetIcon size={24} /> : firstAsset.slice(0, 2)}
								</span>
							)}
							{marketAssets.length > 0 && (
								<span className={styles.assetList} title={marketAssets.join(" · ")}>
									{marketAssets.join(" · ")}
								</span>
							)}
							{marketAssets.length > 0 && venues.length > 0 && <span aria-hidden="true"> · </span>}
							{venues.length > 0 && <span title={venuesHint}>{venues[0]}</span>}
							{venues.length > 1 && (
								<Tooltip>
									<TooltipTrigger asChild>
										<span
											className={styles.extraVenues}
											tabIndex={0}
											aria-label={`${venues.length - 1} ${tr("marketplace.moreVenues")}: ${venues.join(" · ")}`}
										>
											+{venues.length - 1}
										</span>
									</TooltipTrigger>
									<TooltipContent>{venuesHint ?? venues.join(" · ")}</TooltipContent>
								</Tooltip>
							)}
						</div>
					)}
					{tags && <div className={styles.tags}>{tags}</div>}
					<dl className={`${styles.metrics} ${showReturn ? styles.threeMetrics : styles.twoMetrics}`}>
						{showReturn && (
							<div>
								{!catalogStyle && <dt>{returnLabel}</dt>}
								<MetricValue
									label={returnLabel}
									value={returnValue}
									fullValue={fullReturnValue}
									className={
										metrics.annualized_return_pct == null
											? undefined
											: returnIsNegative
												? styles.negativeMetric
												: styles.positiveMetric
									}
								/>
								{catalogStyle && <MetricLabel label={returnLabel} value={fullReturnValue} />}
							</div>
						)}
						<div>
							{!catalogStyle && <dt>{sharpeLabel}</dt>}
							<MetricValue
								label={sharpeLabel}
								value={sharpeValue}
								className={sharpeIsNegative ? styles.negativeMetric : undefined}
							/>
							{catalogStyle && <MetricLabel label={sharpeLabel} value={sharpeValue} />}
						</div>
						<div>
							{!catalogStyle && <dt>{drawdownLabel}</dt>}
							<MetricValue label={drawdownLabel} value={drawdownValue} />
							{catalogStyle && <MetricLabel label={drawdownLabel} value={drawdownValue} />}
						</div>
					</dl>
					{catalogStyle && (
						<dl className={styles.details}>
							{capacityValue != null && (
								<div>
									<MetricLabel label={tr("marketplace.capacityCaption")} value={capacityValue} />
									<MetricValue label={tr("marketplace.capacityCaption")} value={capacityValue} />
								</div>
							)}
							{evidence?.closedPositions != null && (
								<div>
									<MetricLabel
										label={tr("marketplace.closedPositionsCaption")}
										value={new Intl.NumberFormat(i18n.language).format(evidence.closedPositions)}
									/>
									<MetricValue
										label={tr("marketplace.closedPositionsCaption")}
										value={new Intl.NumberFormat(i18n.language).format(evidence.closedPositions)}
									/>
								</div>
							)}
							{evidence?.tradesPer30d != null && (
								<div>
									<MetricLabel
										label={tr("marketplace.tradesPer30dCaption")}
										value={new Intl.NumberFormat(i18n.language, { maximumFractionDigits: 2 }).format(
											evidence.tradesPer30d,
										)}
									/>
									<MetricValue
										label={tr("marketplace.tradesPer30dCaption")}
										value={new Intl.NumberFormat(i18n.language, { maximumFractionDigits: 2 }).format(
											evidence.tradesPer30d,
										)}
									/>
								</div>
							)}
							{period && (
								<div>
									<MetricLabel label={tr("marketplace.periodCaption")} value={period} />
									<MetricValue label={tr("marketplace.periodCaption")} value={period} />
								</div>
							)}
						</dl>
					)}
				</div>
				{redeemLocked && !catalogStyle && (
					<p className={styles.redeemHint}>
						{redeemExpiry
							? tr("marketplace.access.expiredOn", { date: redeemExpiry })
							: tr("marketplace.access.agentHint")}
					</p>
				)}
				{redeemCode?.unlocked && redeemExpiry && (
					<p className={styles.redeemValid}>{tr("marketplace.access.validUntil", { date: redeemExpiry })}</p>
				)}
				<footer className={styles.footer}>
					{(onAnalyze || onDetails) && (
						<Button className={styles.secondaryAction} variant="outline" onClick={onAnalyze ?? onDetails}>
							{detailLabel ?? tr("marketplace.viewDetails")}
						</Button>
					)}
					{status === "installed" && !onInstall && !actionDisabled ? (
						<Button className={styles.primaryAction} onClick={onOpen}>
							{tr("marketplace.open")}
							{!catalogStyle && <ArrowUpRight size={14} />}
						</Button>
					) : (
						<Button
							className={`${styles.primaryAction} ${redeemLocked ? styles.redeemAction : ""}`}
							disabled={installing || actionDisabled}
							onClick={onInstall}
						>
							{installing ? tr("marketplace.updating") : (actionLabel ?? tr("marketplace.install"))}
							{!actionDisabled && !catalogStyle && <ArrowUpRight size={14} />}
						</Button>
					)}
				</footer>
			</article>
		</TooltipProvider>
	)
}
