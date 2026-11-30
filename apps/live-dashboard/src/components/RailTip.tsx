import type { ReactElement } from "react"
import { Tooltip, TooltipContent, TooltipTrigger } from "./ui/tooltip"

export function RailTip({ label, show, children }: { label: string; show: boolean; children: ReactElement }) {
	return (
		<Tooltip>
			<TooltipTrigger asChild>{children}</TooltipTrigger>
			{show && <TooltipContent side="right">{label}</TooltipContent>}
		</Tooltip>
	)
}
