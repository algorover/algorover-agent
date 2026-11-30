// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n, type SupportedLocale } from "../../i18n"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { TooltipProvider } from "../../components/ui/tooltip"
import { failed, stubOperations } from "../../test/operations"
import { ActivityCard, ROTATE_MS } from "./ActivityCard"
import { type Activity, useActivities } from "./useActivities"

const drawdown: Activity = { id: 7, title: "Drawdown review week", description: "Compare maximum drawdown and closed trades.",
	url: "https://discord.gg/JrEGprD54",
	translations: { "zh-CN": { title: "回撤观察周", description: "比较策略的最大回撤与已平仓样本。" }, ko: { title: "낙폭 점검 주간" } } }
const community: Activity = { id: 3, title: "Community discussion day", description: "Bring your research questions.",
	url: "https://t.me/+8g9d-oCgn0wyMDI0", translations: {} }
const challenge: Activity = { id: 9, title: "Research challenge", description: "Check entries, exits and backtest evidence.",
	url: "https://example.com/challenge" }

const renderCard = async (activities: Activity[], { locale = "en" as SupportedLocale, collapsed = false } = {}) => {
	await initializeI18n(locale)
	return render(<LocaleProvider initialLocale={locale}><TooltipProvider><ActivityCard activities={activities} collapsed={collapsed} /></TooltipProvider></LocaleProvider>)
}
const shownTitle = (container: HTMLElement) => container.querySelector(".activity-copy strong")?.textContent

afterEach(() => {
	cleanup()
	vi.useRealTimers()
	vi.unstubAllGlobals()
	vi.restoreAllMocks()
})

