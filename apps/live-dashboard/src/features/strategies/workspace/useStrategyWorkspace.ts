import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import i18n from "../../../i18n"
import type { WorkspaceProjection, WorkspaceSettings, WorkspaceTarget } from "../../../model/types"
import {
	createStrategyConfiguration,
	loadStrategyWorkspace,
	resetStrategyConfiguration,
	updateStrategyConfiguration,
} from "./api"

type WorkspaceDraft = Omit<WorkspaceSettings, "starting_balances"> & {
	starting_balances: Record<string, number | null>
}
export type LeverageNotice = { venue: string; previous: number; applied: number }
export type MaxLeverageError = "" | "required" | "range"

// Sizing fields come from the base preset and do not depend on the exchange; switching exchange keeps the draft's values.
const SIZING_FIELDS = ["order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage"] as const

// Balance and fees are per exchange: each exchange has its own defaults for them.
const VENUE_FIELDS = ["starting_balances", "maker_fee_bps", "taker_fee_bps"] as const

const cloneSettings = (settings: WorkspaceSettings): WorkspaceDraft => structuredClone(settings)
const stable = (value: unknown): unknown => Array.isArray(value)
	? value.map(stable)
	: value && typeof value === "object"
		? Object.fromEntries(Object.entries(value).sort(([left], [right]) => left.localeCompare(right)).map(([key, item]) => [key, stable(item)]))
		: value
const sameSettings = (left: WorkspaceDraft | null, right: WorkspaceSettings | null) =>
	JSON.stringify(stable(left)) === JSON.stringify(stable(right))

function defaultSettings(target: WorkspaceTarget): WorkspaceDraft {
	return {
		starting_balances: Object.fromEntries(target.legs.map((leg) => [leg.id, Number(leg.defaults.starting_balance ?? 0)])),
		leverages: Object.fromEntries(target.legs.map((leg) => [leg.id, Number(leg.defaults.leverage ?? 1)])),
		maker_fee_bps: Object.fromEntries(target.legs.map((leg) => [leg.id, leg.defaults.maker_fee_bps ?? null])),
		taker_fee_bps: Object.fromEntries(target.legs.map((leg) => [leg.id, leg.defaults.taker_fee_bps ?? null])),
	}
}

export type SettingError = "" | "required" | "range"

function settingError(value: unknown, limits: { minimum: number; maximum: number } | undefined, required: boolean): SettingError {
	if (value == null) return required ? "required" : ""
	if (typeof value !== "number" || !Number.isFinite(value)) return "required"
	return limits && (value < limits.minimum || value > limits.maximum) ? "range" : ""
}

