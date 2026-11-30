// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { setSessionForTests } from "../../api/session"
import { stubOperations } from "../../test/operations"
import { StrategyRecommendationPage } from "./StrategyRecommendationPage"
import { recommendationErrorLabel } from "@algorover/ui-kit"

const card = (slug: string, role: "best_fit" | "safer" | "more_aggressive") => ({
	role,
	slug,
	version: "2.0.0",
	preset: "default",
	name: slug,
	summary: "summary",
	match_score: 80,
	risk_level: "balanced",
	matched_reasons: [],
	tradeoffs: [],
	warnings: [],
	strategy_profile: {
		assets: ["BTC"],
		capacity_usd: 100000,
		capacity_method: "publisher",
		capacity_as_of: "2026-01-01",
		benchmark_directionality: "long",
		required_leverage: 1,
	},
	evidence: {
		return_pct: 1,
		max_drawdown_pct: 2,
		sharpe: 1,
		median_holding_minutes: 60,
		trades_per_30d: 5,
		max_consecutive_losses: 2,
		worst_trade_pct: -1,
		closed_positions: 40,
		benchmark_start: "2025-01-01",
		benchmark_end: "2026-01-01",
	},
})
const finishWizard = () => {
	for (const label of [
		"Follow trends",
		"Close the same day",
		"Many small losses in a row",
		"Around $95K",
		"Long only, no leverage",
		"Up to $25K",
		"Majors such as BTC and ETH",
	])
		fireEvent.click(screen.getByText(label).closest("button")!)
	fireEvent.click(screen.getByRole("button", { name: "Find my matches" }))
}

afterEach(() => {
	cleanup()
	vi.restoreAllMocks()
	vi.unstubAllGlobals()
})

it("shows an eighth AI guidance step and sends the canonical seven-answer payload", async () => {
	let payload: Record<string, unknown> = {}
	stubOperations({
		"catalog.strategy.recommend": (args) => {
			payload = args
			throw new Error("catalog_coverage_insufficient")
		},
	})
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage installed={[]} onBack={() => undefined} onSelect={async () => undefined} />
		</LocaleProvider>,
	)
	expect(screen.getByRole("progressbar").getAttribute("aria-valuemax")).toBe("8")
	for (const label of [
		"Follow trends",
		"Close the same day",
		"Many small losses in a row",
		"Around $95K",
		"Long only, no leverage",
		"Up to $25K",
		"Majors such as BTC and ETH",
	])
		fireEvent.click(screen.getByText(label).closest("button")!)
	expect(screen.getByText("Step 8 of 8")).toBeTruthy()
	expect(screen.getByText("Your preferences are ready to match")).toBeTruthy()
	expect(
		screen.getByText("We'll compare your seven choices with published evidence and return three distinct strategies."),
	).toBeTruthy()
	expect(screen.getByText("Your preferences")).toBeTruthy()
	expect(screen.getAllByRole("listitem")).toHaveLength(7)
	expect(screen.queryByRole("textbox")).toBeNull()
	fireEvent.click(screen.getByRole("button", { name: "Find my matches" }))
	expect(
		await screen.findByText(
			"Not enough matching strategies are available yet. More strategies are coming; you can also adjust your trading mode or allocation and try again.",
		),
	).toBeTruthy()
	await waitFor(() =>
		expect(payload).toMatchObject({
			questionnaire_version: "2.0",
			profit_style: "trend",
			holding_period: "intraday",
			max_drawdown_pct: 5,
			locale: "en",
		}),
	)
	expect(Object.keys(payload).sort()).toEqual([
		"allocation_band",
		"holding_period",
		"locale",
		"max_drawdown_pct",
		"pain_point",
		"profit_style",
		"questionnaire_version",
		"trading_mode",
		"universe",
	])
})

