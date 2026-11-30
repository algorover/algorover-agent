import { Check, Copy as CopyIcon } from "lucide-react"
import { useEffect, useState } from "react"
import { tr } from "../../api/client"
import { Button } from "../../components/ui/button"
import { copyText } from "../../lib/clipboard"

export function PlacementHint({ placement }: { placement: "local" | "remote" }) {
	const [copied, setCopied] = useState<"" | "done" | "failed">("")
	useEffect(() => {
		if (copied !== "done") return
		const timer = window.setTimeout(() => setCopied(""), 2000)
		return () => window.clearTimeout(timer)
	}, [copied])
	const remote = placement === "remote"
	const phrase = tr(remote ? "account.placement.remotePhrase" : "account.placement.localPhrase")
	return (
		<div className="mt-3 text-xs leading-[18px] text-muted-foreground" data-testid="placement-hint">
			<p className="m-0">{tr(remote ? "account.placement.remoteLead" : "account.placement.localLead")}</p>
			<p className="m-0 mt-1 flex flex-wrap items-center gap-2">
				<span>{tr(remote ? "account.placement.remoteSend" : "account.placement.send")}</span>
				<strong className="font-semibold text-foreground">{phrase}</strong>
				<Button variant="outline" size="sm" onClick={() => void copyText(phrase).then((done) => setCopied(done ? "done" : "failed"))}>
					{copied === "done" ? <Check size={14} /> : <CopyIcon size={14} />}
					{tr(copied === "done" ? "account.placement.copied" : "account.placement.copy")}
				</Button>
			</p>
			{copied === "failed" && <p className="m-0 mt-1 text-destructive" role="alert">{tr("account.placement.copyFailed")}</p>}
		</div>
	)
}
