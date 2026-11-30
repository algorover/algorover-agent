// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "@/i18n"
import { accessTime } from "@/api/strategyAccess"
import { LocaleProvider } from "../../i18n/LocaleProvider"
import { failed, stubOperations } from "../../test/operations"
import { RedeemDialog } from "./RedeemDialog"

const CODE = "EP-7K3M-9QX2-H8WD-4TRC"
const resolved = (slug: string, name: string, extra: Record<string, unknown> = {}) => ({
	code_status: "available",
	validity_days: 30,
	strategy: { slug, name, available: true, access_mode: "redeem_code", current_version: "1.2.0", content_sha256: "c".repeat(64) },
	agent: { display_name: "Emma" },
	viewer: { entitled: false, used_by_viewer: false, expires_at: null },
	...extra,
})
const entitlement = (expiresAt: string) => ({ status: "active", granted_at: "2026-10-12T00:00:00Z", expires_at: expiresAt })

async function show(props: Partial<Parameters<typeof RedeemDialog>[0]> = {}) {
	await initializeI18n("en")
	const onInstall = vi.fn(async () => true)
	const onLoginRequired = vi.fn()
	const onClose = vi.fn()
	render(
		<LocaleProvider initialLocale="en">
			<RedeemDialog request={{ slug: "alpha", name: "Alpha", code: CODE }} authenticated
				onClose={onClose} onLoginRequired={onLoginRequired} onInstall={onInstall} {...props} />
		</LocaleProvider>,
	)
	return { onInstall, onLoginRequired, onClose }
}

