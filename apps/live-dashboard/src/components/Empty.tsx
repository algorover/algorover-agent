import type { ReactNode } from "react"
import { cn } from "@/lib/utils"

/** Pilo artwork from the visual system; the caller's existing state picks one, Empty never decides. */
export type EmptyArt = "search" | "start" | "connect" | "wait" | "error"

export function Empty({
	label,
	art,
	detail,
	children,
	className,
}: {
	label: ReactNode
	art?: EmptyArt
	detail?: ReactNode
	children?: ReactNode
	className?: string
}) {
	if (!art && !detail && !children) return <div className={cn("empty", className)}>{label}</div>
	return (
		<div className={cn("flex min-h-[220px] flex-col items-center justify-center px-4 py-6 text-center", className)}>
			{art && (
				<img
					src={`${import.meta.env.BASE_URL}pilo/pilo-${art}.webp`}
					width={96}
					height={96}
					alt=""
					className="mb-3 size-24 object-contain"
				/>
			)}
			<div className="text-sm leading-[22px] text-text-secondary">{label}</div>
			{detail && <p className="mx-auto mt-2 mb-0 max-w-[420px] text-xs leading-5 text-muted-foreground">{detail}</p>}
			{children && <div className="mt-6 flex flex-wrap justify-center gap-2">{children}</div>}
		</div>
	)
}
