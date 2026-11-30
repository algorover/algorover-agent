import { type FormEvent, useState } from "react"
import { errorMessage, tr } from "../api/client"
import { LABEL_MAX_WIDTH, labelWidth } from "../api/customStrategies"
import { OperationError } from "../api/operations"
import { Button } from "./ui/button"
import {
	Dialog,
	DialogContent,
	DialogDescription,
	DialogFooter,
	DialogHeader,
	DialogTitle,
} from "./ui/dialog"
import { Input } from "./ui/input"

export function LabelDialog({
	open,
	title,
	description,
	initial = "",
	submitLabel,
	onOpenChange,
	onSubmit,
}: {
	open: boolean
	title: string
	description: string
	initial?: string
	submitLabel: string
	onOpenChange: (open: boolean) => void
	/** Resolves when done; a rejected label throws ``custom_label_invalid``. */
	onSubmit: (label: string | null) => Promise<void>
}) {
	const [label, setLabel] = useState(initial)
	const [error, setError] = useState("")
	const [busy, setBusy] = useState(false)
	const width = labelWidth(label)
	const submit = async (event: FormEvent) => {
		event.preventDefault()
		if (width > LABEL_MAX_WIDTH) {
			setError(tr("custom.labelInvalid"))
			return
		}
		setBusy(true)
		setError("")
		try {
			await onSubmit(label.trim() ? label.trim() : null)
		} catch (failure) {
			setError(failure instanceof OperationError && failure.code === "custom_label_invalid"
				? tr("custom.labelInvalid") : errorMessage(failure, tr("custom.actionError", { code: "" })))
		} finally {
			setBusy(false)
		}
	}
	return (
		<Dialog open={open} onOpenChange={onOpenChange}>
			<DialogContent className="custom-label-dialog">
				<form onSubmit={(event) => void submit(event)}>
					<DialogHeader>
						<DialogTitle>{title}</DialogTitle>
						<DialogDescription>{description}</DialogDescription>
					</DialogHeader>
					<label className="custom-label-field">
						{tr("custom.label")}
						<Input
							autoFocus
							aria-label={tr("custom.label")}
							value={label}
							maxLength={64}
							placeholder={tr("custom.labelPlaceholder")}
							aria-invalid={width > LABEL_MAX_WIDTH}
							onChange={(event) => {
								setLabel(event.target.value)
								setError("")
							}}
						/>
						<small className={width > LABEL_MAX_WIDTH ? "custom-label-over" : ""}>
							{tr("custom.labelWidth", { width })}
						</small>
					</label>
					{error && <p className="dialog-error">{error}</p>}
					<DialogFooter>
						<Button variant="outline" type="button" onClick={() => onOpenChange(false)}>
							{tr("common.cancel")}
						</Button>
						<Button type="submit" disabled={busy}>
							{submitLabel}
						</Button>
					</DialogFooter>
				</form>
			</DialogContent>
		</Dialog>
	)
}
