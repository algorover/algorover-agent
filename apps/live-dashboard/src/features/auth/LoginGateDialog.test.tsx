// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import { initializeI18n } from "../../i18n"
import { AuthScreen } from "./AuthScreen"
import { LoginGateDialog } from "./LoginGateDialog"
import type { ReferralNotice } from "./useDashboardAuth"

function dialog(props: { open?: boolean; step?: "email" | "code" } = {}) {
	return (
		<LoginGateDialog open={props.open ?? true} title="t" description="d" authState="unauthenticated" step={props.step ?? "code"}
			busy={false} status={null} emailCodeError="" resendSeconds={0} googleSetup={{ state: "idle" }} onOpenChange={() => undefined}
			referralNotice={null} onReferralEdit={() => undefined}
			onEmail={async () => true} onCode={async () => true} onCodeEdit={() => undefined} onResend={async () => true}
			onGoogleOpen={async () => true} onChangeEmail={async () => undefined} />
	)
}

const codeInput = () => screen.getByLabelText("Six-digit code") as HTMLInputElement
const emailInput = () => screen.getByLabelText("Email") as HTMLInputElement

describe("the sign-in dialog never shows a code or an e-mail typed in an earlier attempt", () => {
	beforeAll(async () => { await initializeI18n("en") })
	afterEach(() => cleanup())

	it("forgets the typed code when the dialog is closed and opened again", () => {
		const view = render(dialog({ step: "code" }))
		fireEvent.change(codeInput(), { target: { value: "123456" } })
		expect(codeInput().value).toBe("123456")
		view.rerender(dialog({ open: false, step: "code" }))
		view.rerender(dialog({ open: true, step: "code" }))
		expect(codeInput().value).toBe("")
	})

	it("forgets the typed code when the e-mail is changed and a new code step begins", () => {
		const view = render(dialog({ step: "code" }))
		fireEvent.change(codeInput(), { target: { value: "123456" } })
		view.rerender(dialog({ step: "email" }))
		view.rerender(dialog({ step: "code" }))
		expect(codeInput().value).toBe("")
	})

	it("forgets a local validation error the same way", () => {
		const view = render(dialog({ step: "code" }))
		fireEvent.change(codeInput(), { target: { value: "12" } })
		fireEvent.submit(codeInput().closest("form") as HTMLFormElement)
		expect(screen.getByRole("alert")).toBeTruthy()
		view.rerender(dialog({ open: false, step: "code" }))
		view.rerender(dialog({ open: true, step: "code" }))
		expect(screen.queryByRole("alert")).toBeNull()
		expect(codeInput().value).toBe("")
	})

	it("forgets the typed e-mail when the dialog is closed and opened again", () => {
		const view = render(dialog({ step: "email" }))
		fireEvent.change(emailInput(), { target: { value: "emma@example.test" } })
		view.rerender(dialog({ open: false, step: "email" }))
		view.rerender(dialog({ open: true, step: "email" }))
		expect(emailInput().value).toBe("")
	})
})

function handlers() {
	return {
		onEmail: vi.fn(async () => true),
		onCode: vi.fn(async () => true),
		onCodeEdit: vi.fn(),
		onResend: vi.fn(async () => true),
		onGoogleOpen: vi.fn(async () => true),
		onChangeEmail: vi.fn(async () => undefined),
		onReferralEdit: vi.fn(),
	}
}

function gate(props: { step?: "email" | "code"; referralNotice?: ReferralNotice | null } = {}) {
	const calls = handlers()
	const view = render(
		<LoginGateDialog open title="Sign in" description="Sign in to continue" authState="unauthenticated"
			step={props.step ?? "email"} busy={false} status={null} emailCodeError="" resendSeconds={0}
			googleSetup={{ state: "idle" }} referralNotice={props.referralNotice ?? null} onOpenChange={() => undefined} {...calls} />,
	)
	return { ...calls, view }
}

describe("the invite code field of the sign-in forms", () => {
	beforeAll(async () => { await initializeI18n("zh-CN") })
	afterEach(() => cleanup())

	it("is optional on the email step and travels with the email", () => {
		const { onEmail, onReferralEdit } = gate()
		const field = screen.getByLabelText("邀请码（选填）")
		expect(screen.getByText("仅新用户首次注册时生效")).toBeTruthy()
		fireEvent.change(screen.getByLabelText("邮箱"), { target: { value: "new@example.test" } })
		fireEvent.click(screen.getByRole("button", { name: "使用邮箱继续" }))
		expect(onEmail).toHaveBeenLastCalledWith("new@example.test", "")
		fireEvent.change(field, { target: { value: "AR-7K3M-9QX2" } })
		expect(onReferralEdit).toHaveBeenCalled()
		fireEvent.click(screen.getByRole("button", { name: "使用邮箱继续" }))
		expect(onEmail).toHaveBeenLastCalledWith("new@example.test", "AR-7K3M-9QX2")
	})

	it("gives Google sign-in the typed code, and none from the step without the field", () => {
		const first = gate()
		fireEvent.change(screen.getByLabelText("邀请码（选填）"), { target: { value: "AR-7K3M-9QX2" } })
		fireEvent.click(screen.getByRole("button", { name: "使用 Google 继续" }))
		expect(first.onGoogleOpen).toHaveBeenLastCalledWith("AR-7K3M-9QX2")
		cleanup()
		const second = gate({ step: "code" })
		expect(screen.queryByLabelText("邀请码（选填）")).toBeNull()
		fireEvent.click(screen.getByRole("button", { name: "使用 Google 继续" }))
		expect(second.onGoogleOpen).toHaveBeenLastCalledWith(undefined)
	})

	it("says under the field why a code was not taken", () => {
		gate({ referralNotice: "invalid" })
		expect(screen.getByRole("alert").textContent).toBe("邀请码不存在，请检查后重试，或清空后继续登录。")
		expect(screen.getByLabelText("邀请码（选填）").getAttribute("aria-invalid")).toBe("true")
		cleanup()
		gate({ referralNotice: "unavailable" })
		expect(screen.getByText("邀请活动暂未开启，可直接登录").className).toContain("text-warning")
		expect(screen.queryByRole("alert")).toBeNull()
		cleanup()
		gate({ referralNotice: "skipped" })
		expect(screen.getByText("暂时无法确认邀请码，本次登录不使用邀请码。")).toBeTruthy()
	})

	it("is the same field on the full sign-in screen", () => {
		const calls = handlers()
		render(<AuthScreen authState="unauthenticated" step="email" busy={false} status={null} emailCodeError="" resendSeconds={0}
			googleSetup={{ state: "idle" }} referralNotice="invalid" unavailableKind="api" onRetry={() => undefined} {...calls} />)
		fireEvent.change(screen.getByLabelText("邮箱"), { target: { value: "new@example.test" } })
		fireEvent.change(screen.getByLabelText("邀请码（选填）"), { target: { value: "AR-7K3M-9QX2" } })
		fireEvent.click(screen.getByRole("button", { name: "使用邮箱继续" }))
		expect(calls.onEmail).toHaveBeenLastCalledWith("new@example.test", "AR-7K3M-9QX2")
		expect(screen.getByRole("alert").textContent).toBe("邀请码不存在，请检查后重试，或清空后继续登录。")
	})
})
