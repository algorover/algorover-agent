import { useRef, useState } from "react"
import { Mail } from "lucide-react"
import { tr } from "../../api/client"
import { Button } from "../../components/ui/button"
import { Card } from "../../components/ui/card"
import { Field, FieldError, FieldLabel } from "../../components/ui/field"
import { Input } from "../../components/ui/input"
import type { AuthState } from "../../model/types"
import { GoogleSignInButton } from "./GoogleSignInButton"
import { ReferralField } from "./ReferralField"
import { loginStatusText, type GoogleSetup, type LoginStatus, type ReferralNotice, type UnavailableKind } from "./useDashboardAuth"

type Props = {
	authState: AuthState
	step: "email" | "code"
	busy: boolean
	status: LoginStatus
	emailCodeError: string
	resendSeconds: number
	googleSetup: GoogleSetup
	/** What the last attempt to bind the invite code said, shown under its field. */
	referralNotice: ReferralNotice | null
	onReferralEdit: () => void
	/** ``referral``: the invite code field as typed; empty means none. */
	onEmail: (email: string, referral?: string) => Promise<boolean>
	onCode: (code: string) => Promise<boolean>
	onCodeEdit: () => void
	onResend: () => Promise<boolean>
	onGoogleOpen: (referral?: string) => Promise<boolean>
	onGoogleLinkOpened?: () => void
	onGoogleRenew?: () => Promise<boolean>
	onChangeEmail: () => Promise<void>
	onRetry: () => void
	unavailableKind: UnavailableKind
}

