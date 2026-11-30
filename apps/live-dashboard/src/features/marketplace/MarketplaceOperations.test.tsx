// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "@/i18n"
import { accessTime } from "@/api/strategyAccess"
import { copyText } from "@/lib/clipboard"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { ToastProvider } from "../../components/ui/toast"
import { accepted, failed, stubOperations } from "../../test/operations"
import { MarketplaceOperations } from "./MarketplaceOperations"

vi.mock("@/lib/clipboard", () => ({ copyText: vi.fn().mockResolvedValue(true) }))

type Args = Record<string, unknown>
const query = (args: Args) => {
	const params = new URLSearchParams({ q: String(args.query ?? ""), venue: String(args.venue ?? ""),
		page: String(args.page ?? 1), page_size: String(args.page_size ?? 15) })
	if (args.sort) params.set("sort", String(args.sort))
	return `browse?${params}`
}
const catalog = (page: (args: Args) => unknown, handlers: Record<string, (args: Args) => unknown> = {}) => {
	const requests: string[] = []
	stubOperations({ "catalog.strategy.browse": (args) => { requests.push(query(args)); return page(args) }, ...handlers })
	return requests
}

const renderMarketplace = async () => {
	await initializeI18n("en")
	render(
		<LocaleProvider initialLocale="en">
			<ToastProvider>
				<MarketplaceOperations
					installed={[]}
					onInstalled={() => undefined}
					onOpenStrategies={() => undefined}
					onOpenRecommendations={() => undefined}
				/>
			</ToastProvider>
		</LocaleProvider>,
	)
}
const strategy = (slug: string) => ({ slug, name: slug.toUpperCase(), version: "1.0.0", summary: slug })
const unreachable = () => failed("service_unavailable", { retry_safe: true })

