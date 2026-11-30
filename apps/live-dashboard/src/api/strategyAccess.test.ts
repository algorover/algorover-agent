import { afterEach, describe, expect, it, vi } from "vitest"
import { stubOperations } from "../test/operations"
import { JobFailure } from "./jobs"
import { OperationError } from "./operations"
import { formatRedeemInput, isEntitlementCode, isEntitlementRequired, loadStrategyAccess } from "./strategyAccess"

describe("strategy access", () => {
	afterEach(() => vi.unstubAllGlobals())

	it("formats typed codes for display only", () => {
		expect(formatRedeemInput("ep7k3m 9qx2h8wd4trc")).toBe("EP-7K3M-9QX2-H8WD-4TRC")
		expect(formatRedeemInput("7k3m9qx2")).toBe("7K3M-9QX2")
		expect(formatRedeemInput("EP")).toBe("EP")
		expect(formatRedeemInput("EP-7K3M-9QX2-H8WD-4TRC-EXTRA")).toBe("EP-7K3M-9QX2-H8WD-4TRC")
	})

	it("recognizes an entitlement refusal from an operation or an install job", () => {
		expect(isEntitlementRequired(new OperationError("entitlement_required"))).toBe(true)
		expect(isEntitlementRequired(new JobFailure("needs a code", "entitlement_required"))).toBe(true)
		expect(isEntitlementRequired(new JobFailure("quota", "download_quota_exceeded"))).toBe(false)
		expect(isEntitlementRequired(new Error("entitlement_required"))).toBe(false)
		// A redeem code answers both missing and lapsed access; other refusals are not about codes.
		expect(isEntitlementCode("entitlement_required")).toBe(true)
		expect(isEntitlementCode("entitlement_expired")).toBe(true)
		expect(isEntitlementCode("strategy_access_unavailable")).toBe(false)
		expect(isEntitlementCode(undefined)).toBe(false)
	})

	it("reads access per slug and treats a failed lookup as unknown", async () => {
		const { calls } = stubOperations({
			"catalog.strategy.access": (args) => ({
				items: (args.slugs as string[]).map((slug) => slug === "paid"
					? { slug, mode: "redeem_code", entitled: false, expires_at: "2026-10-01T00:00:00Z" }
					: { slug, mode: "open", entitled: false }),
			}),
		})
		// A lapsed entitlement keeps its expiry; a reply without one (an older Host) reads as none.
		expect(await loadStrategyAccess(["paid", "free", "paid"])).toEqual({
			paid: { mode: "redeem_code", entitled: false, expires_at: "2026-10-01T00:00:00Z" },
			free: { mode: "open", entitled: false, expires_at: null },
		})
		expect(calls[0].args).toEqual({ slugs: ["paid", "free"] })
		stubOperations({})
		expect(await loadStrategyAccess(["paid"])).toEqual({})
		expect(await loadStrategyAccess([])).toEqual({})
	})
})
