import { Check } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import i18n, { normalizeSupportedLocale } from "../../i18n"
import { tr } from "../../api/client"
import { callOperation, OperationError } from "../../api/operations"
import { CopyIcon } from "../../components/icons"
import { Button } from "../../components/ui/button"
import { Card } from "../../components/ui/card"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../../components/ui/table"
import { copyText } from "../../lib/clipboard"

type Reward = {
	role: "inviter" | "invitee"
	code: string
	validity_days: number
	status: "unused" | "claimed" | "disabled"
	claimed_strategy_slug?: string | null
}
/** ``account.referral.get``: the account's invite code and the universal redeem codes it was rewarded with. */
export type ReferralState = {
	/** False while the programme is switched off; rewards issued earlier stay listed and usable. */
	enabled: boolean
	code: string
	invited_count: number
	inviter_validity_days: number
	invitee_validity_days: number
	rewards: Reward[]
}

const rewardStatus = (reward: Reward) =>
	reward.status === "claimed"
		? reward.claimed_strategy_slug ? tr("referral.statusClaimedOn", { strategy: reward.claimed_strategy_slug }) : tr("referral.statusClaimed")
		: tr(reward.status === "disabled" ? "referral.statusDisabled" : "referral.statusUnused")

export function ReferralSection({ onRedeem }: { onRedeem?: (code: string) => void }) {
	const [state, setState] = useState<ReferralState | null>(null)
	const [status, setStatus] = useState<"loading" | "failed" | "unavailable" | "">("loading")
	const [copied, setCopied] = useState<"" | "done" | "failed">("")
	const load = useCallback(async (isCurrent: () => boolean = () => true) => {
		setStatus("loading")
		try {
			const value = await callOperation<ReferralState>("account.referral.get", { locale: normalizeSupportedLocale(i18n.language) ?? "en" })
			if (!isCurrent()) return
			setState(value)
			setStatus("")
		} catch (error) {
			if (!isCurrent()) return
			setStatus(error instanceof OperationError && error.code === "referral_unavailable" ? "unavailable" : "failed")
		}
	}, [])
	useEffect(() => {
		let current = true
		void load(() => current)
		return () => { current = false }
	}, [load])
	useEffect(() => {
		if (copied !== "done") return
		const timer = window.setTimeout(() => setCopied(""), 2000)
		return () => window.clearTimeout(timer)
	}, [copied])

	if (status === "unavailable") return null
	const rewards = state?.rewards ?? []
	if (state && !state.enabled && !rewards.length) return null
	const heading = <h3 className="mt-7 mb-3 text-base leading-6 font-semibold">{tr("referral.title")}</h3>
	if (!state)
		return (
			<>
				{heading}
				<p className="m-0 flex items-center gap-3 text-xs text-muted-foreground" role={status === "failed" ? "alert" : "status"}>
					{tr(status === "failed" ? "referral.loadFailed" : "referral.loading")}
					{status === "failed" && <Button variant="outline" size="sm" onClick={() => void load()}>{tr("referral.retry")}</Button>}
				</p>
			</>
		)
	const copy = async () => setCopied(await copyText(state.code) ? "done" : "failed")
	return (
		<>
			{heading}
			<div className="grid max-w-[720px] gap-3 rounded-lg border border-border bg-surface-input p-4">
				{state.enabled ? (
					<>
						<div className="flex flex-wrap items-center gap-3">
							<span className="text-xs leading-[18px] text-muted-foreground">{tr("referral.codeLabel")}</span>
							<code className="text-base leading-6 font-semibold tracking-wider text-foreground select-all">{state.code}</code>
							<Button variant="outline" size="sm" onClick={() => void copy()}>
								{copied === "done" ? <Check size={14} /> : <CopyIcon size={14} />}
								{tr(copied === "done" ? "referral.copied" : "referral.copy")}
							</Button>
						</div>
						{copied === "failed" && <span className="text-xs leading-[18px] text-destructive" role="alert">{tr("referral.copyFailed")}</span>}
						<span className="text-xs leading-[18px] text-muted-foreground">
							{tr("referral.rules", { inviter: state.inviter_validity_days, invitee: state.invitee_validity_days })}
						</span>
						<span className="text-xs leading-[18px] text-text-secondary">{tr("referral.invitedCount", { count: state.invited_count })}</span>
					</>
				) : (
					<span className="text-xs leading-[18px] text-warning">{tr("referral.paused")}</span>
				)}
				<span className="text-sm leading-5 font-medium text-foreground">{tr("referral.rewards")}</span>
				{rewards.length ? (
					<Card className="gap-0 overflow-hidden border-border shadow-none">
						<Table>
							<TableHeader>
								<TableRow className="border-border hover:bg-transparent">
									<TableHead className="px-4">{tr("referral.code")}</TableHead>
									<TableHead>{tr("referral.days")}</TableHead>
									<TableHead>{tr("referral.status")}</TableHead>
									<TableHead>{tr("referral.source")}</TableHead>
									<TableHead className="w-24" />
								</TableRow>
							</TableHeader>
							<TableBody>
								{rewards.map((reward) => (
									<TableRow className="border-border hover:bg-hover" key={reward.code}>
										<TableCell className="px-4 font-mono text-foreground">{reward.code}</TableCell>
										<TableCell className="text-text-secondary">{tr("referral.daysValue", { days: reward.validity_days })}</TableCell>
										<TableCell className="text-text-secondary">{rewardStatus(reward)}</TableCell>
										<TableCell className="text-muted-foreground">{tr(reward.role === "inviter" ? "referral.sourceInviter" : "referral.sourceInvitee")}</TableCell>
										<TableCell>
											{reward.status === "unused" && onRedeem && (
												<Button variant="outline" size="sm" aria-label={tr("referral.useLabel", { code: reward.code })}
													onClick={() => onRedeem(reward.code)}>
													{tr("referral.use")}
												</Button>
											)}
										</TableCell>
									</TableRow>
								))}
							</TableBody>
						</Table>
					</Card>
				) : (
					<span className="text-xs leading-[18px] text-muted-foreground">{tr("referral.rewardsEmpty")}</span>
				)}
			</div>
		</>
	)
}