describe("ActivityCard", () => {
	it("renders nothing when there is no activity, expanded or as the icon rail", async () => {
		const expanded = await renderCard([])
		expect(expanded.container.innerHTML).toBe("")
		cleanup()
		const rail = await renderCard([], { collapsed: true })
		expect(rail.container.innerHTML).toBe("")
		expect(screen.queryByRole("button", { name: "Events" })).toBeNull()
	})

	it("shows the activity with its link opening in a new tab, and no dots for a single one", async () => {
		const { container } = await renderCard([drawdown])
		expect(shownTitle(container)).toBe("Drawdown review week")
		expect(screen.getByText("Compare maximum drawdown and closed trades.")).toBeTruthy()
		const link = screen.getByRole("link", { name: "View activity" }) as HTMLAnchorElement
		expect([link.href, link.target, link.rel]).toEqual(["https://discord.gg/JrEGprD54", "_blank", "noopener noreferrer"])
		expect(container.querySelector(".activity-dots")).toBeNull()
	})

	it("clamps the description to three lines and shows its full text on hover", async () => {
		const longDescription = "Review entries and exits with the full backtest evidence before sharing a strategy with the community."
		const { container } = await renderCard([{ ...drawdown, description: longDescription }])
		const description = container.querySelector<HTMLElement>(".activity-copy > span")!
		expect(description.textContent).toBe(longDescription)
		fireEvent.pointerMove(description, { pointerType: "mouse" })
		expect((await screen.findByRole("tooltip")).textContent).toBe(longDescription)
	})

	it("uses the page language and falls back to English field by field", async () => {
		const chinese = await renderCard([drawdown, community], { locale: "zh-CN" })
		expect(shownTitle(chinese.container)).toBe("回撤观察周")
		expect(screen.getByText("比较策略的最大回撤与已平仓样本。")).toBeTruthy()
		expect(screen.getByRole("link", { name: "查看活动" })).toBeTruthy()
		// No Chinese text was configured for the second activity.
		fireEvent.click(screen.getByRole("button", { name: "活动 2" }))
		expect(shownTitle(chinese.container)).toBe("Community discussion day")
		cleanup()
		// Korean has a title only: the description stays English.
		const korean = await renderCard([drawdown], { locale: "ko" })
		expect(shownTitle(korean.container)).toBe("낙폭 점검 주간")
		expect(screen.getByText("Compare maximum drawdown and closed trades.")).toBeTruthy()
	})

	it("opens the link of the page language, a Chinese page reads the other Chinese text and link first, then English", async () => {
		const contest: Activity = { id: 11, title: "Trading contest", description: "Win prizes.", url: "https://example.com/en/contest",
			translations: { "zh-CN": { title: "交易大赛", url: "https://example.com/zh/contest" }, "zh-TW": { description: "贏取獎品。" } } }
		const href = () => (screen.getByRole("link") as HTMLAnchorElement).href
		// Traditional Chinese has a description only: the title and the link come from Simplified Chinese.
		const traditional = await renderCard([contest], { locale: "zh-TW" })
		expect([shownTitle(traditional.container), href()]).toEqual(["交易大赛", "https://example.com/zh/contest"])
		expect(screen.getByText("贏取獎品。")).toBeTruthy()
		cleanup()
		// And the other way round: Simplified Chinese reads the Traditional description.
		const simplified = await renderCard([contest], { locale: "zh-CN" })
		expect([shownTitle(simplified.container), href()]).toEqual(["交易大赛", "https://example.com/zh/contest"])
		expect(screen.getByText("贏取獎品。")).toBeTruthy()
		cleanup()
		// Korean and English never read the Chinese fields.
		for (const locale of ["ko", "en"] as const) {
			const other = await renderCard([contest], { locale })
			expect([shownTitle(other.container), href()]).toEqual(["Trading contest", "https://example.com/en/contest"])
			expect(screen.getByText("Win prizes.")).toBeTruthy()
			cleanup()
		}
		// A language with its own link uses it; a translated link that is not https is passed over.
		await renderCard([{ ...contest, translations: { ko: { url: "https://example.com/ko/contest" }, "zh-TW": { url: "http://example.com/tw" } } }], { locale: "ko" })
		expect(href()).toBe("https://example.com/ko/contest")
		cleanup()
		await renderCard([{ ...contest, translations: { "zh-TW": { url: "http://example.com/tw" }, "zh-CN": { url: "https://example.com/zh/contest" } } }], { locale: "zh-TW" })
		expect(href()).toBe("https://example.com/zh/contest")
	})

	it("rotates on its own, waits while the card is pointed at, and restarts the wait after a manual choice", async () => {
		vi.useFakeTimers()
		const { container } = await renderCard([drawdown, community, challenge])
		const card = container.querySelector(".activity-card")!
		const current = () => screen.getAllByRole("button", { name: /^Activity \d$/ }).findIndex((dot) => dot.getAttribute("aria-current") === "true")
		expect(current()).toBe(0)
		act(() => { vi.advanceTimersByTime(ROTATE_MS) })
		expect([current(), shownTitle(container)]).toEqual([1, "Community discussion day"])
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 2) })
		expect(current()).toBe(0)

		fireEvent.pointerEnter(card)
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		expect(current()).toBe(0)
		fireEvent.pointerLeave(card)

		act(() => { vi.advanceTimersByTime(ROTATE_MS - 1000) })
		fireEvent.click(screen.getByRole("button", { name: "Activity 3" }))
		expect((screen.getByRole("link", { name: "View activity" }) as HTMLAnchorElement).href).toBe("https://example.com/challenge")
		act(() => { vi.advanceTimersByTime(ROTATE_MS - 1000) })
		expect(current()).toBe(2)
		act(() => { vi.advanceTimersByTime(1000) })
		expect(current()).toBe(0)
	})

	it("does not rotate for a reader who asked for reduced motion", async () => {
		vi.useFakeTimers()
		vi.stubGlobal("matchMedia", (query: string) => ({ matches: query.includes("prefers-reduced-motion"), addEventListener() {}, removeEventListener() {} }))
		const { container } = await renderCard([drawdown, community])
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		expect(shownTitle(container)).toBe("Drawdown review week")
	})

	it("switches slides with a horizontal drag or trackpad swipe, but ignores vertical scrolling", async () => {
		const { container } = await renderCard([drawdown, community, challenge])
		const card = container.querySelector<HTMLElement>(".activity-card")!
		const description = () => container.querySelector<HTMLElement>(".activity-copy > span")!
		fireEvent.pointerDown(description(), { button: 0, pointerId: 1, clientX: 160, clientY: 80 })
		fireEvent.pointerUp(card, { pointerId: 1, clientX: 80, clientY: 84 })
		expect(shownTitle(container)).toBe("Community discussion day")
		fireEvent.pointerDown(description(), { button: 0, pointerId: 2, clientX: 80, clientY: 80 })
		fireEvent.pointerUp(card, { pointerId: 2, clientX: 160, clientY: 84 })
		expect(shownTitle(container)).toBe("Drawdown review week")
		fireEvent.pointerDown(description(), { button: 0, pointerId: 3, clientX: 160, clientY: 80 })
		fireEvent.pointerUp(card, { pointerId: 3, clientX: 80, clientY: 180 })
		expect(shownTitle(container)).toBe("Drawdown review week")
		fireEvent.wheel(card, { deltaX: 25, deltaY: 0 })
		fireEvent.wheel(card, { deltaX: 25, deltaY: 0 })
		expect(shownTitle(container)).toBe("Community discussion day")
		fireEvent.wheel(card, { deltaX: 0, deltaY: 80 })
		expect(shownTitle(container)).toBe("Community discussion day")
	})

	it.each([false, true])("counts a trackpad gesture only once with momentum (collapsed: %s)", async (collapsed) => {
		vi.useFakeTimers()
		const { container } = await renderCard([drawdown, community, challenge], { collapsed })
		if (collapsed) fireEvent.pointerEnter(screen.getByRole("button", { name: "Events" }).parentElement!)
		const card = container.querySelector<HTMLElement>(".activity-card")!
		const swipe = (deltaX: number, deltaY = 0, ctrlKey = false) => fireEvent.wheel(card, { deltaX, deltaY, ctrlKey })
		const advance = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })

		swipe(24)
		swipe(24)
		expect(shownTitle(container)).toBe(community.title)

		for (const delta of [48, 40, 32, 24, 16, -12]) {
			advance(100)
			swipe(delta)
			expect(shownTitle(container)).toBe(community.title)
		}

		advance(220)
		swipe(-50)
		expect(shownTitle(container)).toBe(drawdown.title)
		advance(220)
		swipe(60, 0, true)
		expect(shownTitle(container)).toBe(drawdown.title)
	})

	it("is a gift button on the icon rail that opens the card on hover or focus and closes with Escape", async () => {
		vi.useFakeTimers()
		const { container } = await renderCard([drawdown, community], { collapsed: true })
		const gift = screen.getByRole("button", { name: "Events" })
		expect(gift.getAttribute("aria-expanded")).toBe("false")
		expect(gift.getAttribute("aria-haspopup")).toBe("dialog")
		expect(container.querySelector(".activity-card")).toBeNull()

		fireEvent.pointerEnter(gift.parentElement!)
		expect(gift.getAttribute("aria-expanded")).toBe("true")
		const popover = container.querySelector<HTMLElement>("#activity-popover")!
		expect(within(popover).getByText("Drawdown review week")).toBeTruthy()
		fireEvent.click(within(popover).getByRole("button", { name: "Activity 2" }))
		expect(within(container.querySelector<HTMLElement>("#activity-popover")!).getByText("Community discussion day")).toBeTruthy()

		// Leaving closes after a short grace, so the pointer can cross from the button to the card.
		fireEvent.pointerLeave(gift.parentElement!)
		expect(container.querySelector("#activity-popover")).not.toBeNull()
		act(() => { vi.advanceTimersByTime(200) })
		expect(container.querySelector("#activity-popover")).toBeNull()

		// Keyboard: focusing the button opens it; Escape from inside closes it and returns to the button.
		act(() => gift.focus())
		const dot = within(container.querySelector<HTMLElement>("#activity-popover")!).getByRole("button", { name: "Activity 1" })
		act(() => dot.focus())
		fireEvent.keyDown(dot, { key: "Escape" })
		expect(container.querySelector("#activity-popover")).toBeNull()
		expect(document.activeElement).toBe(gift)
		// The rail has only the animated gift, without a notice dot.
		expect(gift.querySelectorAll("svg")).toHaveLength(1)
		expect(gift.querySelector(".activity-gift-notice")).toBeNull()
	})

	it("rotates the gift's card while it is open, waits while that card is pointed at, and stops when it closes", async () => {
		vi.useFakeTimers()
		const { container } = await renderCard([drawdown, community, challenge], { collapsed: true })
		const gift = screen.getByRole("button", { name: "Events" })
		const popover = () => container.querySelector<HTMLElement>("#activity-popover")!
		const current = () => within(popover()).getAllByRole("button", { name: /^Activity \d$/ }).findIndex((dot) => dot.getAttribute("aria-current") === "true")
		const title = () => popover().querySelector(".activity-copy strong")?.textContent

		fireEvent.pointerEnter(gift.parentElement!)
		expect([current(), title()]).toEqual([0, "Drawdown review week"])
		act(() => { vi.advanceTimersByTime(ROTATE_MS) })
		expect([current(), title()]).toEqual([1, "Community discussion day"])

		// On the card itself it waits, as the expanded card does.
		fireEvent.pointerEnter(popover())
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		expect(current()).toBe(1)
		// Back onto the gift button: the card stays open and moves on again.
		fireEvent.pointerLeave(popover(), { relatedTarget: gift })
		act(() => { vi.advanceTimersByTime(ROTATE_MS) })
		expect(current()).toBe(2)

		// A manual choice starts the wait again.
		act(() => { vi.advanceTimersByTime(ROTATE_MS - 1000) })
		fireEvent.click(within(popover()).getByRole("button", { name: "Activity 1" }))
		act(() => { vi.advanceTimersByTime(ROTATE_MS - 1000) })
		expect(current()).toBe(0)
		act(() => { vi.advanceTimersByTime(1000) })
		expect(current()).toBe(1)

		// Closed, it does not move on: it opens again on the activity it showed last.
		fireEvent.pointerLeave(gift.parentElement!)
		act(() => { vi.advanceTimersByTime(200) })
		expect(container.querySelector("#activity-popover")).toBeNull()
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		fireEvent.pointerEnter(gift.parentElement!)
		expect(current()).toBe(1)
	})

	it("rotates again after the gift's card was closed with Escape while the focus was in it", async () => {
		vi.useFakeTimers()
		const { container } = await renderCard([drawdown, community], { collapsed: true })
		const gift = screen.getByRole("button", { name: "Events" })
		const title = () => container.querySelector("#activity-popover .activity-copy strong")?.textContent
		fireEvent.pointerEnter(gift.parentElement!)
		const dot = within(container.querySelector<HTMLElement>("#activity-popover")!).getByRole("button", { name: "Activity 1" })
		act(() => dot.focus())
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 2) })
		expect(title()).toBe("Drawdown review week")
		fireEvent.keyDown(dot, { key: "Escape" })
		expect(container.querySelector("#activity-popover")).toBeNull()

		fireEvent.click(gift)
		act(() => { vi.advanceTimersByTime(ROTATE_MS) })
		expect(title()).toBe("Community discussion day")
	})

	it("does not rotate the gift's card for one activity, a hidden page or reduced motion", async () => {
		vi.useFakeTimers()
		const title = (container: HTMLElement) => container.querySelector("#activity-popover .activity-copy strong")?.textContent
		const open = () => fireEvent.pointerEnter(screen.getByRole("button", { name: "Events" }).parentElement!)

		const hidden = await renderCard([drawdown, community], { collapsed: true })
		const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden")
		open()
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		expect(title(hidden.container)).toBe("Drawdown review week")
		visibility.mockRestore()
		cleanup()

		vi.stubGlobal("matchMedia", (query: string) => ({ matches: query.includes("prefers-reduced-motion"), addEventListener() {}, removeEventListener() {} }))
		const reduced = await renderCard([drawdown, community], { collapsed: true })
		open()
		act(() => { vi.advanceTimersByTime(ROTATE_MS * 3) })
		expect(title(reduced.container)).toBe("Drawdown review week")
	})
})

