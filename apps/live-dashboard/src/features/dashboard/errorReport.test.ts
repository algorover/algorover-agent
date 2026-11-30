import { beforeAll, expect, it } from "vitest"
import { initializeI18n } from "../../i18n"
import { errorReport, localTime } from "./errorReport"

const at = "2026-10-19T14:41:03.000Z"
const context = { page: "Strategies", version: "Local · v1.2.7" }

beforeAll(async () => { await initializeI18n("en") })

it("names the failure, where and when, and asks for diagnosis by its reference", () => {
	expect(errorReport({ message: "Could not deploy the strategy", at, code: "configuration_invalid",
		operation: "trading.instance.prepare", request_id: "req_1", diagnostic_id: "diag_1" }, context)).toBe([
		"[AlgoRover error]",
		`Time: ${localTime(at)}`,
		"Page: Strategies",
		"Operation: trading.instance.prepare",
		"Message: Could not deploy the strategy",
		"Error code: configuration_invalid",
		"Request ID: req_1",
		"Diagnostic ID: diag_1",
		"Version: Local · v1.2.7",
		"Use the AlgoRover diagnosis tool to find the cause of this error by the ID above.",
	].join("\n"))
})

it("leaves out what it does not know and asks for diagnosis by time", () => {
	const report = errorReport({ message: "Could not load local state", at }, context)
	expect(report).not.toMatch(/Operation|Error code|Request ID|Diagnostic ID/)
	expect(report.split("\n").at(-1)).toBe("Use the AlgoRover diagnosis tool to find the cause of this error by the time above.")
})

it("writes local wall time with its UTC offset", () => {
	expect(localTime(at)).toMatch(/^2026-10-(19|20) \d{2}:\d{2}:03 \(UTC[+-]\d{1,2}(:\d{2})?\)$/)
	expect(localTime("not a time")).toBe("not a time")
})
