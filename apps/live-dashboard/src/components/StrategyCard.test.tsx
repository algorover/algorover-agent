// @vitest-environment jsdom
import { readFileSync } from "node:fs"
import { resolve } from "node:path"
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, beforeAll, expect, it } from "vitest"
import i18n, { initializeI18n } from "../i18n"
import { StrategyCard } from "./StrategyCard"

beforeAll(async () => { await initializeI18n("en") })
afterEach(cleanup)

const card = () => (
	<StrategyCard
		name="Net Grid · ETH 2"
		description=""
		assets="ETH"
		period=""
		metrics={{}}
		status="installed"
		onDelete={() => {}}
		onOpen={() => {}}
	/>
)

it("labels the delete button as an action, not as a delete failure", async () => {
	for (const [locale, label] of [
		["en", "Delete Net Grid · ETH 2"],
		["zh-CN", "删除 Net Grid · ETH 2"],
		["zh-TW", "刪除 Net Grid · ETH 2"],
		["ko", "Net Grid · ETH 2 삭제"],
	] as const) {
		await i18n.changeLanguage(locale)
		render(card())
		expect(screen.getByRole("button", { name: label })).toBeTruthy()
		cleanup()
	}
})

// jsdom does no layout, so the rules that keep the metrics in view are checked in the stylesheet: a card
// 390px tall with a two-line title and wrapped tags used to cut the metric values off (names only).
it("grows a card with its content instead of cutting the metrics off", () => {
	const css = readFileSync(resolve(process.cwd(), "src/components/StrategyCard.module.scss"), "utf8")
	const rules = (selector: string) =>
		[...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].filter((rule) => rule[1].trim() === selector).map((rule) => rule[2])
	const fixed = [...rules(".fixedHeight"), ...rules(".catalogCard.fixedHeight")]
	expect(fixed.length).toBeGreaterThanOrEqual(2)
	for (const body of fixed) expect(body).not.toMatch(/(^|[\s;])height:\s*\d+px/)
	expect(rules(".metrics")[0]).toMatch(/flex-shrink:\s*0/)
})
