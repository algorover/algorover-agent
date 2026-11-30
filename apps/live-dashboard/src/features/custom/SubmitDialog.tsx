import { type FormEvent, type ReactNode, useState } from "react"
import { errorMessage, tr } from "../../api/client"
import { type CustomStrategySummary, type SubmissionForm, type SubmissionLanguage, type SubmissionRejection, submitCustomStrategy } from "../../api/customStrategies"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { Input } from "../../components/ui/input"
import { Select } from "../../components/ui/select"

// The Host's limits for ``custom_strategy.submit``; an all-CJK form at these sizes stays far below
// the 16 KiB request header of the submissions service.
const TITLE_MAX = 64
const SUMMARY_MAX = 120
const INTRODUCTION_MAX = 1000
const CONTACT_MAX = 100
const NOTE_MAX = 500
/** Refusals the page explains in words; any other reason shows the service's own message. */
const EXPLAINED = new Set(["required_file_missing", "file_too_large", "package_too_large", "too_many_files", "python_syntax_error",
	"meta_invalid"])

function rejectionText(rejection: SubmissionRejection): string {
	const reason = rejection.code === "meta_invalid" ? "meta_invalid" : rejection.reason
	if (EXPLAINED.has(reason)) return tr(`custom.submit.rejected.${reason}`, { path: rejection.path })
	return tr("custom.submit.rejected.other", { reason: [reason, rejection.path].filter(Boolean).join(" · "), message: rejection.message })
}

export function SubmittedTag({ item, className }: { item: Pick<CustomStrategySummary, "submitted" | "current_revision">; className?: string }) {
	if (!item.submitted) return null
	const { revision } = item.submitted
	return (
		<span className={className}>
			{revision === item.current_revision ? tr("custom.submit.submitted") : tr("custom.submit.submittedRevision", { revision })}
		</span>
	)
}

/** Each language under its own name, whatever the page language is. */
const LANGUAGES: { value: SubmissionLanguage; label: string }[] = [
	{ value: "en", label: "English" }, { value: "zh-CN", label: "简体中文" }, { value: "zh-TW", label: "繁體中文" }, { value: "ko", label: "한국어" },
]

/**
 * What the user typed for a strategy and did not submit yet, so that closing the dialog (to fix
 * the strategy, or by accident) does not lose it. In memory only: it holds contact details, and a
 * reload starts with an empty form.
 */
const drafts = new Map<string, SubmissionForm>()

function Field({ label, optional, count, max, hint, children }: {
	label: string; optional?: boolean; count: number; max: number; hint?: string; children: ReactNode
}) {
	return (
		<div className="custom-label-field">
			<span className="custom-submit-label">
				<span>{label}{!optional && <em>{tr("custom.submit.required")}</em>}</span>
				<small className={count > max ? "custom-label-over" : undefined}>{count}/{max}</small>
			</span>
			{children}
			{hint && <small>{hint}</small>}
		</div>
	)
}

