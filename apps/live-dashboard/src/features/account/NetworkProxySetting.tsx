import { useEffect, useState } from "react"
import i18n from "../../i18n"
import { tr } from "../../api/client"
import { callOperation, OperationError } from "../../api/operations"

/**
 * ``network.proxy.get`` / ``network.proxy.set``: the URL itself never reaches the page, only its host.
 * ``exit_ips`` is carried but never shown: the page only warns that an API key IP whitelist may break the proxy.
 */
export type NetworkProxyState = {
	enabled: boolean
	allowed: boolean
	active: boolean
	proxy_host: string | null
	exit_ips: string[]
	checked_at: string | null
}

export function unreachableMessage(failure: OperationError): string {
	if (failure.code === "network_proxy_not_allowed") return tr("networkProxy.notAllowed")
	if (failure.code !== "network_proxy_unreachable") return tr("networkProxy.saveFailed")
	const parameters = failure.failure?.parameters
	const stage = parameters && typeof parameters === "object" ? (parameters as Record<string, unknown>).stage : undefined
	const status = parameters && typeof parameters === "object" ? (parameters as Record<string, unknown>).status : undefined
	const key = typeof stage === "string" ? `networkProxy.unreachableStages.${stage}` : ""
	if (key && i18n.exists(key)) return tr(key, { status: typeof status === "number" ? String(status) : "" })
	return tr("networkProxy.unreachable")
}

export function NetworkProxySetting() {
	const [state, setState] = useState<NetworkProxyState | null>(null)
	const [busy, setBusy] = useState(false)
	const [error, setError] = useState("")
	useEffect(() => {
		let current = true
		callOperation<NetworkProxyState>("network.proxy.get")
			.then((value) => { if (current) setState(value) })
			.catch(() => { if (current) setError(tr("networkProxy.loadFailed")) })
		return () => { current = false }
	}, [])
	if (!state) return error ? <p className="m-0 text-xs text-muted-foreground">{error}</p> : null
	if (!state.allowed && !state.enabled) return null
	const toggle = async () => {
		setBusy(true)
		setError("")
		try {
			setState(await callOperation<NetworkProxyState>("network.proxy.set", { enabled: !state.enabled }))
		} catch (failure) {
			setError(failure instanceof OperationError ? unreachableMessage(failure) : tr("networkProxy.saveFailed"))
		} finally {
			setBusy(false)
		}
	}
	const status = tr(state.active ? "networkProxy.on" : state.enabled ? "networkProxy.deniedDirect" : "networkProxy.off")
	return (
		<div className="flex max-w-[560px] items-start justify-between gap-6 rounded-lg border border-border bg-surface-input p-4">
			<div className="grid gap-1">
				<span className="text-sm leading-5 font-medium text-foreground">{tr("networkProxy.label")}</span>
				<span className="text-xs leading-[18px] text-muted-foreground">{tr("networkProxy.hint")}</span>
				<span className="text-xs leading-[18px] text-muted-foreground">{tr("networkProxy.whitelist")}</span>
				<span className="text-xs leading-[18px] text-text-secondary" title={state.active ? state.proxy_host ?? undefined : undefined}>{status}</span>
				{error && <span className="text-xs leading-[18px] text-destructive" role="alert">{error}</span>}
			</div>
			<button
				type="button"
				role="switch"
				aria-checked={state.enabled}
				aria-label={tr("networkProxy.label")}
				disabled={busy}
				onClick={() => void toggle()}
				className="relative mt-0.5 h-5 w-9 shrink-0 rounded-full bg-border transition-colors disabled:opacity-60 aria-checked:bg-primary"
			>
				<span className={`absolute top-0.5 left-0.5 size-4 rounded-full bg-background shadow transition-transform ${state.enabled ? "translate-x-4" : ""}`} />
			</button>
		</div>
	)
}