export function AuthScreen({
	authState,
	step,
	busy,
	status,
	emailCodeError,
	resendSeconds,
	googleSetup,
	referralNotice,
	onReferralEdit,
	onEmail,
	onCode,
	onCodeEdit,
	onResend,
	onGoogleOpen,
	onGoogleLinkOpened,
	onGoogleRenew,
	onChangeEmail,
	onRetry,
	unavailableKind,
}: Props) {
	const [email, setEmail] = useState("")
	const [code, setCode] = useState("")
	const [referral, setReferral] = useState("")
	const [emailError, setEmailError] = useState("")
	const [codeError, setCodeError] = useState("")
	const emailInput = useRef<HTMLInputElement>(null)
	const codeInput = useRef<HTMLInputElement>(null)
	const unavailable = authState === "unavailable"
	const googleBusy = googleSetup.state === "opening"
	const formBusy = busy && !googleBusy
	const statusText = loginStatusText(status)
	const submitEmail = () => {
		const normalized = email.trim()
		const error = !normalized
			? tr("auth.emailRequired")
			: !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(normalized)
				? tr("auth.emailInvalid")
				: ""
		setEmailError(error)
		if (error) {
			emailInput.current?.focus()
			return
		}
		void onEmail(normalized, referral)
	}
	const submitCode = () => {
		const error = /^[0-9]{6}$/.test(code) ? "" : tr("auth.codeInvalid")
		if (!error) onCodeEdit()
		setCodeError(error)
		if (error) {
			codeInput.current?.focus()
			return
		}
		void onCode(code)
	}
	return (
		<main className="auth-shell grid min-h-screen place-items-center bg-[var(--canvas)] p-4">
			<Card className="auth-card w-full max-w-[440px] rounded-[14px] bg-surface p-8">
				<div className="auth-brand flex items-center gap-2.5 font-bold">
					<img
						className="size-7 rounded-lg object-contain"
						src={`${import.meta.env.BASE_URL}brand/icon.png`}
						width="28"
						height="28"
						alt=""
					/>
					<span>AlgoRover</span>
				</div>
				<h1 className="mt-6 mb-2 text-[30px] leading-9 font-bold tracking-[-0.8px]">{tr("auth.title")}</h1>
				<p className="mb-6 text-sm leading-relaxed text-muted-foreground">{tr("auth.simpleIntro")}</p>
				{unavailable ? (
					<>
						<p className="rounded-lg border border-[var(--negative-border)] bg-[var(--negative-soft)] px-3 py-2.5 text-xs leading-5 text-negative" role="alert">
							{tr(unavailableKind === "service" ? "auth.serviceDisconnected" : unavailableKind === "auth" ? "auth.renewalUnavailable" : "auth.unavailable")}
						</p>
						<Button className="mt-4 w-full" onClick={onRetry}>
							{tr(unavailableKind === "service" ? "auth.checkAfterReopen" : "auth.retry")}
						</Button>
					</>
				) : (
					<>
						{step === "email" ? (
							<form
								noValidate
								onSubmit={(event) => {
									event.preventDefault()
									submitEmail()
								}}
								className="grid gap-4"
							>
								<Field>
									<FieldLabel htmlFor="login-email">{tr("auth.email")}</FieldLabel>
									<Input
										ref={emailInput}
										id="login-email"
										type="email"
										autoComplete="email"
										maxLength={320}
										value={email}
										aria-invalid={Boolean(emailError)}
										aria-describedby={emailError ? "login-email-error" : undefined}
										onChange={(event) => {
											setEmail(event.target.value)
											setEmailError("")
										}}
										placeholder={tr("auth.emailPlaceholder")}
									/>
									{emailError && (
										<FieldError id="login-email-error" role="alert">
											{emailError}
										</FieldError>
									)}
								</Field>
								<ReferralField
									id="login-referral"
									value={referral}
									notice={referralNotice}
									disabled={busy}
									onChange={(value) => {
										setReferral(value)
										onReferralEdit()
									}}
								/>
								<Button type="submit" className="w-full" disabled={busy || googleBusy}>
									<Mail size={16} />
									{formBusy ? tr("auth.sending") : tr("auth.emailContinue")}
								</Button>
							</form>
						) : (
							<form
								noValidate
								onSubmit={(event) => {
									event.preventDefault()
									submitCode()
								}}
								className="grid gap-4"
							>
								<Field>
									<FieldLabel htmlFor="login-code">{tr("auth.code")}</FieldLabel>
									<Input
										ref={codeInput}
										id="login-code"
										inputMode="numeric"
										autoComplete="one-time-code"
										maxLength={6}
										value={code}
										aria-invalid={Boolean(codeError || emailCodeError)}
										aria-describedby={codeError || emailCodeError ? "login-code-error" : undefined}
										onChange={(event) => {
											setCode(event.target.value.replace(/\D/g, ""))
											setCodeError("")
											onCodeEdit()
										}}
										placeholder={tr("auth.codePlaceholder")}
									/>
									{(codeError || emailCodeError) && (
										<FieldError id="login-code-error" role="alert">
											{codeError || emailCodeError}
										</FieldError>
									)}
								</Field>
								<Button type="submit" className="w-full" disabled={busy || googleBusy}>
									{formBusy ? tr("auth.verifying") : tr("auth.verify")}
								</Button>
								<div className="flex justify-between text-xs">
									<button
										type="button"
										className="text-brand-text disabled:cursor-not-allowed disabled:text-muted-foreground"
										disabled={busy || googleBusy || resendSeconds > 0}
										onClick={() => void onResend()}
									>
										{resendSeconds > 0 ? tr("auth.resendCountdown", { seconds: resendSeconds }) : tr("auth.resend")}
									</button>
									<button
										type="button"
										className="text-muted-foreground disabled:cursor-not-allowed disabled:opacity-50"
										disabled={busy || googleBusy}
										onClick={() => void onChangeEmail()}
									>
										{tr("auth.changeEmail")}
									</button>
								</div>
							</form>
						)}
						<div className="my-5 flex items-center gap-3 text-xs text-muted-foreground">
							<span className="h-px flex-1 bg-border" />
							<span>{tr("auth.or")}</span>
							<span className="h-px flex-1 bg-border" />
						</div>
						<GoogleSignInButton
							busy={busy}
							setup={googleSetup}
							onOpen={() => onGoogleOpen(step === "email" ? referral : undefined)}
							onLinkOpened={onGoogleLinkOpened}
							onRenew={onGoogleRenew}
						/>
						<p className="mt-4 text-center text-xs text-muted-foreground">{tr("auth.autoAccount")}</p>
					</>
				)}
				{statusText && (
					<p className="mt-4 text-sm text-muted-foreground" role="status">
						{statusText}
					</p>
				)}
			</Card>
		</main>
	)
}
