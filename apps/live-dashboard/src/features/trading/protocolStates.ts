/** The trading protocol's state words (``contracts/trading/v1/trading-protocol.json``, ``states``).
 *
 * The backend defines them (``algorover_core.trading.states``); ``protocolStates.test.ts`` fails when this file
 * and the contract differ. A state compared against a word that is not in its list does not compile. */

export const SERVICE_STATES = ["stopped", "starting", "running", "degraded", "stopping"] as const
export type ServiceState = (typeof SERVICE_STATES)[number]

export const ENGINE_STATES = ["starting", "standby", "connecting", "syncing", "ready", "degraded", "draining", "failed"] as const
export type EngineState = (typeof ENGINE_STATES)[number]

export const INSTANCE_DESIRED_STATES = ["running", "stopped"] as const
export type InstanceDesired = (typeof INSTANCE_DESIRED_STATES)[number]

export const STOP_POLICY_STATES = ["keep", "flatten"] as const
export type StopPolicy = (typeof STOP_POLICY_STATES)[number]

export const INSTANCE_ACTUAL_STATES = ["pending", "starting", "running", "stopping", "flattening", "stopped", "failed"] as const
export type InstanceActual = (typeof INSTANCE_ACTUAL_STATES)[number]

export const RISK_MODE_STATES = ["normal", "reduce_only", "halted"] as const
export type RiskMode = (typeof RISK_MODE_STATES)[number]

export const INTENT_STATES = ["new", "submitting", "accepted", "partially_filled", "filled", "cancelled", "rejected", "expired", "unresolved"] as const
export type IntentState = (typeof INTENT_STATES)[number]

export const EXPOSURE_STATES = ["syncing", "flat", "owned", "unattributed"] as const
export type ExposureState = (typeof EXPOSURE_STATES)[number]

export const COMMAND_STATES = ["accepted", "executing", "applied", "rejected", "failed"] as const
export type CommandState = (typeof COMMAND_STATES)[number]

export const POWER_INHIBIT_STATES = ["active", "partial", "inactive", "unavailable"] as const
export type PowerInhibit = (typeof POWER_INHIBIT_STATES)[number]

/** Contract key -> the list above; the test walks this. */
export const PROTOCOL_STATES = {
	service: SERVICE_STATES,
	engine: ENGINE_STATES,
	instance_desired: INSTANCE_DESIRED_STATES,
	stop_policy: STOP_POLICY_STATES,
	instance_actual: INSTANCE_ACTUAL_STATES,
	risk_mode: RISK_MODE_STATES,
	intent: INTENT_STATES,
	exposure: EXPOSURE_STATES,
	command: COMMAND_STATES,
	power_inhibit: POWER_INHIBIT_STATES,
} as const
