import { RefreshCw, TriangleAlert } from "lucide-react"
import { tr } from "../../api/client"
import { Alert, AlertDescription } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"

type Props = {
	/** The failure code of the status check the Marketplace could not answer. */
	reason: string
	onRecheck: () => Promise<void>
}

export function AuthServiceNotice({ reason, onRecheck }: Props) {
	const detail = reason === "rate_limited" ? tr("auth.sessionCheckRateLimited") : tr("auth.sessionCheckUnavailable")
	return (
		<Alert variant="warning" data-testid="auth-service-notice">
			<TriangleAlert size={16} />
			<AlertDescription className="flex flex-wrap items-center justify-between gap-2">
				<span>{detail}</span>
				<Button type="button" variant="outline" size="sm" onClick={() => { void onRecheck() }}>
					<RefreshCw size={14} />
					{tr("auth.sessionCheckNow")}
				</Button>
			</AlertDescription>
		</Alert>
	)
}
