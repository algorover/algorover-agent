import { questionKeys, questionValues, questionnaireVersions } from "./strategyTaxonomy.generated"
import { Check, ChevronLeft, Sparkles } from "lucide-react"
import { useState } from "react"
import { useRemembered } from "../../app/viewMemory"
import { errorMessage } from "../../api/client"
import { callOperation, OperationError } from "../../api/operations"
import { behaviorErrorCode, behaviorTag } from "../../api/behaviorTag"
import { Button } from "../../components/ui/button"
import i18n from "../../i18n"
import { useLocale } from "../../i18n/LocaleProvider"
import { RecommendationCard, orderRecommendationCards, recommendationErrorLabel } from "@algorover/ui-kit"
import { recommendationCopy, type RecommendationLocale } from "./recommendationCopy"
import styles from "./StrategyRecommendationPage.module.scss"
import "./recommendations.scss"

export type LocalStrategy = { name: string; marketplace?: { slug?: string; version?: string } | null }
export type RecommendationCard = {
	role: "best_fit" | "safer" | "more_aggressive"
	slug: string
	version: string
	preset: string
	name: string
	summary: string
	match_score: number
	risk_level: string
	matched_reasons: string[]
	tradeoffs: string[]
	warnings: string[]
	strategy_profile: {
		assets: string[]
		capacity_usd: number
		capacity_method: string
		capacity_as_of: string
		benchmark_directionality: string
		required_leverage: number
	}
	evidence: {
		return_pct: number
		max_drawdown_pct: number
		sharpe: number
		median_holding_minutes: number
		trades_per_30d: number
		max_consecutive_losses: number
		worst_trade_pct: number
		closed_positions: number
		benchmark_start: string
		benchmark_end: string
	}
}
type RecommendationResponse = { recommendation_id: string; cards: RecommendationCard[]; fallbacks: string[] }
type Answers = {
	profit_style?: string
	holding_period?: string
	pain_point?: string
	max_drawdown_pct?: number
	trading_mode?: string
	allocation_band?: string
	universe?: string
}

const keys = questionKeys
const values: ReadonlyArray<ReadonlyArray<string | number>> = keys.map((key) => questionValues[key])
const tr = (key: string) => i18n.t(key)
const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === "object" && value !== null && !Array.isArray(value)

