import { venueDisplayName } from "@algorover/ui-kit"
import { useEffect, useState } from "react"
import { tr } from "../../../api/client"
import { callOperation } from "../../../api/operations"
import { credentialsHash } from "../../../app/routes"
import { Button } from "../../../components/ui/button"
import {
	Dialog,
	DialogContent,
	DialogDescription,
	DialogFooter,
	DialogHeader,
	DialogTitle,
} from "../../../components/ui/dialog"
import { Select } from "../../../components/ui/select"
import { memoryWarning, type MemoryStatus } from "../../../model/tradingMemory"
import type { DeploymentReadiness, VenuePurpose } from "../../../model/types"
import { loadDeploymentReadiness } from "./api"
import { runModeClosedText } from "./venueReasons"

export function WorkspaceDeployDialog({
	strategyDisplayName,
	configuration,
	venue,
	tradingPair,
	onClose,
	onDeploy,
	submitting = false,
	runAvailability,
}: {
	strategyDisplayName: string
	configuration: string
	venue: string
	tradingPair: string
	onClose: () => void
	onDeploy: (mode: "demo" | "live") => Promise<void>
	submitting?: boolean
	/** Run availability for this saved exchange. Absent while that data is missing or failed: do not block. */
	runAvailability?: { run_demo: VenuePurpose; run_live: VenuePurpose }
}) {
	const [mode, setMode] = useState<"demo" | "live">("demo")
	const [acknowledged, setAcknowledged] = useState(true)
	const [reviewingLive, setReviewingLive] = useState(false)
	const [readiness, setReadiness] = useState<DeploymentReadiness | null>(null)
	const [error, setError] = useState("")
	// Low memory on this computer is said before the deployment, never a reason to refuse it (ADR 0032).
	const [memory, setMemory] = useState<ReturnType<typeof memoryWarning>>(null)

	useEffect(() => {
		let cancelled = false
		void callOperation<MemoryStatus>("trading.service.status")
			.then((service) => { if (!cancelled) setMemory(memoryWarning(service)) })
			.catch(() => undefined)  // the trading service not running yet: nothing to warn about
		return () => { cancelled = true }
	}, [])

	useEffect(() => {
		let cancelled = false
		setReadiness(null)
		setError("")
		void loadDeploymentReadiness(venue, mode)
			.then((value) => {
				if (!cancelled) setReadiness(value)
			})
			.catch((reason) => {
				if (!cancelled) setError(reason instanceof Error ? reason.message : String(reason))
			})
		return () => {
			cancelled = true
		}
	}, [mode, venue])

	const selectMode = (value: "demo" | "live") => {
		setMode(value)
		setAcknowledged(true)
		setReviewingLive(false)
	}
	const ready = Boolean(readiness?.adapter_supported && readiness.credentials_ready)
	const modeClosedText = runAvailability ? runModeClosedText(runAvailability[mode === "demo" ? "run_demo" : "run_live"]) : undefined
	const otherMode = tr(mode === "demo" ? "strategies.live" : "strategies.demo")
	// When both modes are closed by capability limits, do not suggest switching to a mode that is just as unavailable.
	const otherModeClosed = runAvailability ? runModeClosedText(runAvailability[mode === "demo" ? "run_live" : "run_demo"]) : undefined
	const venueLabel = venueDisplayName(venue)
	const unavailable = !ready || Boolean(error) || Boolean(modeClosedText) || (mode === "live" && (!reviewingLive || !acknowledged))

	return (
		<Dialog
			open
			onOpenChange={(open) => {
				if (!open) onClose()
			}}
		>
			<DialogContent className="workspace-v1-dialog workspace-v1-deploy-dialog">
				<DialogHeader>
					<p className="eyebrow">{tr("strategies.deployConfig")}</p>
					<DialogTitle>{strategyDisplayName}</DialogTitle>
					<DialogDescription>
						{configuration} · {tr("strategies.singleVenueOnly")} · {tr("strategies.deployLockedHelp")}
					</DialogDescription>
				</DialogHeader>
				<div className="workspace-v1-deploy-modes">
					<button
						className={mode === "demo" ? "active" : ""}
						aria-pressed={mode === "demo"}
						onClick={() => selectMode("demo")}
					>
						<b>{tr("strategies.demo")}</b>
						<span>{tr("strategies.demoHint")}</span>
					</button>
					<button
						className={mode === "live" ? "active" : ""}
						aria-pressed={mode === "live"}
						onClick={() => selectMode("live")}
					>
						<b>{tr("strategies.live")}</b>
						<span>{tr("strategies.liveHint")}</span>
					</button>
				</div>
				<div className="workspace-v1-deploy-fields">
					<label>
						<span className="workspace-v1-field-label">{tr("strategies.venueSelect")} <span aria-hidden="true">🔒</span></span>
						<Select
							ariaLabel={tr("strategies.venueSelect")}
							value={venue}
							options={[{ value: venue, label: venueLabel }]}
							onValueChange={() => undefined}
							disabled
						/>
						<small>{tr("strategies.setInVenueSetup")}</small>
					</label>
					<label>
						<span className="workspace-v1-field-label">{tr("strategies.tradingPair")} <span aria-hidden="true">🔒</span></span>
						<input disabled value={tradingPair} />
					</label>
				</div>
				<div className={`workspace-v1-credential-state ${error || (readiness && !ready) ? "error" : "ready"}`}>
					{!readiness && !error && <span>{tr("strategies.venueCredentialsLoading")}</span>}
					{error && <span>{error}</span>}
					{readiness && ready && (
						<><b>✓ {tr("strategies.credentialsReady")}</b><span>{tr("strategies.credentialsReadyForMode", { mode: tr(`strategies.${mode}`), venue })}</span></>
					)}
					{readiness && !readiness.adapter_supported && <span>{tr("strategies.venueUnsupported", { venue: venueLabel })}</span>}
					{readiness?.adapter_supported && !readiness.credentials_ready && (
						<>
							<b>{tr("strategies.venueCredentialsMissing")}</b>
							<span>{readiness.missing_credentials.join(", ")}</span>
							<Button asChild variant="link" className="h-auto justify-self-start p-0">
								<a href={credentialsHash({ venue, mode })} onClick={onClose}>{tr("strategies.configureCredentials")}</a>
							</Button>
						</>
					)}
				</div>
				{memory && (
					<div className="workspace-v1-credential-state warning" role="status">
						<span>{tr("strategies.memoryLowDeploy", memory)}</span>
					</div>
				)}
				{modeClosedText && (
					<div className="workspace-v1-credential-state error" role="status">
						<span>{modeClosedText}</span>
						{!otherModeClosed && <span>{tr("strategies.venueModeBlockedHint", { mode: otherMode })}</span>}
					</div>
				)}
				{mode === "live" && reviewingLive && (
					<label className="workspace-v1-live-ack">
						<input
							type="checkbox"
							checked={acknowledged}
							onChange={(event) => setAcknowledged(event.target.checked)}
						/>
						{tr("strategies.liveAck")}
					</label>
				)}
				<DialogFooter>
					<Button variant="outline" onClick={onClose}>
						{tr("common.cancel")}
					</Button>
					{mode === "live" && !reviewingLive && !modeClosedText ? (
						<Button disabled={!ready || Boolean(error)} onClick={() => setReviewingLive(true)}>
							{tr("strategies.reviewLiveDeployment")}
						</Button>
					) : (
						<Button variant={mode === "live" ? "destructive" : "default"} disabled={unavailable || submitting} onClick={() => void onDeploy(mode)}>
							{mode === "live" ? tr("strategies.startLive") : tr("strategies.startDemo")}
						</Button>
					)}
				</DialogFooter>
			</DialogContent>
		</Dialog>
	)
}
