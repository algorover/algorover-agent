// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { initializeI18n } from "@/i18n"
import { LocaleProvider } from "@/i18n/LocaleProvider"
import { failed, stubOperations } from "@/test/operations"
import { estimatedPercentile } from "@/model/metrics"
import { MarketVolatility } from "./MarketVolatility"

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

it("maps the rolling thresholds to the gauge and caps the upper tail", () => {
	const cuts = [30, 50, 70]
	expect([0, 15, 30, 40, 50, 70, 120].map(v => estimatedPercentile(v, cuts))).toEqual([0, 12.5, 25, 50, 75, 95, 100])
	expect(estimatedPercentile(35, [30, 30, 45])).toBeNull()
})

it.each([[20, "低波"], [30, "中波 · 常态"], [50, "高波"]])("renders forecast %s and isolates an unavailable asset", async (q50, badge) => {
	await initializeI18n("zh-CN")
	stubOperations({ "market.volatility.get": ({asset}) => asset === "ETH" ? failed("service_unavailable") : ({
		asset, ts: 1795564800000, thresholds: [30, 50, 70], forecast: {q10: 15, q50, q90: 60, daily_sigma: 1.12},
		headline: "模型预测", advice: "观察波动变化", p_hi: 0.23, now: {rv_24h: null, dvol: null},
	}) })
	render(<LocaleProvider initialLocale="zh-CN"><MarketVolatility /></LocaleProvider>)
	expect(await screen.findByText(badge)).toBeTruthy()
	expect(screen.getByText("1.12%")).toBeTruthy()
	expect(screen.getByText("P10–P90 · 0.79%–3.14%")).toBeTruthy()
	const link = screen.getByRole("link", { name: /查看完整分析/ })
	expect(link.getAttribute("href")).toBe("https://www.algorover.ai/en/tools/volatility/")
	expect(link.getAttribute("target")).toBe("_blank")
	expect(link.getAttribute("rel")).toContain("noopener")
	fireEvent.click(screen.getByRole("button", {name:"ETH"}))
	expect(await screen.findByText("该币种的波动预测暂不可用")).toBeTruthy()
	expect(screen.queryByText("1.12%")).toBeNull()
	fireEvent.click(screen.getByRole("button", {name:/市场波动/}))
	expect(screen.queryByRole("button", {name:"ETH"})).toBeNull()
})

it("keeps the displayed forecast while ETH loads and switches back without refetching", async () => {
	await initializeI18n("zh-CN")
	let finishEth!: () => void
	const pendingEth = new Promise<void>(resolve => { finishEth = resolve })
	const host = stubOperations({ "market.volatility.get": async ({ asset }) => {
		if (asset === "ETH") await pendingEth
		return { asset, ts: 1795564800000, thresholds: [30, 50, 70],
			forecast: { q10: 20, q50: 40, q90: 60, daily_sigma: asset === "BTC" ? 2 : 3 }, headline: "", advice: "" }
	} })
	render(<LocaleProvider initialLocale="zh-CN"><MarketVolatility /></LocaleProvider>)
	await screen.findByText("2.00%")
	const btc = screen.getByRole("button", { name: "BTC" })
	const eth = screen.getByRole("button", { name: "ETH" })
	fireEvent.click(eth)
	expect(btc.getAttribute("aria-pressed")).toBe("true")
	expect(screen.getByText("2.00%")).toBeTruthy()
	expect(screen.queryByRole("status")).toBeNull()
	finishEth()
	await screen.findByText("3.00%")
	expect(eth.getAttribute("aria-pressed")).toBe("true")
	fireEvent.click(btc)
	expect(screen.getByText("2.00%")).toBeTruthy()
	fireEvent.click(eth)
	expect(screen.getByText("3.00%")).toBeTruthy()
	expect(host.calls.map(call => call.args.asset)).toEqual(["BTC", "ETH"])
})
