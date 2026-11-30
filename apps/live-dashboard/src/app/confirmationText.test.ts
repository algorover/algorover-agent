import { beforeAll, describe, expect, it } from "vitest"
import { initializeI18n } from "../i18n"
import type { Confirmation } from "../api/operations"
import { confirmationDialog } from "./confirmationText"

const record = (summary = "Stop a strategy instance.\n\nExact intent: {\"instance_id\":\"si_1\"}"): Confirmation =>
	({ result_ref: "rr_1", revision: 0, binding_id: "b", snapshot: { kind: "attended_confirmation", title: "Stop strategy instance", summary } })

// Every start carries the same API key advice as the in-chat card (ADR 0022).
const SAFETY = "请使用没有提现权限的交易所 API Key；AlgoRover 从不需要提现。"

describe("confirmation dialog", () => {
	beforeAll(async () => { await initializeI18n("zh-CN") })

	it("asks in the page language with the strategy name, per stop policy", () => {
		const keep = confirmationDialog(record(), { operationId: "trading.instance.stop", args: { stop_policy: "keep" }, context: { name: "趋势 Alpha" } })
		expect(keep).toMatchObject({ title: "停止 趋势 Alpha？", confirmLabel: "停止", destructive: false })
		const flatten = confirmationDialog(record(), { operationId: "trading.instance.stop", args: { stop_policy: "flatten" }, context: { name: "趋势 Alpha" } })
		expect(flatten).toMatchObject({ title: "停止并平仓 趋势 Alpha？", confirmLabel: "停止并平仓", destructive: true })
	})

	it("warns before real funds trade", () => {
		const live = confirmationDialog(record(), { operationId: "trading.instance.start", args: { venue: "BINANCE", mode: "live" },
			context: { name: "趋势 Alpha", preset: "default" } })
		expect(live.title).toBe("启动 趋势 Alpha（实盘）？")
		expect(live.description).toContain("BINANCE 实盘使用真实资金")
		expect(live.destructive).toBe(true)
	})

	it("names the market of a position", () => {
		const close = confirmationDialog(record(), { operationId: "trading.exposure.flatten", args: { instrument_id: "BTCUSDT-PERP.BINANCE" }, context: {} })
		expect(close.title).toBe("平掉 BTCUSDT Perp 的持仓？")
	})

	it("confirms the prepared deployment as the engine froze it, not the page's context", () => {
		const prepared = { prepared_ref: "pi_1", mode: "live", venue: "BINANCE", expires_at: "2026-10-07T00:10:00Z",
			summary: { strategy: "trend-alpha", version: "1.2.3", preset: "aggressive", leverage: 9, order_multiplier: 9 },
			plan: { instruments: [{ instrument_id: "BTCUSDT-PERP.BINANCE", bar_types: ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"],
				leverage: 5, leverage_control: "set_and_verify" }], starting_capital_policy: "exchange_account_total_at_start_v1",
				resume: "none", max_total_exposure_fraction: 0.5,
				notices: [{ code: "position_mode_unverified", parameters: { venue: "BINANCE" } }] } }
		const dialog = confirmationDialog({ ...record(), details: { kind: "trading_prepared_intent", prepared } },
			{ operationId: "trading.instance.start", args: { venue: "BINANCE", mode: "demo", prepared_ref: "pi_1" },
				context: { name: "趋势 Alpha", preset: "default", venue: "OKX", mode: "demo" } })
		expect(dialog.title).toBe("启动 趋势 Alpha（实盘）？")
		expect(dialog.description).toContain("aggressive")
		expect(dialog.description).not.toContain("default")
		expect(dialog.destructive).toBe(true)
		const facts = Object.fromEntries((dialog.facts ?? []).map((fact) => [fact.label, fact.value]))
		expect(facts).toMatchObject({ "策略": "趋势 Alpha 1.2.3", "配置": "aggressive", "交易所": "BINANCE", "模式": "实盘",
			"市场": "BTCUSDT Perp", "K 线": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "下单倍数": "9×",
			"最大总敞口": "50%", "初始资金": "策略启动时交易所账户的总余额" })
		// After-restart behaviour and the confirmation deadline read as facts about the strategy: not shown.
		expect(Object.keys(facts)).not.toContain("重启后")
		expect(Object.keys(facts)).not.toContain("确认截止")
		expect(dialog.warnings).toEqual(["无法读取 BINANCE 账户当前是单向还是双向。若与本策略要求不符，交易所会在下单时拒绝。", SAFETY])
	})

	it("names the saved configuration the engine froze, with its base preset apart", () => {
		const prepared = { prepared_ref: "pi_1", mode: "demo", venue: "BINANCE", expires_at: "2026-10-07T00:10:00Z",
			summary: { strategy: "trend-alpha", version: "1.2.3", preset: "default", configuration: { name: "api-1445-binance", revision: 1 } } }
		const dialog = confirmationDialog({ ...record(), details: { kind: "trading_prepared_intent", prepared } },
			{ operationId: "trading.instance.start", args: { venue: "BINANCE", mode: "demo", prepared_ref: "pi_1" },
				context: { name: "趋势 Alpha", preset: "something-else", venue: "BINANCE", mode: "demo" } })
		expect(dialog.description).toBe("在 BINANCE 模拟盘按配置「api-1445-binance r1」运行该策略。")
		const facts = Object.fromEntries((dialog.facts ?? []).map((fact) => [fact.label, fact.value]))
		expect(facts).toMatchObject({ "配置": "api-1445-binance r1", "基础预设": "default" })
	})

	it("uses the prepared summary when an older preparation has no plan", () => {
		const prepared = { prepared_ref: "pi_1", mode: "demo", venue: "BINANCE", expires_at: "2026-10-07T00:10:00Z", plan: null,
			summary: { strategy: "trend-alpha", version: "1.2.3", preset: "default", instruments: ["ETHUSDT-PERP.BINANCE"], leverage: 3 } }
		const dialog = confirmationDialog({ ...record(), details: { kind: "trading_prepared_intent", prepared } },
			{ operationId: "trading.instance.start", args: { venue: "BINANCE", mode: "demo" }, context: {} })
		const facts = Object.fromEntries((dialog.facts ?? []).map((fact) => [fact.label, fact.value]))
		expect(facts).toMatchObject({ "市场": "ETHUSDT Perp", "模式": "模拟盘" })
		expect(facts).not.toHaveProperty("下单倍数")
		expect(facts).not.toHaveProperty("杠杆")
		expect(dialog.warnings).toEqual([SAFETY])
	})

	it("words a stop by the button the user pressed", () => {
		const close = confirmationDialog(record(), { operationId: "trading.instance.stop", args: { stop_policy: "flatten" },
			context: { name: "趋势 Alpha", action: "flatten_market", state: "" } })
		expect(close).toMatchObject({ title: "平掉 趋势 Alpha 的持仓？", destructive: true })
		const keep = confirmationDialog(record(), { operationId: "trading.instance.stop", args: { stop_policy: "keep" },
			context: { name: "趋势 Alpha", action: "switch_to_keep", state: "flattening" } })
		expect(keep.title).toBe("改为保留 趋势 Alpha 的持仓？")
		const cancel = confirmationDialog(record(), { operationId: "trading.instance.stop", args: { stop_policy: "keep" },
			context: { name: "趋势 Alpha", action: "cancel_close", state: "stopped" } })
		expect(cancel).toMatchObject({ title: "取消 趋势 Alpha 的平仓？", confirmLabel: "取消平仓", destructive: false })
		expect(cancel.description).toContain("撤单经交易所确认后")
	})

	it("shows the newest local backtest beside a start, and what a stop touches (ADR 0022)", () => {
		const prepared = { prepared_ref: "pi_1", mode: "demo", venue: "BINANCE", summary: { strategy: "trend-alpha", version: "1.2.3" } }
		const start = confirmationDialog({ ...record(), details: { kind: "trading_prepared_intent", prepared,
			evidence: { run_ref: "r1", metrics: { return_pct: 4.5, max_drawdown_pct: 2, sharpe: 1.1 } } } },
		{ operationId: "trading.instance.start", args: { venue: "BINANCE", mode: "demo" }, context: {} })
		expect(Object.fromEntries((start.facts ?? []).map((fact) => [fact.label, fact.value]))["最近一次本地回测"])
			.toBe("回测窗口收益 4.5% · 最大回撤 2% · 夏普 1.1（历史模拟，不代表未来）")
		const stop = confirmationDialog({ ...record(), details: { kind: "trading_stop_review", operation: "stop", stop_policy: "keep", complete: true,
			positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "LONG", quantity: 0.01 }], open_orders: [] } },
		{ operationId: "trading.instance.stop", args: { stop_policy: "keep" }, context: { name: "趋势 Alpha" } })
		expect(stop.title).toBe("停止 趋势 Alpha？")
		expect(stop.facts).toEqual([{ label: "持仓", value: "BTCUSDT Perp 多 0.01" }, { label: "挂单", value: "无" }])
		expect(stop.warnings).toEqual([])
	})

	it("falls back to the Host's words without the raw argument dump", () => {
		const unknown = confirmationDialog(record(), { operationId: "some.new.operation", args: {}, context: {} })
		expect(unknown).toMatchObject({ title: "Stop strategy instance", description: "Stop a strategy instance." })
	})
})
