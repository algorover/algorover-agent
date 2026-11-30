import { useEffect, useState } from "react"
import { tr } from "../../api/client"
import { callOperation } from "../../api/operations"
import { Button } from "../../components/ui/button"
import { Field, FieldDescription, FieldError, FieldLabel } from "../../components/ui/field"
import { Input } from "../../components/ui/input"

/** ``backtest.retention.get`` / ``.set``: how many saved backtest runs the account keeps; 0 means no limit. */
export type BacktestRetention = { max_age_days: number; max_runs_per_strategy: number }

const LIMITS: Record<keyof BacktestRetention, number> = { max_age_days: 3650, max_runs_per_strategy: 10000 }

function retentionValue(text: string, maximum: number): number | null {
	if (!/^\d{1,5}$/.test(text.trim())) return null
	const value = Number(text.trim())
	return value <= maximum ? value : null
}

export function BacktestRetentionSetting() {
	const [saved, setSaved] = useState<BacktestRetention | null>(null)
	const [draft, setDraft] = useState({ max_age_days: "", max_runs_per_strategy: "" })
	const [busy, setBusy] = useState(false)
	const [status, setStatus] = useState("")
	const [error, setError] = useState("")
	useEffect(() => {
		let current = true
		callOperation<BacktestRetention>("backtest.retention.get")
			.then((value) => {
				if (!current) return
				setSaved(value)
				setDraft({ max_age_days: String(value.max_age_days), max_runs_per_strategy: String(value.max_runs_per_strategy) })
			})
			.catch(() => { if (current) setError(tr("backtestRetention.loadFailed")) })
		return () => { current = false }
	}, [])
	if (!saved) return error ? <p className="m-0 text-xs text-muted-foreground">{error}</p> : null
	const values = {
		max_age_days: retentionValue(draft.max_age_days, LIMITS.max_age_days),
		max_runs_per_strategy: retentionValue(draft.max_runs_per_strategy, LIMITS.max_runs_per_strategy),
	}
	const valid = values.max_age_days !== null && values.max_runs_per_strategy !== null
	const changed = valid && (values.max_age_days !== saved.max_age_days || values.max_runs_per_strategy !== saved.max_runs_per_strategy)
	const edit = (key: keyof BacktestRetention, text: string) => {
		setDraft((previous) => ({ ...previous, [key]: text }))
		setStatus("")
		setError("")
	}
	const save = async () => {
		if (!valid) return
		setBusy(true)
		setError("")
		try {
			const value = await callOperation<BacktestRetention>("backtest.retention.set", values)
			setSaved(value)
			setDraft({ max_age_days: String(value.max_age_days), max_runs_per_strategy: String(value.max_runs_per_strategy) })
			setStatus(tr("backtestRetention.saved"))
		} catch {
			setError(tr("backtestRetention.saveFailed"))
		} finally {
			setBusy(false)
		}
	}
	const field = (key: keyof BacktestRetention, label: string) => {
		const id = `backtest-retention-${key}`
		const invalid = values[key] === null
		return (
			<Field className="w-48 gap-1">
				<FieldLabel htmlFor={id}>{label}</FieldLabel>
				<Input id={id} type="number" inputMode="numeric" min={0} max={LIMITS[key]} step={1} value={draft[key]}
					aria-invalid={invalid} disabled={busy} onChange={(event) => edit(key, event.target.value)} />
				{invalid && <FieldError>{tr("backtestRetention.invalid", { maximum: LIMITS[key] })}</FieldError>}
			</Field>
		)
	}
	return (
		<div className="grid max-w-[560px] gap-3 rounded-lg border border-border bg-surface-input p-4">
			<div className="grid gap-1">
				<span className="text-sm leading-5 font-medium text-foreground">{tr("backtestRetention.label")}</span>
				<FieldDescription>{tr("backtestRetention.hint")}</FieldDescription>
				<FieldDescription>{tr("backtestRetention.kept")}</FieldDescription>
			</div>
			<div className="flex flex-wrap items-start gap-4">
				{field("max_age_days", tr("backtestRetention.maxAgeDays"))}
				{field("max_runs_per_strategy", tr("backtestRetention.maxRuns"))}
			</div>
			<div className="flex items-center gap-3">
				<Button size="sm" disabled={!changed || busy} onClick={() => void save()}>{busy ? tr("common.saving") : tr("common.save")}</Button>
				{status && <span className="text-xs leading-[18px] text-text-secondary" role="status">{status}</span>}
				{error && <span className="text-xs leading-[18px] text-destructive" role="alert">{error}</span>}
			</div>
		</div>
	)
}
