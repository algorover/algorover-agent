import { tr } from "../../../api/client"
import { Button } from "../../../components/ui/button"
import { Card } from "../../../components/ui/card"
import type { WorkspaceProjection } from "../../../model/types"

type Props = {
	conflicts: WorkspaceProjection["active_configuration"]["conflicts"]
	disabled: boolean
	onSync: () => void
}

export function WorkspaceConfigurationNotice({ conflicts, disabled, onSync }: Props) {
	return (
		<Card role="alert" className="workspace-v1-alert border-[var(--warning-border)] bg-[var(--warning-soft)]">
			<b>{tr("strategies.staleConfig")}</b>
			<span>{tr("strategies.staleHelp")}</span>
			<ul>
				{conflicts?.map((conflict) => (
					<li key={conflict.field}>
						{conflict.field}: {conflict.previous} → {conflict.current}
					</li>
				))}
			</ul>
			<Button disabled={disabled} onClick={onSync}>{tr("strategies.syncConfiguration")}</Button>
		</Card>
	)
}