describe("RedeemDialog", () => {
	afterEach(() => {
		cleanup()
		vi.unstubAllGlobals()
	})

	it("previews a code, then redeems it once and installs the current version", async () => {
		const claims: Array<Record<string, unknown>> = []
		const { calls } = stubOperations({
			"redeem.code.resolve": () => resolved("alpha", "Alpha"),
			"redeem.code.claim": (args) => {
				claims.push(args)
				return { result: "claimed", strategy: { slug: "alpha", name: "Alpha" }, entitlement: entitlement("2026-11-11T00:00:00Z") }
			},
		})
		const { onInstall, onClose } = await show()
		expect(await screen.findByText("Alpha · Pro Trader: Emma")).toBeTruthy()
		expect(screen.getByText("Valid for 30 days after redeeming")).toBeTruthy()
		expect(screen.getByText(/^Estimated access until .+ after redeeming; the redeem result is final\.$/)).toBeTruthy()
		expect(calls.map((call) => call.operation)).toEqual(["redeem.code.resolve"])
		fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
		await waitFor(() => expect(onInstall).toHaveBeenCalledWith({ slug: "alpha", name: "Alpha", version: "1.2.0" }))
		expect(claims).toHaveLength(1)
		expect(claims[0].code).toBe(CODE)
		expect(String(claims[0].idempotency_key)).toMatch(/^redeem-/)
		// The result stays on screen: the expiry the code gave, until the user closes the dialog.
		expect(await screen.findByText(`Redeemed. Access is valid until ${accessTime("2026-11-11T00:00:00Z")}.`)).toBeTruthy()
		expect(screen.getByText("Alpha is installed.")).toBeTruthy()
		expect(onClose).not.toHaveBeenCalled()
		fireEvent.click(screen.getByRole("button", { name: "Done" }))
		expect(onClose).toHaveBeenCalled()
	})

	it("renews a held strategy with an unused code without installing, from the current expiry", async () => {
		const claims: Array<Record<string, unknown>> = []
		stubOperations({
			"redeem.code.resolve": () => resolved("alpha", "Alpha", {
				viewer: { entitled: true, used_by_viewer: false, expires_at: "2030-01-01T00:00:00Z" } }),
			"redeem.code.claim": (args) => {
				claims.push(args)
				return { result: "renewed", strategy: { slug: "alpha", name: "Alpha" }, entitlement: entitlement("2030-01-31T00:00:00Z"),
					previous_expires_at: "2030-01-01T00:00:00Z" }
			},
		})
		const { onInstall, onClose } = await show()
		expect(await screen.findByText(`Your access is valid until ${accessTime("2030-01-01T00:00:00Z")}.`)).toBeTruthy()
		expect(screen.getByText(`Estimated access until ${accessTime("2030-01-31T00:00:00Z")} after renewing; the renewal result is final.`)).toBeTruthy()
		expect(screen.getByRole("button", { name: "Install" })).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Renew" }))
		expect(await screen.findByText(`Renewed. Access extended from ${accessTime("2030-01-01T00:00:00Z")} to ${accessTime("2030-01-31T00:00:00Z")}.`)).toBeTruthy()
		expect(claims).toHaveLength(1)
		expect(onInstall).not.toHaveBeenCalled()
		fireEvent.click(screen.getByRole("button", { name: "Done" }))
		expect(onClose).toHaveBeenCalled()
	})

	it("offers no renewal on access without an expiry, and leaves the code unused", async () => {
		const { calls } = stubOperations({ "redeem.code.resolve": () => resolved("alpha", "Alpha", {
			viewer: { entitled: true, used_by_viewer: false, expires_at: null } }) })
		const { onInstall } = await show()
		fireEvent.click(await screen.findByRole("button", { name: "Install" }))
		await waitFor(() => expect(onInstall).toHaveBeenCalledOnce())
		expect(screen.queryByRole("button", { name: "Renew" })).toBeNull()
		expect(calls.some((call) => call.operation === "redeem.code.claim")).toBe(false)
	})

	it("says when access lapsed and restores it with a code, then installs", async () => {
		stubOperations({
			"redeem.code.resolve": () => resolved("alpha", "Alpha", {
				viewer: { entitled: false, used_by_viewer: false, expires_at: "2020-01-01T00:00:00Z" } }),
			"redeem.code.claim": () => ({ result: "renewed", strategy: { slug: "alpha", name: "Alpha" },
				entitlement: entitlement("2030-01-31T00:00:00Z"), previous_expires_at: "2020-01-01T00:00:00Z" }),
		})
		const { onInstall } = await show()
		expect(await screen.findByText(`Your access expired on ${accessTime("2020-01-01T00:00:00Z")}. Redeeming restores it.`)).toBeTruthy()
		expect(screen.queryByRole("button", { name: "Renew" })).toBeNull()
		fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
		await waitFor(() => expect(onInstall).toHaveBeenCalledOnce())
		expect(await screen.findByText(/^Renewed\. Access extended from .+ to .+\.$/)).toBeTruthy()
		expect(screen.getByText("Alpha is installed.")).toBeTruthy()
	})

	it("offers to switch to the code's own strategy without using the code", async () => {
		const { calls } = stubOperations({ "redeem.code.resolve": () => resolved("beta", "Beta") })
		await show()
		expect(await screen.findByText("This code is for Beta. Switch to Beta to redeem it?")).toBeTruthy()
		expect((screen.getByRole("button", { name: "Redeem and install" }) as HTMLButtonElement).disabled).toBe(true)
		fireEvent.click(screen.getByRole("button", { name: "Go to Beta" }))
		expect((screen.getByRole("button", { name: "Redeem and install" }) as HTMLButtonElement).disabled).toBe(false)
		expect(calls.some((call) => call.operation === "redeem.code.claim")).toBe(false)
	})

	it("installs without a code when the account already has the strategy, and explains a used code", async () => {
		const { calls } = stubOperations({ "redeem.code.resolve": () => resolved("alpha", "Alpha", {
			viewer: { entitled: true, used_by_viewer: false, expires_at: "2030-01-01T00:00:00Z" } }) })
		const { onInstall, onClose } = await show()
		expect(await screen.findByText(/already has this strategy/)).toBeTruthy()
		fireEvent.click(screen.getByRole("button", { name: "Install" }))
		await waitFor(() => expect(onInstall).toHaveBeenCalledOnce())
		// No code was used, so there is no new expiry to show: the dialog closes as before.
		await waitFor(() => expect(onClose).toHaveBeenCalled())
		expect(calls.some((call) => call.operation === "redeem.code.claim")).toBe(false)
		cleanup()

		stubOperations({ "redeem.code.resolve": () => resolved("alpha", "Alpha", { code_status: "used" }) })
		await show()
		expect(await screen.findByText(/already used by another account/)).toBeTruthy()
		expect((screen.getByRole("button", { name: "Redeem and install" }) as HTMLButtonElement).disabled).toBe(true)
	})

	it("does not offer an install without a current Live version, even to an entitled account", async () => {
		stubOperations({ "redeem.code.resolve": () => resolved("alpha", "Alpha", {
			viewer: { entitled: true, used_by_viewer: true, expires_at: "2030-01-01T00:00:00Z" },
			strategy: { slug: "alpha", name: "Alpha", available: false, access_mode: "redeem_code", current_version: null, content_sha256: null },
		}) })
		const { onInstall } = await show()
		expect(await screen.findByText(/cannot be installed right now/)).toBeTruthy()
		expect((screen.getByRole("button", { name: "Install" }) as HTMLButtonElement).disabled).toBe(true)
		expect(onInstall).not.toHaveBeenCalled()
	})

	it("keeps the code for after sign-in and shows server refusals", async () => {
		stubOperations({ "redeem.code.resolve": () => resolved("alpha", "Alpha", { viewer: undefined }) })
		const { onLoginRequired } = await show({ authenticated: false })
		fireEvent.click(await screen.findByRole("button", { name: "Redeem and install" }))
		expect(onLoginRequired).toHaveBeenCalledWith({ slug: "alpha", name: "Alpha", code: CODE })
		cleanup()

		stubOperations({ "redeem.code.resolve": () => { throw new Error("redeem_code_invalid") } })
		await show()
		expect(await screen.findByText("This redeem code does not exist. Check it and try again.")).toBeTruthy()
	})

	describe("a universal code", () => {
		const universal = (extra: Record<string, unknown> = {}) => ({
			code_status: "available", validity_days: 20, universal: true, claimed_strategy: null, strategy: null, agent: null,
			viewer: { entitled: false, used_by_viewer: false, expires_at: null, expired: false },
			...extra,
		})
		const catalog = (args: Record<string, unknown>) => ({
			strategies: [
				{ slug: "alpha", name: "Alpha", summary: "Trend following", version: "1.2.0" },
				{ slug: "beta", name: "Beta", summary: "Mean reversion", version: "2.0.1" },
			].filter((item) => item.name.toLowerCase().includes(String(args.query ?? "").toLowerCase())),
			total: 2,
		})
		const claimed = (slug: string, name: string) => ({ result: "claimed", strategy: { slug, name }, entitlement: entitlement("2026-11-30T00:00:00Z") })

		it("opened from a strategy is used on that strategy and installs it", async () => {
			const { calls } = stubOperations({
				"redeem.code.resolve": () => universal(),
				"redeem.code.claim": () => claimed("alpha", "Alpha"),
			})
			const { onInstall } = await show({ request: { slug: "alpha", name: "Alpha", version: "1.2.0", code: CODE } })
			expect(await screen.findByText("Universal redeem code · will be used on Alpha for 20 days")).toBeTruthy()
			expect(calls.some((call) => call.operation === "catalog.strategy.browse")).toBe(false)
			fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
			await waitFor(() => expect(onInstall).toHaveBeenCalledWith({ slug: "alpha", name: "Alpha", version: "1.2.0" }))
			const claim = calls.find((call) => call.operation === "redeem.code.claim")
			expect(claim?.args).toMatchObject({ code: CODE, strategy_slug: "alpha" })
			expect(await screen.findByText(`Redeemed. Access is valid until ${accessTime("2026-11-30T00:00:00Z")}.`)).toBeTruthy()
			expect(screen.getByText("Alpha is installed.")).toBeTruthy()
		})

		it("opened without a strategy asks for one Invite-only strategy first", async () => {
			const { calls } = stubOperations({
				"redeem.code.resolve": () => universal(),
				"catalog.strategy.browse": catalog,
				"redeem.code.claim": () => claimed("beta", "Beta"),
			})
			const { onInstall } = await show({ request: { code: CODE } })
			expect(await screen.findByText(/^Universal redeem code · good for any one Invite-only strategy, for 20 days\./)).toBeTruthy()
			expect((screen.getByRole("button", { name: "Redeem and install" }) as HTMLButtonElement).disabled).toBe(true)
			expect(await screen.findByRole("button", { name: /Alpha/ })).toBeTruthy()
			expect(calls.find((call) => call.operation === "catalog.strategy.browse")?.args)
				.toMatchObject({ query: "", access: "redeem_code", page: 1 })
			fireEvent.change(screen.getByLabelText("Search Invite-only strategies"), { target: { value: "bet" } })
			fireEvent.click(screen.getByRole("button", { name: "Search" }))
			await waitFor(() => expect(screen.queryByRole("button", { name: /Alpha/ })).toBeNull())
			fireEvent.click(await screen.findByRole("button", { name: /Beta/ }))
			expect(screen.getByText("Universal redeem code · will be used on Beta for 20 days")).toBeTruthy()
			// The choice can be taken back before the code is used.
			fireEvent.click(screen.getByRole("button", { name: "Choose another" }))
			fireEvent.click(await screen.findByRole("button", { name: /Beta/ }))
			fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
			await waitFor(() => expect(onInstall).toHaveBeenCalledWith({ slug: "beta", name: "Beta", version: "2.0.1" }))
			expect(calls.find((call) => call.operation === "redeem.code.claim")?.args).toMatchObject({ code: CODE, strategy_slug: "beta" })
			expect(await screen.findByText("Beta is installed.")).toBeTruthy()
		})

		it("asks for another strategy when this one is held without an expiry, with a new key", async () => {
			const claims: Array<Record<string, unknown>> = []
			stubOperations({
				"redeem.code.resolve": () => universal(),
				"catalog.strategy.browse": catalog,
				"redeem.code.claim": (args) => {
					claims.push(args)
					return args.strategy_slug === "alpha"
						? { result: "already_entitled", strategy: { slug: "alpha", name: "Alpha" }, entitlement: { status: "active", granted_at: "2026-10-12T00:00:00Z", expires_at: null } }
						: claimed("beta", "Beta")
				},
			})
			const { onInstall } = await show({ request: { slug: "alpha", name: "Alpha", version: "1.2.0", code: CODE } })
			fireEvent.click(await screen.findByRole("button", { name: "Redeem and install" }))
			expect((await screen.findByRole("alert")).textContent).toBe(
				"Your account already holds Alpha with no expiry, so there is nothing to redeem. The code was not used. Choose another Invite-only strategy.")
			expect(onInstall).not.toHaveBeenCalled()
			fireEvent.click(await screen.findByRole("button", { name: /Beta/ }))
			fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
			await waitFor(() => expect(onInstall).toHaveBeenCalledWith({ slug: "beta", name: "Beta", version: "2.0.1" }))
			expect(claims.map((args) => args.strategy_slug)).toEqual(["alpha", "beta"])
			expect(claims[0].idempotency_key).not.toBe(claims[1].idempotency_key)
		})

		it.each([
			["redeem_strategy_not_eligible", "This code cannot be used on that strategy. The code was not used. Choose another Invite-only strategy."],
			["redeem_strategy_required", "This is a Universal redeem code. Choose the Invite-only strategy to redeem first. The code was not used."],
		])("returns to the strategy list when the claim is refused as %s", async (code, text) => {
			stubOperations({
				"redeem.code.resolve": () => universal(),
				"catalog.strategy.browse": catalog,
				"redeem.code.claim": () => failed(code),
			})
			const { onInstall } = await show({ request: { slug: "alpha", name: "Alpha", version: "1.2.0", code: CODE } })
			fireEvent.click(await screen.findByRole("button", { name: "Redeem and install" }))
			expect((await screen.findByRole("alert")).textContent).toBe(text)
			expect(await screen.findByRole("button", { name: /Beta/ })).toBeTruthy()
			expect(onInstall).not.toHaveBeenCalled()
		})

		it("says where a used code went, and that a disabled one cannot be used", async () => {
			const { calls } = stubOperations({ "redeem.code.resolve": () => universal({
				code_status: "used", claimed_strategy: { slug: "alpha", name: "Alpha" },
				viewer: { entitled: false, used_by_viewer: true, expires_at: null, expired: false } }) })
			await show({ request: { code: CODE } })
			expect(await screen.findByText("Your account already used this Universal redeem code on Alpha.")).toBeTruthy()
			expect((screen.getByRole("button", { name: "Redeem and install" }) as HTMLButtonElement).disabled).toBe(true)
			expect(calls.map((call) => call.operation)).toEqual(["redeem.code.resolve"])
			cleanup()
			stubOperations({ "redeem.code.resolve": () => universal({ code_status: "used" }) })
			await show({ request: { code: CODE } })
			expect(await screen.findByText("This Universal redeem code was already used by another account.")).toBeTruthy()
			cleanup()
			stubOperations({ "redeem.code.resolve": () => universal({ code_status: "disabled" }) })
			await show({ request: { slug: "alpha", name: "Alpha", code: CODE } })
			expect(await screen.findByText("This Universal redeem code has been disabled.")).toBeTruthy()
		})

		it("keeps the chosen strategy through sign-in, and unlocks without installing when no version is known", async () => {
			stubOperations({ "redeem.code.resolve": () => universal(), "catalog.strategy.browse": catalog,
				"redeem.code.claim": () => claimed("alpha", "Alpha") })
			const signedOut = await show({ request: { code: CODE }, authenticated: false })
			fireEvent.click(await screen.findByRole("button", { name: /Beta/ }))
			fireEvent.click(screen.getByRole("button", { name: "Redeem and install" }))
			expect(signedOut.onLoginRequired).toHaveBeenCalledWith({ slug: "beta", name: "Beta", version: "2.0.1", code: CODE })
			cleanup()
			const { onInstall } = await show({ request: { slug: "alpha", name: "Alpha", code: CODE } })
			fireEvent.click(await screen.findByRole("button", { name: "Redeem and install" }))
			expect(await screen.findByText("Alpha is unlocked. Install it from the Marketplace.")).toBeTruthy()
			expect(onInstall).not.toHaveBeenCalled()
			expect(screen.getByRole("button", { name: "Done" })).toBeTruthy()
		})
	})
})