it("opens an exact installed version without installing and preserves results on action failure", async () => {
	const host = stubOperations({
		"catalog.strategy.recommend": () => ({
			recommendation_id: "r1",
			fallbacks: [],
			cards: [card("alpha", "best_fit"), card("beta", "safer"), card("gamma", "more_aggressive")],
		}),
	})
	const onSelect = vi.fn(async () => {
		throw new Error("workspace unavailable")
	})
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage
				installed={[{ name: "alpha_local", marketplace: { slug: "alpha", version: "2.0.0" } }]}
				onBack={() => undefined}
				onSelect={onSelect}
			/>
		</LocaleProvider>,
	)
	finishWizard()
	expect(
		await screen.findAllByRole("article").then((items) => items.map((item) => item.querySelector("h3")?.textContent)),
	).toEqual(["beta", "alpha", "gamma"])
	fireEvent.click(await screen.findByRole("button", { name: "Open backtest" }))
	await waitFor(() =>
		expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ slug: "alpha", version: "2.0.0" }), "alpha_local"),
	)
	expect(await screen.findByText("workspace unavailable")).toBeTruthy()
	expect(screen.getByText("beta")).toBeTruthy()
	expect(host.operations()).toEqual(["catalog.strategy.recommend"])
	fireEvent.click(screen.getByRole("button", { name: "Change answers" }))
	expect(screen.getByText("Step 7 of 8")).toBeTruthy()
	expect(screen.getByRole("button", { name: /Majors such as BTC and ETH/ }).getAttribute("aria-pressed")).toBe("true")
})

it.each([
	["rate_limited", "Too many recommendation requests. Try again later."],
	["service_unavailable", "The recommendation service is temporarily unavailable. Try again later."],
	["invalid_argument", "Some choices are invalid. Go back and review your answers."],
	["owner_temporarily_unavailable", "We couldn't complete this recommendation. Please try again later."],
	["unknown_remote_detail", "We couldn't complete this recommendation. Please try again later."],
])("maps recommendation error %s without exposing the server message", async (code, expected) => {
	stubOperations({ "catalog.strategy.recommend": () => { throw new Error(code) } })
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage installed={[]} onBack={() => undefined} onSelect={async () => undefined} />
		</LocaleProvider>,
	)
	finishWizard()
	expect(await screen.findByText(expected)).toBeTruthy()
	expect(screen.queryByText("private upstream detail")).toBeNull()
})

it("shows a no-match message only for a confirmed coverage failure in every locale", () => {
	for (const locale of ["en", "ko", "zh-CN", "zh-TW"] as const) {
		const coverage = recommendationErrorLabel(locale, "CATALOG_COVERAGE_INSUFFICIENT")
		const unexpected = recommendationErrorLabel(locale, "VALIDATION_FAILED")
		expect(coverage).not.toBe(unexpected)
		expect(unexpected).not.toMatch(/More strategies are coming|更多策略敬请期待|更多策略敬請期待|더 많은 전략/)
	}
	expect(recommendationErrorLabel("zh-CN", "CATALOG_COVERAGE_INSUFFICIENT")).toContain(
		"暂未找到足够匹配的策略，更多策略敬请期待",
	)
	expect(recommendationErrorLabel("zh-CN", "VALIDATION_FAILED")).toBe("本次推荐暂未完成，请稍后重试。")
})

it("does not show raw request exceptions as recommendation errors", async () => {
	vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("private upstream detail") }))
	setSessionForTests("csrf-test")
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage installed={[]} onBack={() => undefined} onSelect={async () => undefined} />
		</LocaleProvider>,
	)
	finishWizard()
	expect(await screen.findByText("We couldn't complete this recommendation. Please try again later.")).toBeTruthy()
	expect(screen.queryByText("private upstream detail")).toBeNull()
})

it("keeps a wrapped Host internal failure distinct from catalog coverage", async () => {
	stubOperations({ "catalog.strategy.recommend": () => { throw new Error("owner_internal_failure") } })
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage installed={[]} onBack={() => undefined} onSelect={async () => undefined} />
		</LocaleProvider>,
	)
	finishWizard()
	expect(await screen.findByText("We couldn't complete this recommendation. Please try again later.")).toBeTruthy()
	expect(screen.queryByText(/More strategies are coming/)).toBeNull()
	expect(screen.queryByText("Runtime operation failed")).toBeNull()
})

it("shows the matches again when the user comes back from another section", async () => {
	const host = stubOperations({
		"catalog.strategy.recommend": () => ({
			recommendation_id: "r1",
			fallbacks: [],
			cards: [card("alpha", "best_fit"), card("beta", "safer"), card("gamma", "more_aggressive")],
		}),
	})
	await initializeI18n("en")
	const page = (
		<LocaleProvider initialLocale="en">
			<StrategyRecommendationPage installed={[]} onBack={() => undefined} onSelect={async () => undefined} />
		</LocaleProvider>
	)
	render(page)
	finishWizard()
	expect(await screen.findAllByRole("article")).toHaveLength(3)
	cleanup()

	render(page)
	expect(await screen.findAllByRole("article")).toHaveLength(3)
	expect(host.calls.filter((call) => call.operation === "catalog.strategy.recommend")).toHaveLength(1)
})