export function StrategyRecommendationPage({
	installed,
	onBack,
	onSelect,
}: {
	installed: LocalStrategy[]
	onBack: () => void
	onSelect: (card: RecommendationCard, installedName?: string) => Promise<void>
}) {
	const { resolvedLocale } = useLocale()
	const locale = (resolvedLocale in recommendationCopy ? resolvedLocale : "en") as RecommendationLocale
	const copy = recommendationCopy[locale]
	// Remembered across sections and reloads: how far the questionnaire got, its answers and the cards it returned.
	const [step, setStep] = useRemembered("marketplace.match.step", 0,
		(value) => Number.isInteger(value) && (value as number) >= 0 && (value as number) <= keys.length)
	const [answers, setAnswers] = useRemembered<Answers>("marketplace.match.answers", {}, isRecord)
	const [result, setResult] = useRemembered<RecommendationResponse | null>("marketplace.match.result", null,
		(value) => isRecord(value) && Array.isArray(value.cards) && value.cards.length === 3)
	const [loading, setLoading] = useState(false)
	const [error, setError] = useState("")
	const [actionError, setActionError] = useState("")
	const [installingKey, setInstallingKey] = useState("")
	const totalSteps = keys.length + 1
	const isAiGuidance = step === keys.length
	const question = isAiGuidance ? null : copy.questions[step]
	const selectedPreferences = keys.flatMap((key, questionIndex) => {
		const selectedValue = answers[key]
		const optionIndex = values[questionIndex].findIndex((value) => value === selectedValue)
		const option = copy.questions[questionIndex]?.options[optionIndex]
		return option ? [option.label] : []
	})
	const choose = (index: number) => {
		const key = keys[step]
		if (!key) return
		setAnswers((current) => ({ ...current, [key]: values[step][index] }))
		setStep(step + 1)
	}
	const submit = async () => {
		if (keys.some((key) => answers[key] == null) || loading) return
		setLoading(true)
		setError("")
		const startedAt = performance.now()
		try {
			let body: RecommendationResponse
			try {
				body = await callOperation<RecommendationResponse>("catalog.strategy.recommend",
					{ questionnaire_version: questionnaireVersions[0], ...answers, locale })
			} catch (failure) {
				setError(recommendationErrorLabel(locale, failure instanceof OperationError ? failure.code.toUpperCase() : ""))
				return
			}
			if (!Array.isArray(body.cards) || body.cards.length !== 3 || new Set(body.cards.map((card) => card.slug)).size !== 3) {
				setError(tr("marketplace.recommendError"))
				return
			}
			setResult(body)
			behaviorTag({
				event: "recommendation_completed",
				payload: {
					questionnaire_version: questionnaireVersions[0],
					recommendation_id: body.recommendation_id,
					card_count: body.cards.length,
					success: true,
					duration_ms: Math.round(performance.now() - startedAt),
				},
			})
		} catch {
			setError(tr("marketplace.recommendError"))
		} finally {
			setLoading(false)
		}
	}
	const select = async (card: RecommendationCard) => {
		const exact = installed.find(
			(item) => item.marketplace?.slug === card.slug && item.marketplace.version === card.version,
		)
		const key = `${card.slug}@${card.version}`
		setInstallingKey(key)
		setActionError("")
		const startedAt = performance.now()
		try {
			await onSelect(card, exact?.name)
			if (!exact)
				behaviorTag({
					event: "strategy_install_success",
					payload: {
						strategy_id: card.slug,
						strategy_version: card.version,
						strategy_name: card.name,
						source: "recommendation",
						success: true,
						duration_ms: Math.round(performance.now() - startedAt),
					},
				})
		} catch (error) {
			if (!exact)
				behaviorTag({
					event: "strategy_install_failure",
					payload: {
						strategy_id: card.slug,
						strategy_version: card.version,
						strategy_name: card.name,
						source: "recommendation",
						success: false,
						duration_ms: Math.round(performance.now() - startedAt),
						error_code: behaviorErrorCode(error),
					},
				})
			// Operation failures carry a code: show its text, never the code itself.
			setActionError(error instanceof OperationError ? errorMessage(error, tr("marketplace.installError"))
				: error instanceof Error ? error.message : tr("marketplace.installError"))
		} finally {
			setInstallingKey("")
		}
	}
	const edit = () => {
		setResult(null)
		setError("")
		setStep(keys.length - 1)
	}
	return (
		<section className="recommendation-page">
			<button className="back-link" disabled={Boolean(installingKey)} onClick={onBack}>
				<ChevronLeft size={15} />
				{tr("marketplace.backToMarketplace")}
			</button>
			{!result && (
				<div className={`recommendation-wizard ${isAiGuidance ? styles.finalWizard : ""}`}>
					<div
						className={`recommend-progress-bar ${isAiGuidance ? styles.finalProgress : ""}`}
						role="progressbar"
						aria-valuemin={1}
						aria-valuemax={totalSteps}
						aria-valuenow={step + 1}
						aria-label={copy.progress.replace("{{step}}", String(step + 1))}
					>
						<i style={{ width: `${((step + 1) / totalSteps) * 100}%` }} />
					</div>
					{!isAiGuidance && (
						<>
							<p className="eyebrow" aria-current="step">
								{copy.progress.replace("{{step}}", String(step + 1))}
							</p>
							<h2>{question?.title}</h2>
							<p className="recommend-copy">{question?.hint}</p>
						</>
					)}
					{!isAiGuidance && question && (
						<div className="choice-grid">
							{question.options.map((option, index) => (
								<button
									key={option.label}
									aria-pressed={answers[keys[step]] === values[step][index]}
									onClick={() => choose(index)}
								>
									<b>{option.label}</b>
									<span>{option.hint}</span>
								</button>
							))}
						</div>
					)}
					{isAiGuidance && (
						<div className={styles.finalStep}>
							<div className={styles.finalIntro}>
								<p className={styles.stepLabel} aria-current="step">
									{copy.progress.replace("{{step}}", String(step + 1))}
								</p>
								<h2>{copy.aiTitle}</h2>
								<p className={styles.finalHint}>{copy.aiHint}</p>
							</div>
							<div className={styles.reviewPanel}>
								<span className={styles.completionIcon} aria-hidden="true"><Check size={18} /></span>
								<div className={styles.reviewContent}>
									<p className={styles.reviewTitle}>{copy.reviewTitle}</p>
									<ul className={styles.preferenceList}>
										{selectedPreferences.map((preference) => <li key={preference}>{preference}</li>)}
									</ul>
								</div>
							</div>
							<div className={styles.finalActions}>
								<Button
									className={styles.primaryAction}
									disabled={answers.universe == null || loading}
									onClick={() => void submit()}
								>
									<Sparkles size={16} />
									{loading ? copy.finding : copy.submit}
								</Button>
								<button className={styles.secondaryAction} disabled={loading} onClick={() => setStep(step - 1)}>
									<ChevronLeft size={15} />
									{copy.back}
								</button>
							</div>
						</div>
					)}
					{step > 0 && !isAiGuidance && (
						<button className="back-link" disabled={loading} onClick={() => setStep(step - 1)}>
							<ChevronLeft size={15} />
							{copy.back}
						</button>
					)}
					{error && (
						<div className="recommend-error" role="alert">
							{error}
						</div>
					)}
				</div>
			)}
			{result && (
				<>
					<p className="eyebrow">{tr("marketplace.matcher")}</p>
					<h2>{copy.results}</h2>
					<p className="recommend-copy">{copy.resultIntro}</p>
					{actionError && (
						<div className="recommend-error" role="alert">
							{actionError}
						</div>
					)}
					<div className="recommendation-cards">
						{orderRecommendationCards(result.cards).map((card) => {
							const exact = installed.find(
								(item) => item.marketplace?.slug === card.slug && item.marketplace.version === card.version,
							)
							const older = !exact && installed.some((item) => item.marketplace?.slug === card.slug)
							const busy = installingKey === `${card.slug}@${card.version}`
							const label = exact
								? tr("marketplace.openBacktest")
								: older
									? i18n.t("marketplace.updateAndBacktest", { version: card.version })
									: tr("marketplace.installAndBacktest")
							return (
								<RecommendationCard
									key={`${card.slug}@${card.version}`}
									card={card}
									locale={locale}
									actions={
										<Button
											variant={card.role === "best_fit" ? "default" : "outline"}
											disabled={Boolean(installingKey)}
											aria-busy={busy}
											onClick={() => void select(card)}
										>
											{busy ? copy.installing : label}
										</Button>
									}
								/>
							)
						})}
					</div>
					{result.fallbacks.includes("LIMITED_ROLE_DIFFERENTIATION") && (
						<p className="recommend-warning">{copy.limitedDifference}</p>
					)}
					<p className="recommend-disclaimer">{copy.disclaimer}</p>
					<button className="back-link" disabled={Boolean(installingKey)} onClick={edit}>
						<ChevronLeft size={15} />
						{copy.retry}
					</button>
				</>
			)}
		</section>
	)
}
