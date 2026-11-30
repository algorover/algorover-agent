import { tr } from "../../api/client"
import { Field, FieldDescription, FieldError, FieldLabel } from "../../components/ui/field"
import { Input } from "../../components/ui/input"
import type { ReferralNotice } from "./useDashboardAuth"

/** The Server bounds an invite code at 32 characters and is its only normalizer. */
const REFERRAL_CODE_MAX = 32

export function ReferralField({
	id,
	value,
	notice,
	disabled,
	onChange,
}: {
	id: string
	value: string
	notice: ReferralNotice | null
	disabled?: boolean
	onChange: (value: string) => void
}) {
	const invalid = notice === "invalid"
	return (
		<Field>
			<FieldLabel htmlFor={id}>{tr("auth.referralCode")}</FieldLabel>
			<Input
				id={id}
				autoComplete="off"
				autoCapitalize="characters"
				spellCheck={false}
				maxLength={REFERRAL_CODE_MAX}
				value={value}
				disabled={disabled}
				aria-invalid={invalid}
				aria-describedby={`${id}-hint${notice ? ` ${id}-notice` : ""}`}
				onChange={(event) => onChange(event.target.value)}
				placeholder="AR-XXXX-XXXX"
			/>
			<FieldDescription id={`${id}-hint`}>{tr("auth.referralHint")}</FieldDescription>
			{invalid ? (
				<FieldError id={`${id}-notice`} role="alert">
					{tr("auth.referralInvalid")}
				</FieldError>
			) : notice ? (
				<p id={`${id}-notice`} role="status" className={`text-xs leading-5 ${notice === "unavailable" ? "text-warning" : "text-muted-foreground"}`}>
					{tr(notice === "unavailable" ? "auth.referralUnavailable" : "auth.referralSkipped")}
				</p>
			) : null}
		</Field>
	)
}