describe("useActivities", () => {
	function Probe() {
		const activities = useActivities()
		return <output>{activities.map((activity) => activity.title).join("|")}</output>
	}
	const shown = () => screen.getByRole("status").textContent

	it("reads the list once when the page opens and leaves out a link that is not https", async () => {
		const host = stubOperations({ "app.activities.list": () => ({ available: true,
			activities: [drawdown, { ...community, url: "http://example.com/" }, { ...challenge, url: "javascript:alert(1)" }] }) })
		render(<Probe />)
		await waitFor(() => expect(shown()).toBe("Drawdown review week"))
		expect(host.calls).toEqual([{ operation: "app.activities.list", args: {} }])
	})

	it("shows nothing when the Host cannot answer or the Server could not be read", async () => {
		for (const handler of [() => failed("owner_temporarily_unavailable"), () => ({ available: false, activities: [] })]) {
			const host = stubOperations({ "app.activities.list": handler })
			render(<Probe />)
			await waitFor(() => expect(host.calls).toHaveLength(1))
			await act(async () => { await Promise.resolve() })
			expect(shown()).toBe("")
			cleanup()
		}
		// A Host from before the operation existed.
		stubOperations({})
		render(<Probe />)
		await act(async () => { await new Promise((resolve) => window.setTimeout(resolve, 20)) })
		expect(shown()).toBe("")
	})

	it("asks again after ten minutes and keeps the shown list when that read fails", async () => {
		vi.useFakeTimers({ shouldAdvanceTime: true })
		let answer: () => unknown = () => ({ available: true, activities: [drawdown] })
		const host = stubOperations({ "app.activities.list": () => answer() })
		render(<Probe />)
		await waitFor(() => expect(shown()).toBe("Drawdown review week"))
		answer = () => ({ available: false, activities: [] })
		await act(async () => { await vi.advanceTimersByTimeAsync(9 * 60_000) })
		expect(host.calls).toHaveLength(1)
		await act(async () => { await vi.advanceTimersByTimeAsync(2 * 60_000) })
		expect(host.calls).toHaveLength(2)
		expect(shown()).toBe("Drawdown review week")
		answer = () => ({ available: true, activities: [] })
		await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000) })
		expect(host.calls).toHaveLength(3)
		expect(shown()).toBe("")
	})
})
