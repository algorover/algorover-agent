// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { failed, stubOperations } from "../../test/operations"
import { ReferralSection } from "./ReferralSection"

const UNUSED = "EP-AAAA-BBBB-CCCC-DDDD"
const state = (extra: Record<string, unknown> = {}) => ({
	enabled: true, code: "AR-7K3M-9QX2", invited_count: 3, inviter_validity_days: 20, invitee_validity_days: 10, invited: false,
	rewards: [
		{ role: "inviter", code: UNUSED, validity_days: 20, status: "unused", claimed_strategy_slug: null, claimed_at: null, issued_at: "2026-11-09T00:00:00Z" },
		{ role: "invitee", code: "EP-EEEE-FFFF-GGGG-HHHH", validity_days: 10, status: "claimed", claimed_strategy_slug: "alpha-trend", claimed_at: "2026-11-10T00:00:00Z", issued_at: "2026-11-08T00:00:00Z" },
		{ role: "inviter", code: "EP-JJJJ-KKKK-MMMM-NNNN", validity_days: 20, status: "disabled", claimed_strategy_slug: null, claimed_at: null, issued_at: null },
	],
	...extra,
})

describe("ReferralSection", () => {
	beforeAll(async () => { await initializeI18n("zh-CN") })
	afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

	it("shows the invite code, the rules, the count and each reward code", async () => {
		const host = stubOperations({ "account.referral.get": () => state() })
		const onRedeem = vi.fn()
		render(<ReferralSection onRedeem={onRedeem} />)
		expect(screen.getByText("正在加载邀请信息…")).toBeTruthy()
		expect(await screen.findByText("AR-7K3M-9QX2")).toBeTruthy()
		expect(host.calls).toEqual([{ operation: "account.referral.get", args: { locale: "zh-CN" } }])
		expect(screen.getByRole("heading", { name: "我的邀请" })).toBeTruthy()
		expect(screen.getByText("好友注册时填写你的邀请码，你获得 20 天、好友获得 10 天的通用兑换码，可兑换任意一个达人策略。")).toBeTruthy()
		expect(screen.getByText("已邀请人数：3")).toBeTruthy()
		const rows = screen.getAllByRole("row").slice(1).map((row) => within(row).getAllByRole("cell").slice(0, 4).map((cell) => cell.textContent))
		expect(rows).toEqual([
			[UNUSED, "20 天", "未使用", "邀请奖励"],
			["EP-EEEE-FFFF-GGGG-HHHH", "10 天", "已使用 · alpha-trend", "注册奖励"],
			["EP-JJJJ-KKKK-MMMM-NNNN", "20 天", "已停用", "邀请奖励"],
		])
		// Only an unused code can be taken to the redeem dialog.
		expect(screen.getAllByRole("button", { name: /^使用兑换码 / })).toHaveLength(1)
		fireEvent.click(screen.getByRole("button", { name: `使用兑换码 ${UNUSED}` }))
		expect(onRedeem).toHaveBeenCalledWith(UNUSED)
	})

	it("copies the invite code", async () => {
		stubOperations({ "account.referral.get": () => state({ rewards: [] }) })
		const writeText = vi.fn(async () => undefined)
		vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } })
		render(<ReferralSection />)
		fireEvent.click(await screen.findByRole("button", { name: "复制邀请码" }))
		await waitFor(() => expect(screen.getByRole("button", { name: "已复制" })).toBeTruthy())
		expect(writeText).toHaveBeenCalledWith("AR-7K3M-9QX2")
		expect(screen.getByText("还没有奖励兑换码。")).toBeTruthy()
	})

	it("is absent when the Server has no invite programme, or the programme is off without rewards", async () => {
		const host = stubOperations({ "account.referral.get": () => failed("referral_unavailable") })
		const first = render(<ReferralSection />)
		await waitFor(() => expect(host.calls).toHaveLength(1))
		await waitFor(() => expect(first.container.textContent).toBe(""))
		cleanup()
		stubOperations({ "account.referral.get": () => state({ enabled: false, rewards: [] }) })
		const second = render(<ReferralSection />)
		await waitFor(() => expect(second.container.textContent).toBe(""))
	})

	it("keeps earlier reward codes usable while the programme is off", async () => {
		stubOperations({ "account.referral.get": () => state({ enabled: false }) })
		render(<ReferralSection onRedeem={() => undefined} />)
		expect(await screen.findByText("邀请活动暂未开启，已获得的兑换码仍可使用。")).toBeTruthy()
		expect(screen.queryByText("AR-7K3M-9QX2")).toBeNull()
		expect(screen.getByRole("button", { name: `使用兑换码 ${UNUSED}` })).toBeTruthy()
	})

	it("offers a retry when the read fails for another reason", async () => {
		let answers = 0
		stubOperations({ "account.referral.get": () => (++answers === 1 ? failed("auth_service_unavailable") : state()) })
		render(<ReferralSection />)
		expect((await screen.findByRole("alert")).textContent).toContain("无法加载邀请信息。")
		fireEvent.click(screen.getByRole("button", { name: "重试" }))
		expect(await screen.findByText("AR-7K3M-9QX2")).toBeTruthy()
	})
})