export function SubmitDialog({ customId, revision, initialName, locale, draftPending, onOpenChange, onSubmitted, onFailed }: {
	customId: string
	revision: number
	initialName: string
	/** The page language: the language the form is assumed to be written in until the user says otherwise. */
	locale: SubmissionLanguage
	/** The draft differs from the saved revision: say that those changes are not uploaded. */
	draftPending: boolean
	onOpenChange: (open: boolean) => void
	/** ``duplicate``: the service already had this exact package from this user. */
	onSubmitted: (duplicate: boolean) => void
	onFailed: (message: string, failure: unknown) => void
}) {
	const [kept] = useState(() => drafts.get(customId))
	const [form, setForm] = useState<SubmissionForm>(() => kept ?? {
		title: initialName.slice(0, TITLE_MAX), summary: "", introduction: "", contact: "", note: "", language: locale,
	})
	const [rejection, setRejection] = useState<SubmissionRejection | null>(null)
	const [busy, setBusy] = useState(false)
	const change = (values: Partial<SubmissionForm>) => {
		const next = { ...form, ...values }
		setForm(next)
		drafts.set(customId, next)
	}
	const complete = Boolean(form.title.trim() && form.summary.trim() && form.introduction.trim() && form.contact.trim())
	const submit = async (event: FormEvent) => {
		event.preventDefault()
		if (!complete || busy) return
		setBusy(true)
		setRejection(null)
		try {
			const result = await submitCustomStrategy(customId, form)
			if (result.submitted) {
				drafts.delete(customId)
				onSubmitted(result.duplicate)
			} else setRejection(result.rejection)
		} catch (failure) {
			onFailed(errorMessage(failure, tr("custom.submit.failed")), failure)
		} finally {
			setBusy(false)
		}
	}
	return (
		<Dialog open onOpenChange={(open) => { if (!busy) onOpenChange(open) }}>
			<DialogContent className="custom-label-dialog">
				<form onSubmit={(event) => void submit(event)}>
					<DialogHeader>
						<DialogTitle>{tr("custom.submit.title")}</DialogTitle>
						<DialogDescription>{tr("custom.submit.help", { revision })}</DialogDescription>
					</DialogHeader>
					<div className="custom-submit-form">
						{draftPending && <p className="custom-muted custom-submit-note">{tr("custom.submit.draftNotIncluded")}</p>}
						{kept && <p className="custom-muted custom-submit-note">{tr("custom.submit.kept")}</p>}
						<div className="custom-submit-language">
							<span>{tr("custom.submit.language")}</span>
							<Select ariaLabel={tr("custom.submit.language")} value={form.language} options={LANGUAGES} disabled={busy}
								onValueChange={(language) => change({ language })} />
						</div>
						<Field label={tr("custom.submit.name")} count={form.title.length} max={TITLE_MAX}>
							<Input autoFocus aria-label={tr("custom.submit.name")} value={form.title} maxLength={TITLE_MAX} disabled={busy}
								onChange={(event) => change({ title: event.target.value })} />
						</Field>
						<Field label={tr("custom.submit.summary")} count={form.summary.length} max={SUMMARY_MAX}>
							<Input aria-label={tr("custom.submit.summary")} value={form.summary} maxLength={SUMMARY_MAX} disabled={busy}
								placeholder={tr("custom.submit.summaryPlaceholder")} onChange={(event) => change({ summary: event.target.value })} />
						</Field>
						<Field label={tr("custom.submit.introduction")} count={form.introduction.length} max={INTRODUCTION_MAX}
							hint={tr("custom.submit.introductionHint")}>
							<textarea className="custom-submit-description" aria-label={tr("custom.submit.introduction")} value={form.introduction}
								maxLength={INTRODUCTION_MAX} rows={5} disabled={busy} placeholder={tr("custom.submit.introductionPlaceholder")}
								onChange={(event) => change({ introduction: event.target.value })} />
						</Field>
						<Field label={tr("custom.submit.contact")} count={form.contact.length} max={CONTACT_MAX} hint={tr("custom.submit.contactHint")}>
							<Input aria-label={tr("custom.submit.contact")} value={form.contact} maxLength={CONTACT_MAX} disabled={busy}
								placeholder={tr("custom.submit.contactPlaceholder")} onChange={(event) => change({ contact: event.target.value })} />
						</Field>
						<Field label={tr("custom.submit.description")} optional count={form.note.length} max={NOTE_MAX}>
							<textarea className="custom-submit-description custom-submit-short" aria-label={tr("custom.submit.description")} value={form.note}
								maxLength={NOTE_MAX} rows={3} disabled={busy} placeholder={tr("custom.submit.descriptionPlaceholder")}
								onChange={(event) => change({ note: event.target.value })} />
						</Field>
					</div>
					{rejection && <p className="custom-submit-error" role="alert">{rejectionText(rejection)}</p>}
					<DialogFooter>
						<Button variant="outline" type="button" disabled={busy} onClick={() => onOpenChange(false)}>
							{tr("common.cancel")}
						</Button>
						<Button type="submit" disabled={busy || !complete}>
							{busy ? tr("custom.submit.uploading") : tr("custom.submit.upload")}
						</Button>
					</DialogFooter>
				</form>
			</DialogContent>
		</Dialog>
	)
}
