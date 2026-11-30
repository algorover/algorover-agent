import { type FormEvent, useCallback, useEffect, useRef, useState } from "react"
import { errorMessage, tr } from "@/api/client"
import { newIdempotencyKey, OperationError } from "@/api/operations"
import {
	accessTime,
	browseRedeemStrategies,
	claimRedeemCode,
	formatRedeemInput,
	type RedeemClaim,
	resolveRedeemCode,
	type ResolvedRedeemCode,
} from "@/api/strategyAccess"
import type { MarketplaceStrategy } from "@/model/types"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { Input } from "../../components/ui/input"
import styles from "./MarketplaceOperations.module.scss"

/**
 * What opens the dialog: a strategy whose download needs a code, a code from a conversation, or both;
 * neither (the page's "use a redeem code" entry) explains how codes work before one is typed.
 * ``version`` is the strategy's current version when the opener knows it: a universal code names no
 * strategy, so the install after it needs the version from here or from the picked strategy.
 */
export type RedeemRequest = { slug?: string; name?: string; version?: string; code?: string }

type InstallTarget = Pick<MarketplaceStrategy, "slug" | "version" | "name">
/** The Invite-only strategy a universal code is spent on: the one the dialog was opened for, or one picked in it. */
type UniversalTarget = { slug: string; name: string; version?: string }
/** Claim refusals that leave the code unused and ask for another strategy. */
const PICK_AGAIN_CODES = ["redeem_strategy_required", "redeem_strategy_not_eligible"]

const DAY_MS = 86_400_000

function estimatedExpiry(resolved: ResolvedRedeemCode, now = Date.now()): string {
	const current = resolved.viewer?.expires_at ? Date.parse(resolved.viewer.expires_at) : Number.NaN
	return new Date(Math.max(Number.isNaN(current) ? now : current, now) + resolved.validity_days * DAY_MS).toISOString()
}

function accessLine(resolved: ResolvedRedeemCode): string | null {
	const expiresAt = resolved.viewer?.expires_at
	if (!expiresAt) return null
	if (resolved.viewer?.entitled) return tr("marketplace.redeem.currentExpiry", { date: accessTime(expiresAt) })
	return tr("marketplace.redeem.lapsedOn", { date: accessTime(expiresAt) })
}

function claimLine(claim: RedeemClaim): string | null {
	const expiresAt = claim.entitlement?.expires_at
	if (!expiresAt) return null
	if (claim.result === "renewed" && claim.previous_expires_at)
		return tr("marketplace.redeem.renewedUntil", { from: accessTime(claim.previous_expires_at), to: accessTime(expiresAt) })
	return tr("marketplace.redeem.claimedUntil", { date: accessTime(expiresAt) })
}

function blockedReason(resolved: ResolvedRedeemCode): string | null {
	if (!resolved.strategy) {
		// A universal code: only its own state counts until a strategy is chosen.
		if (resolved.code_status === "disabled") return tr("marketplace.redeem.universalDisabled")
		if (resolved.code_status !== "used") return null
		if (resolved.claimed_strategy) return tr("marketplace.redeem.universalUsedOn", { name: resolved.claimed_strategy.name })
		return tr(resolved.viewer?.used_by_viewer ? "marketplace.redeem.universalUsedByYou" : "marketplace.redeem.universalUsedByOther")
	}
	const unavailable = !resolved.strategy.available || !resolved.strategy.current_version
	// Even an entitled account cannot install a strategy without a current Live version.
	if (resolved.viewer?.entitled) return unavailable ? tr("marketplace.redeem.unavailable") : null
	if (resolved.code_status === "used")
		return tr(resolved.viewer?.used_by_viewer ? "marketplace.redeem.usedByYou" : "marketplace.redeem.usedByOther")
	if (resolved.code_status === "disabled") return tr("marketplace.redeem.disabled")
	return unavailable ? tr("marketplace.redeem.unavailable") : null
}

