import { useRef, useState, type ReactNode } from "react"
import { Mail } from "lucide-react"
import { tr } from "../../api/client"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { Field, FieldError, FieldLabel } from "../../components/ui/field"
import { Input } from "../../components/ui/input"
import type { AuthState } from "../../model/types"
import { GoogleSignInButton } from "./GoogleSignInButton"
import { ReferralField } from "./ReferralField"
import { loginStatusText, type GoogleSetup, type LoginStatus, type ReferralNotice } from "./useDashboardAuth"

type Props = {
	open: boolean
	title: string
	description: string
	authState: AuthState
	step: "email" | "code"
	busy: boolean
	status: LoginStatus
	emailCodeError: string
	resendSeconds: number
	googleSetup: GoogleSetup
	onOpenChange: (open: boolean) => void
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
}

export function LoginGateDialog({ open, title, description, onOpenChange, ...props }: Props) {
	return (
		<Dialog open={open} onOpenChange={onOpenChange}>
			<DialogContent className="max-w-[460px] gap-5 p-6">
				<DialogHeader>
					<DialogTitle>{title}</DialogTitle>
					<DialogDescription>{description}</DialogDescription>
				</DialogHeader>
				<LoginGateContent {...props} />
			</DialogContent>
		</Dialog>
	)
}

function LoginGateContent({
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
}: Omit<Props, "open" | "title" | "description" | "onOpenChange">) {
	const [referral, setReferral] = useState("")
	const statusText = loginStatusText(status)
	const formBusy = busy && googleSetup.state !== "opening"

	return (
		<>
			<div className="grid gap-2 rounded-lg border border-border bg-surface-input p-3 text-xs text-text-secondary">
				<span>{tr("auth.unlockInstall")}</span>
				<span>{tr("auth.unlockConfig")}</span>
				<span>{tr("auth.unlockDemo")}</span>
				<span>{tr("auth.unlockLive")}</span>
			</div>
			{/* Key the forms by step so a one-time code from an earlier attempt is never shown again. */}
			{step === "email" ? (
				<EmailForm key="email" busy={busy} formBusy={formBusy} onEmail={(email) => onEmail(email, referral)}>
					<ReferralField
						id="gate-login-referral"
						value={referral}
						notice={referralNotice}
						disabled={busy}
						onChange={(value) => {
							setReferral(value)
							onReferralEdit()
						}}
					/>
				</EmailForm>
			) : (
				<CodeForm
					key="code"
					busy={busy}
					formBusy={formBusy}
					emailCodeError={emailCodeError}
					resendSeconds={resendSeconds}
					onCode={onCode}
					onCodeEdit={onCodeEdit}
					onResend={onResend}
					onChangeEmail={onChangeEmail}
				/>
			)}
			<div className="flex items-center gap-3 text-xs text-muted-foreground">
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
			{authState === "checking" && (
				<p className="text-xs text-muted-foreground" role="status">
					{tr("auth.checking")}
				</p>
			)}
			{statusText && (
				<p className="text-sm text-muted-foreground" role="status">
					{statusText}
				</p>
			)}
		</>
	)
}

function EmailForm({ busy, formBusy, onEmail, children }: {
	busy: boolean
	formBusy: boolean
	onEmail: (email: string) => Promise<boolean>
	children: ReactNode
}) {
	const [email, setEmail] = useState("")
	const [emailError, setEmailError] = useState("")
	const emailInput = useRef<HTMLInputElement>(null)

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
		void onEmail(normalized)
	}

	return (
		<form
			noValidate
			onSubmit={(event) => {
				event.preventDefault()
				submitEmail()
			}}
			className="grid gap-4"
		>
			<Field>
				<FieldLabel htmlFor="gate-login-email">{tr("auth.email")}</FieldLabel>
				<Input
					ref={emailInput}
					id="gate-login-email"
					type="email"
					autoComplete="email"
					maxLength={320}
					value={email}
					aria-invalid={Boolean(emailError)}
					aria-describedby={emailError ? "gate-login-email-error" : undefined}
					onChange={(event) => {
						setEmail(event.target.value)
						setEmailError("")
					}}
					placeholder={tr("auth.emailPlaceholder")}
				/>
				{emailError && (
					<FieldError id="gate-login-email-error" role="alert">
						{emailError}
					</FieldError>
				)}
			</Field>
			{children}
			<Button type="submit" className="w-full" disabled={busy}>
				<Mail size={16} />
				{formBusy ? tr("auth.sending") : tr("auth.emailContinue")}
			</Button>
		</form>
	)
}

function CodeForm({
	busy,
	formBusy,
	emailCodeError,
	resendSeconds,
	onCode,
	onCodeEdit,
	onResend,
	onChangeEmail,
}: {
	busy: boolean
	formBusy: boolean
	emailCodeError: string
	resendSeconds: number
	onCode: (code: string) => Promise<boolean>
	onCodeEdit: () => void
	onResend: () => Promise<boolean>
	onChangeEmail: () => Promise<void>
}) {
	const [code, setCode] = useState("")
	const [codeError, setCodeError] = useState("")
	const codeInput = useRef<HTMLInputElement>(null)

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
		<form
			noValidate
			onSubmit={(event) => {
				event.preventDefault()
				submitCode()
			}}
			className="grid gap-4"
		>
			<Field>
				<FieldLabel htmlFor="gate-login-code">{tr("auth.code")}</FieldLabel>
				<Input
					ref={codeInput}
					id="gate-login-code"
					inputMode="numeric"
					autoComplete="one-time-code"
					maxLength={6}
					value={code}
					aria-invalid={Boolean(codeError || emailCodeError)}
					aria-describedby={codeError || emailCodeError ? "gate-login-code-error" : undefined}
					onChange={(event) => {
						setCode(event.target.value.replace(/\D/g, ""))
						setCodeError("")
						onCodeEdit()
					}}
					placeholder={tr("auth.codePlaceholder")}
				/>
				{(codeError || emailCodeError) && (
					<FieldError id="gate-login-code-error" role="alert">
						{codeError || emailCodeError}
					</FieldError>
				)}
			</Field>
			<Button type="submit" className="w-full" disabled={busy}>
				{formBusy ? tr("auth.verifying") : tr("auth.verify")}
			</Button>
			<div className="flex justify-between text-xs">
				<button
					type="button"
					className="text-brand-text disabled:cursor-not-allowed disabled:text-muted-foreground"
					disabled={busy || resendSeconds > 0}
					onClick={() => void onResend()}
				>
					{resendSeconds > 0 ? tr("auth.resendCountdown", { seconds: resendSeconds }) : tr("auth.resend")}
				</button>
				<button
					type="button"
					className="text-muted-foreground disabled:cursor-not-allowed disabled:opacity-50"
					disabled={busy}
					onClick={() => void onChangeEmail()}
				>
					{tr("auth.changeEmail")}
				</button>
			</div>
		</form>
	)
}
