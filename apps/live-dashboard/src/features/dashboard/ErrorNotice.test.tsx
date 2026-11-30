// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeAll, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { ErrorNotice } from "./ErrorNotice"

const error = { message: "Could not deploy the strategy", at: "2026-10-19T14:41:03.000Z", code: "configuration_invalid",
	operation: "trading.instance.prepare", request_id: "req_1" }
const context = { page: "Strategies", version: "Local · v1.2.7" }

const stubClipboard = (writeText: (text: string) => Promise<void>) =>
	Object.defineProperty(navigator, "clipboard", { value: { writeText: vi.fn(writeText) }, configurable: true })

beforeAll(async () => { await initializeI18n("en") })
afterEach(() => {
	cleanup()
	Reflect.deleteProperty(navigator, "clipboard")
	Reflect.deleteProperty(document, "execCommand")
})

it("shows one line and copies the whole report", async () => {
	stubClipboard(async () => undefined)
	render(<ErrorNotice error={error} context={context} onDismiss={() => undefined} />)
	expect(screen.getByRole("alert").textContent).toBe("Could not deploy the strategy")
	fireEvent.click(screen.getByRole("button", { name: "Copy error" }))
	await screen.findByText("Copied")
	const report = vi.mocked(navigator.clipboard.writeText).mock.calls[0][0]
	expect(report).toContain("Operation: trading.instance.prepare\nMessage: Could not deploy the strategy\nError code: configuration_invalid\nRequest ID: req_1")
	expect(report).toContain("Page: Strategies")
})

it("offers the report to copy by hand when the page may not write the clipboard", async () => {
	stubClipboard(async () => { throw new DOMException("blocked", "NotAllowedError") })
	Object.defineProperty(document, "execCommand", { value: vi.fn(() => false), configurable: true })
	render(<ErrorNotice error={error} context={context} onDismiss={() => undefined} />)
	fireEvent.click(screen.getByRole("button", { name: "Copy error" }))
	const dialog = await screen.findByRole("dialog")
	expect(dialog.textContent).toContain("press Ctrl+C")
	expect((dialog.querySelector("textarea") as HTMLTextAreaElement).value).toContain("Request ID: req_1")
	expect(screen.queryByText("Copied")).toBeNull()
})

it("dismisses", () => {
	const onDismiss = vi.fn()
	render(<ErrorNotice error={error} context={context} onDismiss={onDismiss} />)
	fireEvent.click(screen.getByRole("button", { name: "Dismiss" }))
	expect(onDismiss).toHaveBeenCalledOnce()
})

it("offers a redeem code only when the failure is missing or lapsed strategy access", () => {
	const onRedeem = vi.fn()
	render(<ErrorNotice error={error} context={context} onDismiss={() => undefined} onRedeem={onRedeem} />)
	expect(screen.queryByRole("button", { name: "Use redeem code" })).toBeNull()
	cleanup()
	render(<ErrorNotice error={{ ...error, code: "entitlement_expired" }} context={context} onDismiss={() => undefined} onRedeem={onRedeem} />)
	fireEvent.click(screen.getByRole("button", { name: "Use redeem code" }))
	expect(onRedeem).toHaveBeenCalledOnce()
})

it("links the credentials page, at the exchange and mode, when the saved key failed the deploy preflight", () => {
	const onDismiss = vi.fn()
	render(<ErrorNotice error={{ ...error, code: "credential_check_failed", parameters: { venue: "GATEIO", mode: "demo", result: "permission_missing" } }}
		context={context} onDismiss={onDismiss} />)
	const link = screen.getByRole("link", { name: "Open credentials" })
	expect(link.getAttribute("href")).toBe("#/credentials/GATEIO/demo")
	fireEvent.click(link)
	expect(onDismiss).toHaveBeenCalledOnce()
	cleanup()
	render(<ErrorNotice error={{ ...error, code: "credentials_missing", parameters: { venue: "OKX", mode: "live", missing: ["OKX_API_KEY"] } }} context={context} onDismiss={() => undefined} />)
	expect(screen.getByRole("link", { name: "Open credentials" }).getAttribute("href")).toBe("#/credentials/OKX/live")
	cleanup()
	render(<ErrorNotice error={{ ...error, code: "credential_check_failed" }} context={context} onDismiss={() => undefined} />)
	expect(screen.queryByRole("link", { name: "Open credentials" })).toBeNull()
	cleanup()
	render(<ErrorNotice error={error} context={context} onDismiss={() => undefined} />)
	expect(screen.queryByRole("link", { name: "Open credentials" })).toBeNull()
})