function UniversalStrategyPicker({ disabled, onPick }: { disabled: boolean; onPick: (target: UniversalTarget) => void }) {
	const [query, setQuery] = useState("")
	const [applied, setApplied] = useState("")
	const [items, setItems] = useState<MarketplaceStrategy[] | null>(null)
	const [failed, setFailed] = useState(false)
	useEffect(() => {
		const controller = new AbortController()
		setItems(null)
		setFailed(false)
		browseRedeemStrategies(applied, controller.signal)
			.then((found) => { if (!controller.signal.aborted) setItems(found) })
			.catch(() => { if (!controller.signal.aborted) setFailed(true) })
		return () => controller.abort()
	}, [applied])
	return (
		<div className={styles.redeemPicker}>
			<div className={styles.redeemPickerSearch}>
				<Input
					aria-label={tr("marketplace.redeem.universalSearch")}
					placeholder={tr("marketplace.redeem.universalSearch")}
					value={query}
					onChange={(event) => setQuery(event.target.value)}
					onKeyDown={(event) => {
						if (event.key !== "Enter") return
						event.preventDefault()
						setApplied(query.trim())
					}}
				/>
				<Button type="button" variant="outline" onClick={() => setApplied(query.trim())}>
					{tr("common.search")}
				</Button>
			</div>
			{failed ? (
				<p role="alert">{tr("marketplace.redeem.universalLoadError")}</p>
			) : items === null ? (
				<p>{tr("marketplace.redeem.universalLoading")}</p>
			) : !items.length ? (
				<p>{tr("marketplace.redeem.universalEmpty")}</p>
			) : (
				<ul className={styles.redeemPickerList} aria-label={tr("marketplace.redeem.universalListLabel")}>
					{items.map((item) => (
						<li key={item.slug}>
							<button type="button" disabled={disabled}
								onClick={() => onPick({ slug: item.slug, name: item.name, version: item.version })}>
								<span>{item.name}</span>
								{item.summary && <small>{item.summary}</small>}
							</button>
						</li>
					))}
				</ul>
			)}
		</div>
	)
}