export function useStrategyWorkspace(strategy: string, initialConfiguration = "default") {
	const [workspace, setWorkspace] = useState<WorkspaceProjection | null>(null)
	const [draft, setDraft] = useState<WorkspaceDraft | null>(null)
	const [targetId, setTargetIdState] = useState("")
	const [leverageNotice, setLeverageNotice] = useState<LeverageNotice | null>(null)
	const [loading, setLoading] = useState(true)
	const [saving, setSaving] = useState(false)
	const [error, setError] = useState("")
	const requestId = useRef(0)
	const invalidateRequest = useCallback(() => { requestId.current += 1 }, [])

	const applyWorkspace = useCallback((value: WorkspaceProjection) => {
		setWorkspace(value)
		setDraft(cloneSettings(value.active_configuration.settings))
		setTargetIdState(value.active_configuration.selected_target_id)
		setLeverageNotice(null)
		setError("")
	}, [])

	const load = useCallback(async (configuration: string) => {
		const current = ++requestId.current
		setLoading(true)
		setError("")
		try {
			const value = await loadStrategyWorkspace(strategy, configuration, i18n.language)
			if (current === requestId.current) applyWorkspace(value)
			return true
		} catch (reason) {
			if (current === requestId.current) {
				setWorkspace(null)
				setDraft(null)
				setTargetIdState("")
				setLeverageNotice(null)
				setError(reason instanceof Error ? reason.message : String(reason))
				return false
			}
			return true
		} finally {
			if (current === requestId.current) setLoading(false)
		}
	}, [applyWorkspace, strategy])

	useEffect(() => {
		setWorkspace(null)
		setDraft(null)
		setTargetIdState("")
		// A configuration the page remembered may be gone (a new strategy version): open the default one instead.
		void load(initialConfiguration).then((opened) => {
			if (!opened && initialConfiguration !== "default") void load("default")
		})
		return invalidateRequest
	}, [initialConfiguration, invalidateRequest, load, strategy])

	const baseline = workspace?.active_configuration.settings ?? null
	const dirty = Boolean(draft && baseline && (targetId !== workspace?.active_configuration.selected_target_id || !sameSettings(draft, baseline)))
	useEffect(() => {
		const beforeUnload = (event: BeforeUnloadEvent) => {
			if (!dirty) return
			event.preventDefault()
			event.returnValue = ""
		}
		window.addEventListener("beforeunload", beforeUnload)
		return () => window.removeEventListener("beforeunload", beforeUnload)
	}, [dirty])

	const selectedTarget = useMemo(
		() => workspace?.active_configuration.targets.find((target) => target.id === targetId) ?? null,
		[workspace, targetId],
	)
	const sizing = workspace?.active_configuration.sizing
	const maxLeverage = draft?.max_equivalent_leverage
	const maxLeverageLimits = sizing?.constraints.max_equivalent_leverage
	const maxLeverageError: MaxLeverageError = !draft || !maxLeverageLimits
		? ""
		: typeof maxLeverage !== "number" || !Number.isFinite(maxLeverage)
			? "required"
			: maxLeverage <= maxLeverageLimits.minimum_exclusive || maxLeverage > maxLeverageLimits.maximum
				? "range"
				: ""
	// Validation result of every editable numeric field, keyed by "field.leg". Ranges come from the constraints the
	// backend sends with the panel and match the backend's check on save, so an out-of-range value is stopped and
	// marked on the field before the save dialog opens.
	const settingErrors: Record<string, SettingError> = {}
	for (const leg of draft && selectedTarget ? selectedTarget.legs : []) {
		settingErrors[`starting_balances.${leg.id}`] = settingError(
			draft?.starting_balances[leg.id], leg.constraints.starting_balance, true)
		for (const field of ["maker_fee_bps", "taker_fee_bps"] as const) {
			settingErrors[`${field}.${leg.id}`] = settingError(draft?.[field][leg.id], leg.constraints.fee_bps, false)
		}
	}
	const valid = Boolean(draft && selectedTarget && !maxLeverageError && Object.values(settingErrors).every((item) => !item))

	const setTargetId = (value: string) => {
		const active = workspace?.active_configuration
		const target = active?.targets.find((item) => item.id === value)
		if (!active || !target) return
		const next = value === active.selected_target_id ? cloneSettings(active.settings) : defaultSettings(target)
		let notice: LeverageNotice | null = null
		const previousLeg = selectedTarget?.legs.length === 1 ? selectedTarget.legs[0] : null
		const nextLeg = target.legs.length === 1 ? target.legs[0] : null
		if (draft && selectedTarget && previousLeg && nextLeg) {
			const untouched = defaultSettings(selectedTarget)
			for (const field of VENUE_FIELDS) {
				const current = draft[field][previousLeg.id]
				if (typeof current === "number" && Number.isFinite(current) && current !== untouched[field][previousLeg.id]) {
					next[field][nextLeg.id] = current
				}
			}
		}
		if (draft && active.sizing) {
			for (const field of SIZING_FIELDS) next[field] = draft[field]
			const previous = previousLeg ? draft.leverages[previousLeg.id] : undefined
			if (nextLeg && typeof previous === "number") {
				if ((nextLeg.constraints.leverage_options ?? []).includes(previous)) {
					next.leverages[nextLeg.id] = previous
				} else if (previous !== next.leverages[nextLeg.id]) {
					notice = { venue: target.label, previous, applied: next.leverages[nextLeg.id] }
				}
			}
		}
		setTargetIdState(value)
		setDraft(next)
		setLeverageNotice(notice)
	}

	const setValue = (field: keyof WorkspaceSettings, legId: string, value: number | null) => {
		if (field === "leverages") setLeverageNotice(null)
		// The reason the last save was rejected no longer holds once the user changes a value.
		setError("")
		setDraft((current) => {
			if (!current) return current
			if (field === "order_fraction" || field === "max_total_exposure_fraction" || field === "max_equivalent_leverage") {
				return { ...current, [field]: value ?? undefined }
			}
			return { ...current, [field]: { ...current[field], [legId]: value } }
		})
	}

	const persist = async (name: string, create: boolean) => {
		if (!workspace || !draft || !targetId || saving || !valid) return false
		const settings: WorkspaceSettings = {
			...draft,
			starting_balances: Object.fromEntries(
				Object.entries(draft.starting_balances).map(([legId, value]) => [legId, value as number]),
			),
		}
		setSaving(true)
		setError("")
		try {
			const value = create
				? await createStrategyConfiguration(strategy, {
					name,
					base_configuration: workspace.active_configuration.name,
					target_id: targetId,
					settings,
				}, i18n.language)
				: await updateStrategyConfiguration(strategy, name, {
					expected_revision: workspace.active_configuration.revision,
					target_id: targetId,
					settings,
				}, i18n.language)
			applyWorkspace(value)
			return true
		} catch (reason) {
			setError(reason instanceof Error ? reason.message : String(reason))
			return false
		} finally {
			setSaving(false)
		}
	}

	const saveCurrent = () => workspace
		? persist(workspace.active_configuration.name, workspace.active_configuration.revision === 0)
		: Promise.resolve(false)
	const saveAs = (name: string) => persist(name, true)
	const reset = async () => {
		if (!workspace || workspace.active_configuration.revision < 1 || saving) return false
		setSaving(true)
		try {
			applyWorkspace(await resetStrategyConfiguration(
				strategy,
				workspace.active_configuration.name,
				workspace.active_configuration.revision,
				i18n.language,
			))
			return true
		} catch (reason) {
			setError(reason instanceof Error ? reason.message : String(reason))
			return false
		} finally {
			setSaving(false)
		}
	}

	return {
		workspace,
		draft,
		targetId,
		selectedTarget,
		loading,
		saving,
		error,
		dirty,
		valid,
		settingErrors,
		maxLeverageError,
		leverageNotice,
		load,
		setTargetId,
		setValue,
		saveCurrent,
		saveAs,
		reset,
	}
}
