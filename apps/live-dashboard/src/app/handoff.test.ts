import { describe, expect, it } from "vitest"
import { routeFromHash } from "./routes"
import { customStrategyTargetFromHash, liveTargetFromHash, redeemCodeFromHash, strategyTargetFromHash } from "./handoff"

const target = { kind: "strategy", slug: "trend-alpha", version: "1.2.3", content_sha256: "a".repeat(64) }

describe("Dashboard handoff", () => {
	it("accepts only one exact versioned strategy target fragment", () => {
		const hash = `#/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`
		expect(strategyTargetFromHash(hash)).toEqual(target)
		expect(strategyTargetFromHash("#/marketplace")).toBeNull()
		expect(strategyTargetFromHash(`#/_target/v1/strategy/trend-alpha/latest/${"a".repeat(64)}`)).toBeNull()
		expect(strategyTargetFromHash("#/_target/v1/strategy/trend-alpha/1.2.3/short")).toBeNull()
	})

	it("accepts a redeem code target and nothing else on that path", () => {
		expect(redeemCodeFromHash("#/_target/v1/redeem/EP-7K3M-9QX2-H8WD-4TRC")).toBe("EP-7K3M-9QX2-H8WD-4TRC")
		expect(redeemCodeFromHash("#/_target/v1/redeem/short")).toBeNull()
		expect(redeemCodeFromHash("#/_target/v1/redeem/EP%207K3M-9QX2-H8WD")).toBeNull()
		expect(redeemCodeFromHash(`#/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`)).toBeNull()
	})

	it("accepts a custom strategy target at its current or one exact revision", () => {
		expect(customStrategyTargetFromHash("#/_target/v1/custom/k7m2q9")).toEqual({ customId: "k7m2q9", revision: null })
		expect(customStrategyTargetFromHash("#/_target/v1/custom/k7m2q9/r12")).toEqual({ customId: "k7m2q9", revision: 12 })
		for (const hash of ["#/_target/v1/custom/K7M2Q9", "#/_target/v1/custom/k7m2q9/r0", "#/_target/v1/custom/k7m2q9/3",
			"#/_target/v1/custom/k7m2", "#/custom"]) expect(customStrategyTargetFromHash(hash)).toBeNull()
	})

	it("opens one trading account, and nothing that only looks like one", () => {
		expect(liveTargetFromHash("#/_target/v1/trading-account/GATEIO/live")).toEqual({ venue: "GATEIO", mode: "live", instanceId: null })
		expect(liveTargetFromHash("#/_target/v1/trading-account/GATEIO/demo/si_abc123")).toEqual({ venue: "GATEIO", mode: "demo", instanceId: "si_abc123" })
		for (const hash of ["#/live", "#/_target/v1/trading-account/gateio/live", "#/_target/v1/trading-account/GATEIO/paper",
			"#/_target/v1/trading-account/GATEIO/live/job_1", "#/_target/v1/trading-account/GATEIO/live/si_a/x", "#/_target/v1/trading-account/GATEIO"])
			expect(liveTargetFromHash(hash)).toBeNull()
	})

	it("lands a removed task link on the default page", () => {
		// Earlier plugin versions and old chat cards still hold these links.
		for (const hash of ["#/tasks", `#/_target/v1/task/view_${"0".repeat(32)}`]) expect(routeFromHash(hash)).toBe("marketplace")
	})
})