export function RedeemDialog({
	request,
	authenticated,
	onClose,
	onLoginRequired,
	onInstall,
}: {
	request: RedeemRequest | null
	authenticated: boolean
	onClose: () => void
	onLoginRequired: (pending: RedeemRequest) => void
	/** Install the strategy (the page's install flow); resolves true once installed. */
	onInstall: (item: InstallTarget) => Promise<boolean>
}) {
	const [code, setCode] = useState("")
	const [expectedSlug, setExpectedSlug] = useState<string | undefined>()
	const [resolved, setResolved] = useState<ResolvedRedeemCode | null>(null)
	const [busy, setBusy] = useState<"" | "checking" | "redeeming" | "renewing" | "installing">("")
	const [message, setMessage] = useState("")
	// What the used code gave; once set, a retried install does not use the code again.
	const [claim, setClaim] = useState<RedeemClaim | null>(null)
	// The flow finished with an expiry to show: the dialog stays open until the user closes it.
	const [done, setDone] = useState<{ installed: boolean } | null>(null)
	// A universal code: the strategy picked in the dialog, and whether the one it was opened for was given up.
	const [picked, setPicked] = useState<UniversalTarget | null>(null)
	const [choosing, setChoosing] = useState(false)
	// One key per code (and, for a universal code, per chosen strategy): retrying the same click replays
	// the same Server result.
	const claimKey = useRef({ code: "", key: "" })

	const check = useCallback(async (value: string) => {
		if (!value.trim()) return
		setBusy("checking")
		setMessage("")
		setResolved(null)
		setClaim(null)
		setDone(null)
		setPicked(null)
		setChoosing(false)
		try {
			setResolved(await resolveRedeemCode(value))
		} catch (error) {
			setMessage(errorMessage(error, tr("marketplace.redeem.checkError")))
		} finally {
			setBusy("")
		}
	}, [])

	useEffect(() => {
		if (!request) return
		const initial = formatRedeemInput(request.code ?? "")
		setCode(initial)
		setExpectedSlug(request.slug)
		setResolved(null)
		setClaim(null)
		setDone(null)
		setPicked(null)
		setChoosing(false)
		setMessage("")
		if (initial) void check(initial)
	}, [check, request])

	const strategy = resolved?.strategy ?? null
	const universal = Boolean(resolved) && !strategy
	const requested: UniversalTarget | null = request?.slug
		? { slug: request.slug, name: request.name ?? request.slug, version: request.version } : null
	const universalTarget = universal ? picked ?? (choosing ? null : requested) : null
	const otherStrategy = strategy && expectedSlug && strategy.slug !== expectedSlug ? strategy : null
	const blocked = resolved && !otherStrategy ? blockedReason(resolved) : null
	// A universal code has no viewer state for a strategy: the claim itself extends access already held.
	const entitled = !universal && Boolean(resolved?.viewer?.entitled)
	// An account that holds the strategy may still use an unused code: it extends the current expiry.
	// Access without an expiry has nothing to extend.
	const renewable = entitled && resolved?.code_status === "available" && Boolean(resolved.viewer?.expires_at)

	const run = async (action: "redeem" | "renew" | "install") => {
		if (!resolved || otherStrategy || blocked) return
		const chosen = strategy ? { slug: strategy.slug, name: strategy.name, version: strategy.current_version ?? "" } : universalTarget
		if (!chosen) return
		const target = { slug: chosen.slug, name: chosen.name, version: chosen.version ?? "" }
		if (!authenticated) {
			onLoginRequired({ slug: target.slug, name: target.name, code, ...(universal && target.version ? { version: target.version } : {}) })
			return
		}
		setBusy(action === "install" ? "installing" : action === "renew" ? "renewing" : "redeeming")
		setMessage("")
		try {
			let used = claim
			if (action !== "install" && !used) {
				const use = universal ? `${code}|${target.slug}` : code
				if (claimKey.current.code !== use) claimKey.current = { code: use, key: newIdempotencyKey("redeem") }
				used = await claimRedeemCode(code, claimKey.current.key, universal ? target.slug : undefined)
				if (used.entitlement?.status === "revoked") {
					setMessage(tr("marketplace.redeem.revokedAfterUse"))
					return
				}
				if (universal && used.result === "already_entitled") {
					// Access without an expiry has nothing to extend: the code is still unused, for another strategy.
					setMessage(tr("marketplace.redeem.universalAlreadyEntitled", { name: target.name }))
					setPicked(null)
					setChoosing(true)
					return
				}
				if (universal && used.result === "already_claimed_by_you" && used.strategy?.slug !== target.slug) {
					// Spent earlier on another strategy: nothing was granted for this one.
					setMessage(used.strategy ? tr("marketplace.redeem.universalUsedOn", { name: used.strategy.name })
						: tr("marketplace.redeem.universalUsedByYou"))
					return
				}
				setClaim(used)
			}
			if (action === "renew") {
				if (used && claimLine(used)) setDone({ installed: false })
				else onClose()
				return
			}
			if (!target.version) {
				// A universal code used for a strategy whose version this page was not given: it is unlocked,
				// and its Marketplace card installs it.
				setDone({ installed: false })
				return
			}
			setBusy("installing")
			if (!(await onInstall(target))) return
			// Nothing new to show (no code used, or a strategy that needs none): close as before.
			if (used && (universal || claimLine(used))) setDone({ installed: true })
			else onClose()
		} catch (error) {
			setMessage(errorMessage(error, tr("marketplace.redeem.redeemError")))
			if (universal && error instanceof OperationError && PICK_AGAIN_CODES.includes(error.code)) {
				setPicked(null)
				setChoosing(true)
			}
		} finally {
			setBusy("")
		}
	}

	const submit = (event: FormEvent) => {
		event.preventDefault()
		void check(code)
	}

	const usable = resolved && !otherStrategy && !blocked && resolved.code_status === "available"
	const validity = (resolved?.validity_days ?? 0) > 0
	const access = resolved ? accessLine(resolved) : null
	// After the code was used the dialog shows what it gave, also while a failed install is retried.
	const claimed = claim ? claimLine(claim) : null
	const disabled = !resolved || Boolean(otherStrategy) || Boolean(blocked) || Boolean(busy) || (universal && !universalTarget)
	// The strategy a used universal code went to, for the lines after the claim.
	const spentOn = claim?.strategy?.name ?? universalTarget?.name ?? ""

	return (
		<Dialog open={Boolean(request)} onOpenChange={(open) => !open && !busy && onClose()}>
			<DialogContent className={styles.redeemDialog}>
				<DialogHeader>
					<DialogTitle>{tr("marketplace.redeem.title")}</DialogTitle>
					<DialogDescription>
						{request?.name ? tr("marketplace.redeem.descriptionFor", { name: request.name }) : tr("marketplace.redeem.description")}
					</DialogDescription>
				</DialogHeader>
				{request && !request.slug && !request.code && (
					<ol className={styles.redeemSteps} aria-label={tr("marketplace.redeem.stepsLabel")}>
						<li>{tr("marketplace.redeem.stepGet")}</li>
						<li>{tr("marketplace.redeem.stepCheck")}</li>
						<li>{tr("marketplace.redeem.stepRedeem")}</li>
					</ol>
				)}
				<form className={styles.redeemForm} onSubmit={submit}>
					<Input
						aria-label={tr("marketplace.redeem.codeLabel")}
						placeholder="EP-XXXX-XXXX-XXXX-XXXX"
						autoComplete="off"
						spellCheck={false}
						value={code}
						disabled={Boolean(busy)}
						onChange={(event) => {
							setCode(formatRedeemInput(event.target.value))
							setResolved(null)
							setClaim(null)
							setDone(null)
							setPicked(null)
							setChoosing(false)
							setMessage("")
						}}
					/>
					<Button type="submit" variant="outline" disabled={!code || Boolean(busy)}>
						{busy === "checking" ? tr("marketplace.redeem.checking") : tr("marketplace.redeem.check")}
					</Button>
				</form>
				{resolved && universal && (
					<div className={`${styles.redeemResult} ${done ? styles.redeemDone : ""}`} role="status">
						{claim ? (
							<>
								<p className={styles.redeemStrategy}>
									{tr("marketplace.redeem.universalLine", { name: spentOn, days: resolved.validity_days })}
								</p>
								{claimed && <p>{claimed}</p>}
								{done && <p>{tr(done.installed ? "marketplace.redeem.installedNow" : "marketplace.redeem.universalInstallLater", { name: spentOn })}</p>}
							</>
						) : blocked ? (
							<p>{blocked}</p>
						) : universalTarget ? (
							<>
								<p className={styles.redeemStrategy}>
									{tr("marketplace.redeem.universalLine", { name: universalTarget.name, days: resolved.validity_days })}
								</p>
								<p>{tr("marketplace.redeem.universalReady", { name: universalTarget.name })}</p>
								{picked && (
									<Button variant="outline" disabled={Boolean(busy)} onClick={() => setPicked(null)}>
										{tr("marketplace.redeem.universalChange")}
									</Button>
								)}
							</>
						) : (
							<>
								<p className={styles.redeemStrategy}>{tr("marketplace.redeem.universalPick", { days: resolved.validity_days })}</p>
								<UniversalStrategyPicker disabled={Boolean(busy)} onPick={(target) => {
									setPicked(target)
									setMessage("")
								}} />
							</>
						)}
					</div>
				)}
				{resolved && strategy && (
					<div className={`${styles.redeemResult} ${done ? styles.redeemDone : ""}`} role="status">
						<p className={styles.redeemStrategy}>
							{tr("marketplace.redeem.strategyLine", {
								name: strategy.name,
								agent: resolved.agent?.display_name ?? "",
							})}
						</p>
						{claimed ? (
							<>
								<p>{claimed}</p>
								{done?.installed && <p>{tr("marketplace.redeem.installedNow", { name: strategy.name })}</p>}
							</>
						) : otherStrategy ? (
							<>
								<p>{tr("marketplace.redeem.otherStrategy", { name: otherStrategy.name })}</p>
								<Button variant="outline" onClick={() => setExpectedSlug(otherStrategy.slug)}>
									{tr("marketplace.redeem.switchStrategy", { name: otherStrategy.name })}
								</Button>
							</>
						) : (
							<>
								{validity && resolved.code_status === "available" && (
									<p className={styles.redeemValidity}>{tr("marketplace.redeem.validity", { days: resolved.validity_days })}</p>
								)}
								{access && <p>{access}</p>}
								<p>{blocked ?? tr(renewable ? "marketplace.redeem.renewReady" : entitled ? "marketplace.redeem.entitled" : "marketplace.redeem.ready")}</p>
								{validity && usable && resolved.viewer && (!entitled || renewable) && (
									<p>{tr(entitled ? "marketplace.redeem.renewEstimate" : "marketplace.redeem.estimate", {
										date: accessTime(estimatedExpiry(resolved)),
									})}</p>
								)}
							</>
						)}
					</div>
				)}
				{message && (
					<p className={styles.redeemError} role="alert">
						{message}
					</p>
				)}
				<div className={styles.detailActions}>
					{done ? (
						<Button onClick={onClose}>{tr("marketplace.redeem.done")}</Button>
					) : (
						<>
							{renewable && (
								<Button disabled={disabled} onClick={() => void run("renew")}>
									{busy === "renewing" ? tr("marketplace.redeem.renewing") : tr("marketplace.redeem.renew")}
								</Button>
							)}
							<Button variant={renewable ? "outline" : "default"} disabled={disabled}
								onClick={() => void run(entitled ? "install" : "redeem")}>
								{busy === "installing" ? tr("jobs.stages.installing")
									: busy === "redeeming" ? tr("marketplace.redeem.redeeming")
										: tr(entitled || claim ? "marketplace.redeem.installOnly" : "marketplace.redeem.redeemAndInstall")}
							</Button>
							<Button variant="outline" disabled={Boolean(busy)} onClick={onClose}>
								{tr("common.cancel")}
							</Button>
						</>
					)}
				</div>
			</DialogContent>
		</Dialog>
	)
}
