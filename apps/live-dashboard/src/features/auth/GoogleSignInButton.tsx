import { useEffect, useState } from "react"
import { Check, Copy, ExternalLink, RefreshCw } from "lucide-react"
import { tr } from "../../api/client"
import { Button } from "../../components/ui/button"
import { copyText } from "../../lib/clipboard"
import type { GoogleSetup } from "./useDashboardAuth"

type Props = {
	busy: boolean
	setup: GoogleSetup
	onOpen: () => Promise<boolean>
	/** The person followed the one-use link: it is spent now, whatever happens in that tab. */
	onLinkOpened?: () => void
	/** A fresh link for the same sign-in, after the earlier one was followed without finishing. */
	onRenew?: () => Promise<boolean>
}

const COPIED_MS = 2000

export function GoogleSignInButton({ busy, setup, onOpen, onLinkOpened, onRenew }: Props) {
	const opening = setup.state === "opening"
	const link = opening ? setup.authorizationUrl : undefined
	const linkOpened = Boolean(link && setup.linkOpened)
	const [copied, setCopied] = useState(false)
	const [renewing, setRenewing] = useState(false)

	useEffect(() => {
		if (!copied) return
		const timer = window.setTimeout(() => setCopied(false), COPIED_MS)
		return () => window.clearTimeout(timer)
	}, [copied])
	useEffect(() => { if (!link) setCopied(false) }, [link])

	return (
		<div className="grid gap-2">
			{linkOpened && (
				// The Marketplace spends the link when the browser follows it, before any account is
				// chosen: once followed it cannot open again, only a fresh one can.
				<Button
					type="button"
					className="w-full"
					disabled={renewing}
					onClick={() => {
						if (!onRenew) return
						setRenewing(true)
						void onRenew().finally(() => setRenewing(false))
					}}
				>
					<RefreshCw size={16} />
					{tr("auth.googleRenewLink")}
				</Button>
			)}
			{link && !linkOpened && (
				<div className="flex gap-2">
					<Button asChild className="min-w-0 flex-1">
						<a href={link} target="_blank" rel="noopener noreferrer" onClick={() => onLinkOpened?.()}>
							<ExternalLink size={16} />
							{tr("auth.googleOpenLink")}
						</a>
					</Button>
					{/* The link opens once: copying lets the person paste it into a browser signed in to Google instead. */}
					<Button
						type="button"
						variant="outline"
						size="icon"
						aria-label={copied ? tr("auth.googleLinkCopied") : tr("auth.googleCopyLink")}
						title={copied ? tr("auth.googleLinkCopied") : tr("auth.googleCopyLink")}
						onClick={() => { void copyText(link).then((done) => { if (done) setCopied(true) }) }}
					>
						{copied ? <Check size={16} /> : <Copy size={16} />}
					</Button>
				</div>
			)}
			<Button
				type="button"
				variant="outline"
				className="w-full"
				disabled={busy && !opening}
				onClick={() => {
					void onOpen()
				}}
			>
				<ExternalLink size={16} />
				{opening ? tr("auth.cancelGoogle") : tr("auth.google")}
			</Button>
		</div>
	)
}
