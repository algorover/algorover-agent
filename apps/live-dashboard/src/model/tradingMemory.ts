/** What the low-memory warning reads of ``trading.service.status`` (ADR 0032): trading accounts run side by
 * side, each with its own node process, so the trading service says when this computer runs short of memory. */
export type MemoryStatus = {
	memory?: { available_bytes?: number | null; low?: boolean }
	engines?: Array<{ engine?: { state?: string } | null }>
}

/** Engine states in which the account's node exists (it connects, syncs or trades). */
const nodeStates = new Set(["connecting", "syncing", "ready", "degraded"])

export function memoryWarning(service: MemoryStatus | null | undefined): { available: string; count: number } | null {
	const memory = service?.memory
	if (!memory?.low || typeof memory.available_bytes !== "number") return null
	return { available: (memory.available_bytes / 1024 ** 3).toFixed(1),
		count: (service?.engines ?? []).filter((engine) => nodeStates.has(engine.engine?.state ?? "")).length }
}
