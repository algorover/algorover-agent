import { TriangleAlert, X } from "lucide-react"
import { useState } from "react"
import { tr } from "../../api/client"
import { Alert, AlertDescription } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"

export function AutostartNotice() {
	const [closed, setClosed] = useState(false)
	if (closed) return null
	return (
		<Alert variant="warning" className="notice" data-testid="autostart-notice">
			<TriangleAlert size={16} />
			<AlertDescription className="flex items-start justify-between gap-2">
				<span>{tr("nav.noAutostartHint")}</span>
				<Button type="button" variant="ghost" size="icon" className="size-6 shrink-0" aria-label={tr("common.dismiss")} onClick={() => setClosed(true)}>
					<X size={14} />
				</Button>
			</AlertDescription>
		</Alert>
	)
}
