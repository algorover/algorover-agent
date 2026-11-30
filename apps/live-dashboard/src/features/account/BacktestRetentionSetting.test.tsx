// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { stubOperations } from "../../test/operations"
import { BacktestRetentionSetting } from "./BacktestRetentionSetting"

const DEFAULTS = { max_age_days: 30, max_runs_per_strategy: 50 }

describe("BacktestRetentionSetting", () => {
	afterEach(() => {
		cleanup()
		vi.restoreAllMocks()
		vi.unstubAllGlobals()
	})

	it("shows the saved limits and saves both, with 0 for no limit", async () => {
		const host = stubOperations({
			"backtest.retention.get": () => DEFAULTS,
			"backtest.retention.set": (args) => args,
		})
		await initializeI18n("en")
		render(<BacktestRetentionSetting />)

		const days = await screen.findByLabelText("Days to keep") as HTMLInputElement
		const runs = screen.getByLabelText("Results per strategy") as HTMLInputElement
		expect([days.value, runs.value]).toEqual(["30", "50"])
		const save = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement
		expect(save.disabled).toBe(true)

		fireEvent.change(days, { target: { value: "0" } })
		fireEvent.change(runs, { target: { value: "20" } })
		fireEvent.click(save)

		expect((await screen.findByRole("status")).textContent).toBe("Saved. Applies after the next backtest or when the Runtime starts.")
		expect(host.calls[1]).toEqual({ operation: "backtest.retention.set", args: { max_age_days: 0, max_runs_per_strategy: 20 } })
		expect(save.disabled).toBe(true)
	})

	it("does not save a value outside the allowed range", async () => {
		const host = stubOperations({ "backtest.retention.get": () => DEFAULTS })
		await initializeI18n("en")
		render(<BacktestRetentionSetting />)

		const days = await screen.findByLabelText("Days to keep")
		fireEvent.change(days, { target: { value: "3651" } })

		expect(screen.getByText("Enter a whole number from 0 to 3650.")).toBeTruthy()
		expect(days.getAttribute("aria-invalid")).toBe("true")
		expect((screen.getByRole("button", { name: "Save" }) as HTMLButtonElement).disabled).toBe(true)
		for (const value of ["1.5", "-1", ""]) {
			fireEvent.change(days, { target: { value } })
			expect(days.getAttribute("aria-invalid"), value).toBe("true")
		}
		fireEvent.change(days, { target: { value: "3650" } })
		expect(days.getAttribute("aria-invalid")).toBe("false")
		expect(host.operations()).toEqual(["backtest.retention.get"])
	})

	it("explains a failed save and a failed read", async () => {
		stubOperations({
			"backtest.retention.get": () => DEFAULTS,
			"backtest.retention.set": () => { throw new Error("invalid_input") },
		})
		await initializeI18n("zh-CN")
		render(<BacktestRetentionSetting />)

		fireEvent.change(await screen.findByLabelText("保留天数"), { target: { value: "7" } })
		fireEvent.click(screen.getByRole("button", { name: "保存" }))
		expect((await screen.findByRole("alert")).textContent).toBe("无法保存回测结果保留设置，请重试。")

		cleanup()
		stubOperations({ "backtest.retention.get": () => { throw new Error("account_required") } })
		render(<BacktestRetentionSetting />)
		await waitFor(() => expect(screen.getByText("无法读取回测结果保留设置。")).toBeTruthy())
	})
})