describe("MarketplaceOperations", () => {
	beforeEach(() => {
		localStorage.clear()
		vi.mocked(copyText).mockResolvedValue(true)
	})

	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("offers an update when static content changes under the same version label", async () => {
    catalog(() => ({
      strategies: [{ slug: "sample", name: "Sample", version: "1.0.0", content_sha256: "b".repeat(64), summary: "Updated", deployable_venues: ["OKX"] }],
      total: 1, page: 1, page_size: 15,
    }))
    await initializeI18n("en")
    render(<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
      installed={[{ name: "sample", display_name: "Sample", content_locale: "en", presets: ["default"], marketplace: { slug: "sample", version: "1.0.0", content_sha256: "a".repeat(64) } }]}
      onInstalled={() => undefined} onOpenStrategies={() => undefined} onOpenRecommendations={() => undefined}
    /></ToastProvider></LocaleProvider>)
    expect(await screen.findByRole("button", { name: "Update strategy" })).toBeTruthy()
  })

	it("automatically applies sort and debounced query changes from the first page", async () => {
		const requests = catalog((args) => ({ strategies: [], total: 60, page: args.page, page_size: 15 }))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		await waitFor(() =>
			expect(
				requests.some(
					(url) => url.includes("sort=return") && url.includes("page=1") && url.includes("page_size=15"),
				),
			).toBe(true),
		)
		fireEvent.click(screen.getByRole("button", { name: "Next" }))
		await waitFor(() =>
			expect(requests.some((url) => url.includes("sort=return") && url.includes("page=2"))).toBe(true),
		)

		fireEvent.pointerDown(screen.getByRole("button", { name: "Sort strategies" }), { button: 0, ctrlKey: false })
		fireEvent.click(screen.getByRole("menuitemradio", { name: "Lowest maximum drawdown" }))
		await waitFor(() =>
			expect(requests.some((url) => url.includes("sort=drawdown") && url.includes("page=1"))).toBe(true),
		)

		const requestCount = requests.length
		const search = screen.getByPlaceholderText("Search strategy")
		fireEvent.change(search, { target: { value: "eth" } })
		fireEvent.change(search, { target: { value: "ethereum" } })
		expect(requests).toHaveLength(requestCount)
		await waitFor(() =>
			expect(
				requests.some((url) => url.includes("q=ethereum") && url.includes("sort=drawdown") && url.includes("page=1")),
			).toBe(true),
		)
		expect(requests.some((url) => url.includes("q=eth&"))).toBe(false)
	})

	it("retries a retry-safe catalog failure once by itself", async () => {
		let calls = 0
		const requests = catalog(() => ++calls === 1 ? unreachable() : { strategies: [strategy("macd")], total: 1, page: 1, page_size: 15 })
		await renderMarketplace()

		expect(await screen.findByText("MACD", {}, { timeout: 3000 })).toBeTruthy()
		expect(requests).toHaveLength(2)
		expect(screen.queryByRole("alert")).toBeNull()
	})

	it("names the wait of a rate limit, keeps the last results and does not ask again by itself", async () => {
		let limited = false
		const requests = catalog((args) => limited
			? failed("rate_limited", { retry_safe: true, parameters: { retry_after: 41 } })
			: { strategies: [strategy(String(args.query) || "macd")], total: 1, page: 1, page_size: 15 })
		await renderMarketplace()
		expect(await screen.findByText("MACD")).toBeTruthy()

		limited = true
		fireEvent.change(screen.getByPlaceholderText("Search strategy"), { target: { value: "rsi" } })
		const alert = await screen.findByRole("alert", {}, { timeout: 3000 })
		expect(alert.textContent).toContain("Too many requests. Retry after 41 seconds.")
		expect(alert.textContent).toContain("The results below are from the last successful load.")
		expect(requests.filter((url) => url.includes("q=rsi"))).toHaveLength(1)
		expect(screen.getByText("MACD")).toBeTruthy()
	})

	it("keeps the last results and offers a retry when a search cannot reach the Marketplace", async () => {
		let reachable = true
		const requests = catalog((args) => {
			if (!reachable) return unreachable()
			const slug = String(args.query) || "macd"
			return { strategies: [strategy(slug)], total: 1, page: 1, page_size: 15 }
		})
		await renderMarketplace()
		expect(await screen.findByText("MACD")).toBeTruthy()

		reachable = false
		fireEvent.change(screen.getByPlaceholderText("Search strategy"), { target: { value: "rsi" } })
		const alert = await screen.findByRole("alert", {}, { timeout: 3000 })
		expect(alert.textContent).toContain("Could not reach the marketplace service.")
		expect(alert.textContent).toContain("The results below are from the last successful load.")
		expect(requests.filter((url) => url.includes("q=rsi"))).toHaveLength(2)
		expect(screen.getByText("MACD")).toBeTruthy()
		expect(screen.queryByText(/No strategies match/)).toBeNull()
		expect(screen.getByText("1 strategies · Page 1 of 1")).toBeTruthy()

		reachable = true
		fireEvent.click(within(alert).getByRole("button", { name: "Retry" }))
		expect(await screen.findByText("RSI")).toBeTruthy()
		expect(screen.queryByRole("alert")).toBeNull()
	})

	it("tells a failed first load apart from an empty result and does not claim zero strategies", async () => {
		const requests = catalog(() => { throw new Error("owner_internal_failure") })
		await renderMarketplace()

		const alert = await screen.findByRole("alert")
		expect(alert.textContent).toContain("AlgoRover")
		expect(alert.textContent).not.toContain("last successful load")
		expect(requests).toHaveLength(1)
		expect(screen.queryByText(/No strategies match/)).toBeNull()
		expect(screen.queryByRole("navigation", { name: "Marketplace pages" })).toBeNull()
	})

	it("does not blame the network for a failure that retrying cannot fix", async () => {
		const requests = catalog(() => failed("service_unavailable"))
		await renderMarketplace()

		const alert = await screen.findByRole("alert")
		expect(alert.textContent).toContain("The local service is unavailable.")
		expect(alert.textContent).not.toContain("Could not reach")
		expect(requests).toHaveLength(1)
	})

	it("shows no results only when the catalog answered with none", async () => {
		catalog(() => ({ strategies: [], total: 0, page: 1, page_size: 15 }))
		await renderMarketplace()

		expect(await screen.findByText(/No strategies match/)).toBeTruthy()
		expect(screen.queryByRole("alert")).toBeNull()
	})

	it("explains a search for an exchange name instead of leaving an unexplained empty page", async () => {
		// The Host names the exchange when the search words are one the catalog cannot answer for.
		const requests = catalog((args) => args.query === "bybit"
			? { strategies: [], total: 0, page: 1, page_size: 15, query_venue: "BYBIT" }
			: { strategies: [strategy("alpha")], total: 1, page: 1, page_size: 15 })
		await renderMarketplace()
		expect(await screen.findByText("ALPHA")).toBeTruthy()
		expect(screen.queryByRole("note")).toBeNull()

		fireEvent.change(screen.getByRole("searchbox"), { target: { value: "bybit" } })
		fireEvent.click(screen.getByRole("button", { name: "Search" }))
		const notice = await screen.findByRole("note")
		expect(notice.textContent).toContain("The Marketplace does not filter by exchange.")
		expect(notice.textContent).toContain("may still run on BYBIT")
		expect(screen.getByText(/No strategies match/)).toBeTruthy()
		expect(requests.at(-1)).toContain("q=bybit")

		// Another search answers without the field: the notice goes away with it.
		fireEvent.change(screen.getByRole("searchbox"), { target: { value: "alpha" } })
		fireEvent.click(screen.getByRole("button", { name: "Search" }))
		await waitFor(() => expect(screen.queryByRole("note")).toBeNull())
		expect(screen.getByText("ALPHA")).toBeTruthy()
	})

	it("does not resend a search that is already on its way", async () => {
		let answer: (value: unknown) => void = () => undefined
		const requests = catalog(() => new Promise((resolve) => { answer = resolve }))
		await renderMarketplace()
		await waitFor(() => expect(requests).toHaveLength(1))

		fireEvent.click(screen.getByRole("button", { name: "Search" }))
		fireEvent.click(screen.getByRole("button", { name: "Search" }))
		expect(requests).toHaveLength(1)
		answer({ strategies: [strategy("macd")], total: 1, page: 1, page_size: 15 })
		expect(await screen.findByText("MACD")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Search" }))
		await waitFor(() => expect(requests).toHaveLength(2))
	})

	it("navigates with first, nearby pages, last, and a clamped integer jump", async () => {
		const requests = catalog((args) => ({ strategies: [], total: 1_500, page: args.page, page_size: args.page_size }))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		await screen.findByText("1,500 strategies · Page 1 of 100")
		expect((screen.getByRole("combobox", { name: "Items per page" }) as HTMLSelectElement).value).toBe("15")
		expect(requests.some((url) => url.includes("page=1") && url.includes("page_size=15"))).toBe(true)
		expect(screen.getAllByRole("button", { name: /^Page \d+$/ })).toHaveLength(5)
		fireEvent.click(screen.getByRole("button", { name: "Last" }))
		expect(await screen.findByText("1,500 strategies · Page 100 of 100")).toBeTruthy()
		fireEvent.change(screen.getByRole("combobox", { name: "Items per page" }), { target: { value: "50" } })
		expect(await screen.findByText("1,500 strategies · Page 1 of 30")).toBeTruthy()
		expect(requests.some((url) => url.includes("page=1") && url.includes("page_size=50"))).toBe(true)
		expect(localStorage.getItem("algorover.marketplace.page-size")).toBe("50")
		fireEvent.click(screen.getByRole("button", { name: "Last" }))
		expect(await screen.findByText("1,500 strategies · Page 30 of 30")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "First" }))
		expect(await screen.findByText("1,500 strategies · Page 1 of 30")).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Page 3" }))
		expect(await screen.findByText("1,500 strategies · Page 3 of 30")).toBeTruthy()
		fireEvent.pointerDown(screen.getByRole("button", { name: "Sort strategies" }), { button: 0, ctrlKey: false })
		fireEvent.click(screen.getByRole("menuitemradio", { name: "Lowest maximum drawdown" }))
		expect(await screen.findByText("1,500 strategies · Page 1 of 30")).toBeTruthy()
		expect(
			requests.some((url) => url.includes("sort=drawdown") && url.includes("page=1") && url.includes("page_size=50")),
		).toBe(true)

		const jump = screen.getByRole("spinbutton", { name: "Jump to page" })
		fireEvent.change(jump, { target: { value: "17" } })
		fireEvent.submit(jump.closest("form")!)
		expect(await screen.findByText("1,500 strategies · Page 17 of 30")).toBeTruthy()
		fireEvent.change(jump, { target: { value: "999" } })
		fireEvent.submit(jump.closest("form")!)
		expect(await screen.findByText("1,500 strategies · Page 30 of 30")).toBeTruthy()
		expect(requests.some((url) => url.includes("page=17") && url.includes("page_size=50"))).toBe(true)
	})

	it("restores the selected Marketplace page size after a browser reload", async () => {
		localStorage.setItem("algorover.marketplace.page-size", "100")
		const requests = catalog((args) => ({ strategies: [], total: 1_500, page: args.page, page_size: args.page_size }))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		expect(await screen.findByText("1,500 strategies · Page 1 of 15")).toBeTruthy()
		expect((screen.getByRole("combobox", { name: "Items per page" }) as HTMLSelectElement).value).toBe("100")
		expect(requests.some((url) => url.includes("page=1") && url.includes("page_size=100"))).toBe(true)
	})

	it("falls back to the default Marketplace page size for an invalid stored value", async () => {
		localStorage.setItem("algorover.marketplace.page-size", "25")
		const requests = catalog(() => ({ strategies: [], total: 30, page: 1, page_size: 15 }))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		expect(await screen.findByText("30 strategies · Page 1 of 2")).toBeTruthy()
		expect((screen.getByRole("combobox", { name: "Items per page" }) as HTMLSelectElement).value).toBe("15")
		expect(requests.some((url) => url.includes("page_size=15"))).toBe(true)
	})

	it("opens the installed current version and preserves the update action for an older local version", async () => {
		catalog(() => ({
							strategies: [
								{
									slug: "installed-sample",
									version: "1.0.0",
									name: "Installed Sample",
									summary: "Already installed strategy",
								},
								{
									slug: "update-sample",
									version: "2.0.0",
									name: "Update Sample",
									summary: "Newer marketplace version",
								},
							],
							total: 30,
							page: 1,
							page_size: 15,
						}))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[
							{
								name: "installed_sample",
								display_name: "Installed Sample",
								content_locale: "en",
								presets: [],
								source: "marketplace",
								marketplace: { slug: "installed-sample", version: "1.0.0" },
							},
							{
								name: "update_sample",
								display_name: "Update Sample",
								content_locale: "en",
								presets: [],
								source: "marketplace",
								marketplace: { slug: "update-sample", version: "1.0.0" },
							},
						]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		expect(await screen.findByText("Installed Sample")).toBeTruthy()
		expect(screen.getByText("30 strategies · Page 1 of 2")).toBeTruthy()
		expect(screen.queryByText(/closed positions/)).toBeNull()
		expect(screen.queryByText(/trades \/ 30d/)).toBeNull()
		expect(screen.getByRole("button", { name: "Open strategy" })).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Installed" })).toBeNull()
		expect((screen.getByRole("button", { name: "Update strategy" }) as HTMLButtonElement).disabled).toBe(false)
		expect(screen.queryByRole("checkbox", { name: "Hide installed" })).toBeNull()
	})

	it("renders the complete catalog summary at the left of Chinese pagination", async () => {
		catalog((args) => ({ strategies: [], total: 30, page: args.page, page_size: args.page_size }))
		await initializeI18n("zh-CN")
		render(
			<LocaleProvider initialLocale="zh-CN">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		const summary = await screen.findByText("共 30 个策略 · 第 1/共 2 页")
		const pagination = screen.getByRole("navigation", { name: "策略市场分页" })
		expect(pagination.firstElementChild).toBe(summary)
		expect(screen.getByRole("button", { name: "第 1 页" })).toBeTruthy()
	})

	it.each([0, 1.6666666666666667])("shows server assets, compact venues and evidence rows on cards (%s trades)", async (trades) => {
		const requests = catalog(() => ({
						strategies: [
							{
								slug: "okx-compatible",
								version: "1.0.0",
								name: "OKX Compatible",
								summary: "Summary",
								category: "momentum",
								assets: ["SNDK"],
								venues: ["BINANCE", "OKX"],
								timeframes: ["1-minute"],
								annualized_return_pct: 173.691,
								max_drawdown_pct: 22.654,
								sharpe: 1.634,
								deployable_venues: ["BINANCE", "OKX", "BYBIT"],
								recommendation_evidence: { closed_positions: 0, trades_per_30d: trades },
								exchange_compatibility: {
									assessment_basis: "strategy_logic_only",
									runnable: true,
									market_type: "crypto_perpetual",
									strategy_logic_compatible_exchanges: ["BINANCE", "OKX"],
								},
							},
						],
						total: 1,
						page: 1,
						page_size: 15,
					}))
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		await screen.findByText("OKX Compatible")
		expect(screen.queryByText("Logic-compatible with 2 exchanges")).toBeNull()
		expect(screen.queryByText("Primary: BINANCE")).toBeNull()
		expect(screen.getByText("Trades / 30 days")).toBeTruthy()
		expect(screen.getByText("Closed positions")).toBeTruthy()
		// The card summarizes the exchanges the package is set up for; the tooltip says what they mean.
		expect(screen.queryByText("Package verified")).toBeNull()
		expect(screen.queryByText("BYBIT")).toBeNull()
		expect(screen.queryByText("OKX")).toBeNull()
		expect(screen.getByLabelText("Max drawdown: 22.65%")).toBeTruthy()
		expect(screen.getByLabelText("Sharpe: 1.63")).toBeTruthy()
		const pagination = screen.getByRole("navigation", { name: "Marketplace pages" })
		const strategyCard = screen.getByText("OKX Compatible").closest("article")
		expect(within(strategyCard!).getByText("SNDK")).toBeTruthy()
		expect(within(strategyCard!).getByText("BINANCE")).toBeTruthy()
		expect(within(strategyCard!).getByText("1-minute")).toBeTruthy()
		expect(within(strategyCard!).getByText("+2")).toBeTruthy()
		expect(within(strategyCard!).getByText("Closed positions").parentElement?.textContent).toBe("Closed positions0")
		expect(within(strategyCard!).getByText("Trades / 30 days").parentElement?.textContent).toBe(`Trades / 30 days${trades === 0 ? "0" : "1.67"}`)
		fireEvent.pointerMove(within(strategyCard!).getByText("+2"), { pointerType: "mouse" })
		await waitFor(() => expect(screen.getByRole("tooltip").textContent).toBe(
			"Set up for BINANCE · OKX · BYBIT out of the box. After install, the strategy's settings page lets you switch to any other exchange that lists its market."))
		expect(within(strategyCard!).getByText("BINANCE").getAttribute("title")).toContain("Set up for BINANCE · OKX · BYBIT")
		expect(screen.getByLabelText("Return (annualized): 173.69%")).toBeTruthy()
		expect(screen.getAllByRole("navigation", { name: "Marketplace pages" })).toHaveLength(1)
		expect(strategyCard).toBeTruthy()
		expect(strategyCard!.compareDocumentPosition(pagination) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
			Node.DOCUMENT_POSITION_FOLLOWING,
		)
		// No exchange filter: the search row is the query, the sort order and the search button.
		expect(screen.queryByRole("button", { name: "Verified exchange" })).toBeNull()
		expect(screen.getByRole("button", { name: "Sort strategies" })).toBeTruthy()
		expect(requests.every((url) => new URL(url, "http://localhost").searchParams.get("venue") === "")).toBe(true)
	})

	it("shortens very large returns on the card while retaining the full value for inspection", async () => {
		catalog(() => ({ strategies: [{ ...strategy("large-return"), annualized_return_pct: 48128607.65519756 }],
			total: 1, page: 1, page_size: 15 }))
		await renderMarketplace()
		expect(await screen.findByText("48.13M%")).toBeTruthy()
		expect(screen.getByLabelText("Return (annualized): 48128607.66%")).toBeTruthy()
		fireEvent.pointerMove(screen.getByText("Return (annualized)"), { pointerType: "mouse" })
		expect((await screen.findByRole("tooltip")).textContent).toBe("Return (annualized): 48128607.66%")
	})

	it("keeps marketplace install failures visible in the global toast layer", async () => {
		catalog(() => ({
						strategies: [
							{
								slug: "sample",
								version: "1.0.0",
								name: "Sample",
								summary: "Sample strategy",
								return_pct: 12,
								max_drawdown_pct: 4,
								sharpe: 1.2,
							},
						],
					}), { "strategy.install": () => { throw new Error("rate_limited") } })
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))

		await waitFor(() =>
			expect(screen.getAllByText("Too many requests. Try again later.").length).toBeGreaterThanOrEqual(2),
		)
		const viewport = document.querySelector('[data-slot="toast-viewport"]')
		expect(viewport?.className).toContain("z-[2300]")
		expect(viewport?.className).toContain("inset-x-0")
		expect(viewport?.className).toContain("mx-auto")
		expect(viewport?.parentElement).toBe(document.body)
	})

	it("installs through a Host job and reports the installed strategy", async () => {
		const installed = vi.fn()
		const install: Args[] = []
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" }], total: 1, page: 1, page_size: 15 }), {
			"strategy.install": (args) => { install.push(args); return accepted("job_install") },
			"job.status.get": () => ({ job_ref: "job_install", kind: "strategy.install", state: "completed" }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
			installed={[]} onInstalled={installed} onOpenStrategies={() => undefined} onOpenRecommendations={() => undefined}
		/></ToastProvider></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))
		await waitFor(() => expect(installed).toHaveBeenCalledOnce())
		expect(install[0]).toMatchObject({ strategy_slug: "sample", strategy_version: "1.0.0" })
		expect(String(install[0].idempotency_key)).toMatch(/^install-/)
		expect(await screen.findByText("Installed “Sample”. Open it from Strategies.")).toBeTruthy()
	})

	it("offers installation from the strategy detail dialog", async () => {
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" }] }),
			{ "catalog.strategy.detail": () => ({ strategy: { slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" } }) })
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)

		expect(await screen.findByRole("button", { name: "Install strategy" })).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "View details: Sample" }))

		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByRole("button", { name: "Dismiss" })).toBeTruthy()
		expect(within(dialog).getByRole("button", { name: "Install strategy" })).toBeTruthy()
		// No exchanges in the detail: nothing is said about them.
		expect(within(dialog).queryByText(/out of the box/)).toBeNull()
	})

	it("says in the detail dialog which exchanges the package is set up for and where the others are chosen", async () => {
		const item = { slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" }
		catalog(() => ({ strategies: [item] }),
			{ "catalog.strategy.detail": () => ({ strategy: { ...item, deployable_venues: ["BINANCE", "OKX"] } }) })
		await renderMarketplace()

		fireEvent.click(await screen.findByRole("button", { name: "View details: Sample" }))
		const dialog = await screen.findByRole("dialog")
		expect(await within(dialog).findByText(
			"Set up for BINANCE · OKX out of the box. After install, the strategy's settings page lets you switch to any other exchange that lists its market.")).toBeTruthy()
	})

	it("opens a read-only AI question without opening details and copies the full prompt", async () => {
		const detail = vi.fn(() => ({ strategy: { slug: "sample", version: "1.0.0", name: "Sample" } }))
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Summary" }] }),
			{ "catalog.strategy.detail": detail })
		await renderMarketplace()
		fireEvent.click(await screen.findByRole("button", { name: "Ask AI to analyze" }))
		const dialog = screen.getByRole("dialog", { name: "Continue in an AI conversation" })
		const question = within(dialog).getByRole("textbox", { name: "Research question" }) as HTMLTextAreaElement
		expect(question.value).toContain("Strategy ID: sample")
		expect(question.readOnly).toBe(true)
		expect(detail).not.toHaveBeenCalled()
		fireEvent.click(within(dialog).getByRole("button", { name: "Copy question" }))
		await waitFor(() => expect(copyText).toHaveBeenCalledWith(question.value))
		expect((await within(dialog).findByRole("status")).textContent).toContain("Question copied")
		fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
		expect(screen.queryByRole("dialog")).toBeNull()
	})

	it("opens an exact conversation strategy target without changing catalog pagination", async () => {
		const handled = vi.fn()
		const contentSha256 = "a".repeat(64)
		catalog(() => ({ strategies: [], total: 30, page: 1, page_size: 15 }), {
			"catalog.strategy.detail": (args) => {
				expect(args).toMatchObject({ slug: "trend-alpha", version: "1.2.3" })
				return { strategy: { slug: "trend-alpha", version: "1.2.3", content_sha256: contentSha256, name: "Trend Alpha", summary: "Exact conversation target" } }
			},
		})
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
						handoffTarget={{ kind: "strategy", slug: "trend-alpha", version: "1.2.3", content_sha256: contentSha256 }}
						onHandoffHandled={handled}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)
		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByRole("heading", { name: "Trend Alpha" })).toBeTruthy()
		expect(screen.getByText("30 strategies · Page 1 of 2")).toBeTruthy()
		expect(handled).toHaveBeenCalledOnce()
	})

	it("immediately switches an open dialog to the newest conversation target and keeps it discoverable", async () => {
		const firstHash = "a".repeat(64)
		const secondHash = "b".repeat(64)
		let resolveSecond!: (value: unknown) => void
		const second = new Promise((resolve) => { resolveSecond = resolve })
		catalog(() => ({ strategies: [], total: 0, page: 1, page_size: 15 }), {
			"catalog.strategy.detail": (args) => args.slug === "strategy-b" ? second
				: { strategy: { slug: "strategy-a", version: "1.0.0", content_sha256: firstHash, name: "Strategy A", summary: "A" } },
		})
		await initializeI18n("en")
		const renderView = (target: { kind: "strategy"; slug: string; version: string; content_sha256: string }) => (
			<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
				installed={[]} onInstalled={() => undefined} onOpenStrategies={() => undefined}
				onOpenRecommendations={() => undefined} handoffTarget={target}
			/></ToastProvider></LocaleProvider>
		)
		const view = render(renderView({ kind: "strategy", slug: "strategy-a", version: "1.0.0", content_sha256: firstHash }))
		expect(await screen.findByRole("heading", { name: "Strategy A" })).toBeTruthy()
		view.rerender(renderView({ kind: "strategy", slug: "strategy-b", version: "2.0.0", content_sha256: secondHash }))
		expect(await screen.findByRole("heading", { name: "strategy-b" })).toBeTruthy()
		resolveSecond({ strategy: { slug: "strategy-b", version: "2.0.0", content_sha256: secondHash, name: "Strategy B", summary: "B" } })
		expect(await screen.findByRole("heading", { name: "Strategy B" })).toBeTruthy()
		fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Dismiss" }))
		expect(screen.getByText("Opened from your conversation")).toBeTruthy()
	})

	it("keeps a failed handoff target retryable in the loading detail dialog", async () => {
		const handled = vi.fn()
		const contentSha256 = "a".repeat(64)
		let detailCalls = 0
		catalog(() => ({ strategies: [], total: 0, page: 1, page_size: 15 }), {
			"catalog.strategy.detail": () => {
				detailCalls += 1
				if (detailCalls === 1) throw new Error("service_unavailable")
				return { strategy: { slug: "trend-alpha", version: "1.2.3", content_sha256: contentSha256, name: "Trend Alpha", summary: "Exact conversation target" } }
			},
		})
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations
						installed={[]}
						onInstalled={() => undefined}
						onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined}
						handoffTarget={{ kind: "strategy", slug: "trend-alpha", version: "1.2.3", content_sha256: contentSha256 }}
						onHandoffHandled={handled}
					/>
				</ToastProvider>
			</LocaleProvider>,
		)
		const failedDialog = await screen.findByRole("dialog")
		// The notice names why: here the Host's failure text for service_unavailable.
		expect(await within(failedDialog).findByText(/^Could not load full details\. Showing the card summary\. \S/)).toBeTruthy()
		expect(handled).not.toHaveBeenCalled()

		fireEvent.click(within(failedDialog).getByRole("button", { name: "Retry exact target" }))

		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByRole("heading", { name: "Trend Alpha" })).toBeTruthy()
		expect(handled).toHaveBeenCalledOnce()
	})

	it("says so when the Marketplace holds other content for the card's version", async () => {
		catalog(() => ({ strategies: [], total: 0, page: 1, page_size: 15 }), {
			"catalog.strategy.detail": () => ({ strategy: { slug: "trend-alpha", version: "1.2.3", content_sha256: "b".repeat(64),
				name: "Trend Alpha", summary: "Republished" } }),
		})
		await initializeI18n("en")
		render(
			<LocaleProvider initialLocale="en">
				<ToastProvider>
					<MarketplaceOperations installed={[]} onInstalled={() => undefined} onOpenStrategies={() => undefined}
						onOpenRecommendations={() => undefined} onHandoffHandled={() => undefined}
						handoffTarget={{ kind: "strategy", slug: "trend-alpha", version: "1.2.3", content_sha256: "a".repeat(64) }} />
				</ToastProvider>
			</LocaleProvider>,
		)
		const dialog = await screen.findByRole("dialog")
		expect(await within(dialog).findByText(/different content for this version than the card in the conversation/)).toBeTruthy()
	})

	it("asks for a redeem code before installing a strategy that needs one", async () => {
		const installed = vi.fn()
		const claims: Args[] = []
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" }], total: 1, page: 1, page_size: 15 }), {
			"catalog.strategy.access": () => ({ items: [{ slug: "sample", mode: "redeem_code", entitled: false }] }),
			"redeem.code.resolve": () => ({
				code_status: "available", validity_days: 30, agent: { display_name: "Emma" },
				viewer: { entitled: false, used_by_viewer: false, expires_at: null },
				strategy: { slug: "sample", name: "Sample", available: true, access_mode: "redeem_code", current_version: "1.0.0", content_sha256: null },
			}),
			"redeem.code.claim": (args) => {
				claims.push(args)
				return { result: "claimed", strategy: { slug: "sample", name: "Sample" },
					entitlement: { status: "active", granted_at: "2026-10-12T00:00:00Z", expires_at: "2026-11-11T00:00:00Z" } }
			},
			"strategy.install": () => accepted("job_install"),
			"job.status.get": () => ({ job_ref: "job_install", kind: "strategy.install", state: "completed" }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
			installed={[]} onInstalled={installed} onOpenStrategies={() => undefined} onOpenRecommendations={() => undefined}
		/></ToastProvider></LocaleProvider>)
		expect(await screen.findByText("Redeem")).toBeTruthy()
		expect(screen.queryByText("An authorized Pro Trader provides the redeem code; redeem it to install.")).toBeNull()
		fireEvent.click(await screen.findByRole("button", { name: "Redeem to install" }))
		const dialog = await screen.findByRole("dialog")
		fireEvent.change(within(dialog).getByRole("textbox", { name: "Redeem code" }), { target: { value: "ep7k3m9qx2h8wd4trc" } })
		fireEvent.click(within(dialog).getByRole("button", { name: "Check code" }))
		expect(await within(dialog).findByText("Sample · Pro Trader: Emma")).toBeTruthy()
		expect(within(dialog).getByText("Valid for 30 days after redeeming")).toBeTruthy()
		fireEvent.click(within(dialog).getByRole("button", { name: "Redeem and install" }))
		await waitFor(() => expect(installed).toHaveBeenCalledOnce())
		expect(claims[0].code).toBe("EP-7K3M-9QX2-H8WD-4TRC")
		// The dialog stays open to show the expiry the code gave.
		expect(await within(dialog).findByText(`Redeemed. Access is valid until ${accessTime("2026-11-11T00:00:00Z")}.`)).toBeTruthy()
		fireEvent.click(within(dialog).getByRole("button", { name: "Done" }))
		await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
	})

	it("offers a renewal on an installed strategy whose access lapsed", async () => {
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy", access_mode: "redeem_code" }],
			total: 1, page: 1, page_size: 15 }), {
			"catalog.strategy.access": () => ({ items: [{ slug: "sample", mode: "redeem_code", entitled: false, expires_at: "2026-10-01T00:00:00Z" }] }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
			installed={[{ name: "sample", display_name: "Sample", content_locale: "en", presets: ["default"], marketplace: { slug: "sample", version: "1.0.0" } }]}
			onInstalled={() => undefined} onOpenStrategies={() => undefined} onOpenRecommendations={() => undefined}
		/></ToastProvider></LocaleProvider>)
		const card = (await screen.findByRole("heading", { name: "Sample" })).closest("article") as HTMLElement
		expect(within(card).queryByText(`Access expired on ${accessTime("2026-10-01T00:00:00Z")}. Renew it with a redeem code.`)).toBeNull()
		fireEvent.click(await within(card).findByRole("button", { name: "Renew with a code" }))
		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByText("Sample needs a redeem code from the Pro Trader. Checking a code does not use it.")).toBeTruthy()
	})

	it("opens the redeem dialog instead of an error when the download needs an entitlement", async () => {
		catalog(() => ({ strategies: [{ slug: "sample", version: "1.0.0", name: "Sample", summary: "Sample strategy" }], total: 1, page: 1, page_size: 15 }), {
			"strategy.install": () => accepted("job_install"),
			"job.status.get": () => ({ job_ref: "job_install", kind: "strategy.install", state: "failed",
				failure: { code: "entitlement_required", effect: "known_no_effect", retry: { safe: true, advised: false, automatic: false } } }),
		})
		await initializeI18n("en")
		render(<LocaleProvider initialLocale="en"><ToastProvider><MarketplaceOperations
			installed={[]} onInstalled={() => undefined} onOpenStrategies={() => undefined} onOpenRecommendations={() => undefined}
		/></ToastProvider></LocaleProvider>)
		fireEvent.click(await screen.findByRole("button", { name: "Install strategy" }))
		const dialog = await screen.findByRole("dialog")
		expect(within(dialog).getByText("Sample needs a redeem code from the Pro Trader. Checking a code does not use it.")).toBeTruthy()
		expect(screen.queryByText("This strategy needs a redeem code from the Pro Trader.")).toBeNull()
		// Opened for a strategy, the dialog goes straight to the code: the how-to is for the page entry.
		expect(within(dialog).queryByRole("list", { name: "How redeem codes work" })).toBeNull()
	})

	it("explains redeem codes when the page entry opens the dialog", async () => {
		catalog(() => ({ strategies: [], total: 0, page: 1, page_size: 15 }))
		await renderMarketplace()
		fireEvent.click(await screen.findByRole("button", { name: "Use redeem code" }))
		const dialog = await screen.findByRole("dialog")
		const steps = within(dialog).getByRole("list", { name: "How redeem codes work" })
		expect(within(steps).getAllByRole("listitem")).toHaveLength(3)
		expect(within(dialog).getByRole("textbox", { name: "Redeem code" })).toHaveProperty("value", "")
		expect(within(dialog).getByRole("button", { name: "Check code" })).toHaveProperty("disabled", true)
	})

	describe("access views", () => {
		const page = (args: Args) => ({
			strategies: args.access === "open" ? [{ ...strategy("open-one"), access_mode: "open" }]
				: [{ ...strategy("locked-one"), access_mode: "redeem_code" }, { ...strategy("unlocked-one"), access_mode: "redeem_code" },
					{ ...strategy("lapsed-one"), access_mode: "redeem_code" },
					...(args.access === "redeem_code" ? [] : [{ ...strategy("open-one"), access_mode: "open" }])],
			total: 3, page: 1, page_size: 15,
			access_counts: { all: 3, redeem_code: 2, open: 1 },
		})
		const browse = (answer: (args: Args) => unknown = page) => {
			const requests: Args[] = []
			stubOperations({
				"catalog.strategy.browse": (args) => { requests.push(args); return answer(args) },
				"catalog.strategy.access": () => ({ items: [
					{ slug: "locked-one", mode: "redeem_code", entitled: false, expires_at: null },
					{ slug: "unlocked-one", mode: "redeem_code", entitled: true, expires_at: "2026-12-01T00:00:00Z" },
					{ slug: "lapsed-one", mode: "redeem_code", entitled: false, expires_at: "2026-10-01T00:00:00Z" },
					{ slug: "open-one", mode: "open", entitled: false, expires_at: null },
				] }),
			})
			return requests
		}
		const tab = (name: RegExp) =>
			within(screen.getByRole("group", { name: "How strategies are obtained" })).getByRole("button", { name })

		it("filters by access mode with per-mode counts and orders by annualized return by default", async () => {
			const requests = browse()
			await renderMarketplace()
			expect(await screen.findByRole("button", { name: /^All strategies\s*3$/ })).toHaveProperty("ariaPressed", "true")
			expect(tab(/^Invite-only\s*2$/)).toBeTruthy()
			expect(screen.queryByRole("button", { name: /^No code needed/ })).toBeNull()
			// Highest annualized return first; redeem-code strategies are not pinned.
			expect(requests.at(-1)).toMatchObject({ access: "all", sort: "return", page: 1 })
			expect(requests.at(-1)).not.toHaveProperty("access_order")
			expect(screen.queryByText("Ordered by the chosen metric; redeem-code strategies are not pinned")).toBeNull()

			fireEvent.click(tab(/^Invite-only/))
			await waitFor(() => expect(requests.at(-1)).toMatchObject({ access: "redeem_code", page: 1 }))
			expect(tab(/^Invite-only/)).toHaveProperty("ariaPressed", "true")
			await waitFor(() => expect(screen.queryByText("OPEN-ONE")).toBeNull())

			fireEvent.click(tab(/^All strategies/))
			await waitFor(() => expect(requests.at(-1)).toMatchObject({ access: "all" }))

			fireEvent.pointerDown(screen.getByRole("button", { name: "Sort strategies" }), { button: 0, ctrlKey: false })
			expect(screen.queryByRole("menuitemradio", { name: /redeem codes first/ })).toBeNull()
			fireEvent.click(screen.getByRole("menuitemradio", { name: "Highest Sharpe ratio" }))
			await waitFor(() => expect(requests.at(-1)).toMatchObject({ access: "all", sort: "sharpe" }))
			expect(requests.at(-1)).not.toHaveProperty("access_order")
			expect(screen.queryByText("Ordered by the chosen metric; redeem-code strategies are not pinned")).toBeNull()

			fireEvent.click(tab(/^Invite-only/))
			await waitFor(() => expect(requests.at(-1)).toMatchObject({ access: "redeem_code", sort: "sharpe" }))
		})

		it("marks redeem-code cards from the catalog page and unlocked ones from the account", async () => {
			browse()
			await renderMarketplace()
			const card = async (name: string) => (await screen.findByRole("heading", { name })).closest("article") as HTMLElement
			const locked = await card("LOCKED-ONE")
			await waitFor(() => expect(within(locked).getByRole("button", { name: "Redeem to install" })).toBeTruthy())
			expect(within(locked).getByText("Redeem")).toBeTruthy()
			expect(within(locked).queryByText("Unlocked")).toBeNull()
			const unlocked = await card("UNLOCKED-ONE")
			expect(within(unlocked).queryByText("Redeem")).toBeNull()
			expect(await within(unlocked).findByText("Unlocked")).toBeTruthy()
			expect(within(unlocked).getByRole("button", { name: "Install strategy" })).toBeTruthy()
			expect(within(unlocked).queryByText("An authorized Pro Trader provides the redeem code; redeem it to install.")).toBeNull()
			expect(within(unlocked).getByText(`Valid until ${accessTime("2026-12-01T00:00:00Z")}`)).toBeTruthy()
			// Lapsed access reads as expired, with the date, and installing asks for a code again.
			const lapsed = await card("LAPSED-ONE")
			expect(within(lapsed).queryByText("Unlocked")).toBeNull()
			expect(within(lapsed).queryByText(`Access expired on ${accessTime("2026-10-01T00:00:00Z")}. Renew it with a redeem code.`)).toBeNull()
			expect(within(lapsed).getByRole("button", { name: "Redeem to install" })).toBeTruthy()
			const open = await card("OPEN-ONE")
			expect(within(open).queryByText("Invite-only")).toBeNull()
		})

		it("keeps the catalog page's badge when the account lookup fails, and lets the download gate decide", async () => {
			stubOperations({
				"catalog.strategy.browse": page,
				"catalog.strategy.access": () => failed("service_unavailable", { retry_safe: true }),
			})
			await renderMarketplace()
			const locked = (await screen.findByRole("heading", { name: "LOCKED-ONE" })).closest("article") as HTMLElement
			expect(within(locked).getByText("Redeem")).toBeTruthy()
			expect(within(locked).getByRole("button", { name: "Install strategy" })).toBeTruthy()
		})

		it("hides the access tabs when the Server returns no counts", async () => {
			const requests = browse((args) => ({ ...page(args), access_counts: undefined }))
			await renderMarketplace()
			expect(await screen.findByText("LOCKED-ONE")).toBeTruthy()
			expect(requests.at(-1)).toMatchObject({ access: "all" })
			expect(screen.queryByRole("group", { name: "How strategies are obtained" })).toBeNull()
			expect(screen.queryByText("Ordered by the chosen metric; redeem-code strategies are not pinned")).toBeNull()
			expect(requests.at(-1)).toMatchObject({ sort: "return" })
			expect(screen.getByRole("button", { name: "Sort strategies" }).textContent).toContain("Highest annualized return")
		})
	})
})
