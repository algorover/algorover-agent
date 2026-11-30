import { errorMessage, tr } from "../../../api/client"
import i18n from "../../../i18n"
import { callOperation, OperationError } from "../../../api/operations"
import type { CredentialVenue, DeploymentReadiness, WorkspaceProjection, WorkspaceSettings } from "../../../model/types"

type Projection = { workspace: WorkspaceProjection }

async function workspaceOperation(operation: string, args: Record<string, unknown>, fallback: string): Promise<WorkspaceProjection> {
	try {
		return (await callOperation<Projection>(operation, args)).workspace
	} catch (error) {
		throw error instanceof OperationError ? new Error(rejectedSetting(error) ?? errorMessage(error, fallback)) : error
	}
}

export const formatLimit = (value: unknown) =>
	typeof value === "number" ? new Intl.NumberFormat(i18n.language, { maximumFractionDigits: 8 }).format(value) : String(value ?? "")

// The setting's name in a save request, and the label the panel shows for it.
const SETTING_LABELS: Record<string, string> = {
	starting_balances: "starting_balance",
	leverages: "default_leverage",
	maker_fee_bps: "maker_fee_bps",
	taker_fee_bps: "taker_fee_bps",
	max_equivalent_leverage: "max_equivalent_leverage",
	order_fraction: "order_fraction",
}

function rejectedSetting(error: OperationError): string | null {
	const parameters = error.failure?.parameters
	if (!parameters || typeof parameters !== "object" || Array.isArray(parameters)) return null
	const { field, reason, minimum, maximum, minimum_exclusive } = parameters as Record<string, unknown>
	const label = typeof field === "string" ? SETTING_LABELS[field] : undefined
	if (!label) return null
	const kind = reason === "required" ? "required" : reason === "range" ? (minimum_exclusive ? "rangeExclusive" : "range") : null
	if (!kind) return null
	return tr(`strategies.settingRejected.${kind}`, {
		field: tr(`strategies.venueFields.${label}`), min: formatLimit(minimum), max: formatLimit(maximum),
	})
}

export function loadStrategyWorkspace(strategy: string, configuration: string, locale: string) {
	return workspaceOperation("workspace.configuration.open", { strategy, configuration, locale, period_days: null },
		tr("strategies.loadConfigError"))
}

export function createStrategyConfiguration(
	strategy: string,
	payload: { name: string; base_configuration: string; target_id: string; settings: WorkspaceSettings },
	locale: string,
) {
	return workspaceOperation("workspace.configuration.save", {
		strategy, configuration: payload.name, base_configuration: payload.base_configuration,
		expected_revision: null, target_id: payload.target_id, settings: payload.settings, locale,
	}, tr("strategies.saveError"))
}

export function updateStrategyConfiguration(
	strategy: string,
	name: string,
	payload: { expected_revision: number; target_id: string; settings: WorkspaceSettings },
	locale: string,
) {
	return workspaceOperation("workspace.configuration.save", {
		strategy, configuration: name, expected_revision: payload.expected_revision,
		target_id: payload.target_id, settings: payload.settings, locale,
	}, tr("strategies.saveError"))
}

export function resetStrategyConfiguration(strategy: string, name: string, revision: number, locale: string) {
	return workspaceOperation("workspace.configuration.reset", { strategy, configuration: name, expected_revision: revision, locale },
		tr("strategies.saveError"))
}

export async function loadDeploymentReadiness(venue: string, mode: "demo" | "live"): Promise<DeploymentReadiness> {
	let credentials: CredentialVenue[]
	try {
		credentials = (await callOperation<{ credentials: CredentialVenue[] }>("credentials.list")).credentials
	} catch (error) {
		throw new Error(errorMessage(error, tr("strategies.venueCredentialsError")))
	}
	const fields = credentials.find((item) => item.venue.toUpperCase() === venue.toUpperCase())?.modes[mode]
	if (!fields) return { adapter_supported: false, credentials_ready: false, missing_credentials: [] }
	const missing = fields.filter((field) => field.required && !field.configured).map((field) => field.label || field.field)
	return { adapter_supported: true, credentials_ready: missing.length === 0, missing_credentials: missing }
}
