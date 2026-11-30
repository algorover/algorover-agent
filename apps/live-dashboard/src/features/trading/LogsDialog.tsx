import { useEffect, useRef, useState } from "react"
import { tr } from "../../api/client"
import { callOperation } from "../../api/operations"
import { Button } from "../../components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "../../components/ui/dialog"
import { time } from "../../model/format"

type LogLine = { ts: string; level: string; source: "engine" | "node"; text: string }

/** How often the open log view refreshes. */
const LOG_REFRESH_MS = 3000

export function LogsDialog({ open, onClose, venue, mode, instanceId, name }: {
	open: boolean; onClose: () => void; venue: string; mode: string; instanceId?: string; name: string
}) {
	const [selectedScope, setScope] = useState<"instance" | "all">("instance")
	const scope = instanceId ? selectedScope : "all"
	const [lines, setLines] = useState<LogLine[] | null>(null)
	const [failed, setFailed] = useState(false)
	const list = useRef<HTMLDivElement>(null)
	const following = useRef(true)

	useEffect(() => {
		if (!open) return
		let cancelled = false
		const load = () => callOperation<{ lines: LogLine[] }>("trading.logs.get",
			{ venue, mode, lines: 300, ...(scope === "instance" ? { instance_id: instanceId } : {}) })
			.then((value) => { if (!cancelled) { setLines(value.lines); setFailed(false) } })
			.catch(() => { if (!cancelled) setFailed(true) })
		void load()
		const timer = window.setInterval(() => { if (document.visibilityState !== "hidden") void load() }, LOG_REFRESH_MS)
		return () => { cancelled = true; window.clearInterval(timer) }
	}, [open, scope, venue, mode, instanceId])

	// Stay at the newest line unless the user scrolled up to read.
	useEffect(() => {
		const element = list.current
		if (element && following.current) element.scrollTop = element.scrollHeight
	}, [lines])

	return <Dialog open={open} onOpenChange={(value) => { if (!value) onClose() }}>
		<DialogContent className="max-w-4xl gap-4">
			<DialogHeader>
				<DialogTitle>{tr("trading.logs.title", { name })}</DialogTitle>
				<DialogDescription>{tr("trading.logs.hint")}</DialogDescription>
			</DialogHeader>
			{instanceId && <div className="flex flex-wrap gap-2" role="group" aria-label={tr("trading.logs.scope")}>
				<Button size="sm" variant={scope === "instance" ? "default" : "outline"} onClick={() => { setScope("instance"); setLines(null) }}>
					{tr("trading.logs.instance")}</Button>
				<Button size="sm" variant={scope === "all" ? "default" : "outline"} onClick={() => { setScope("all"); setLines(null) }}>
					{tr("trading.logs.all")}</Button>
			</div>}
			<p className="m-0 text-xs text-muted-foreground">{tr(scope === "instance" ? "trading.logs.instanceScope" : "trading.logs.allScope")}</p>
			<div ref={list} role="log" aria-label={tr("trading.logs.title", { name })}
				className="h-[420px] overflow-auto rounded-[8px] border border-border bg-[var(--sidebar)] p-3 font-mono text-xs leading-5 text-text-secondary"
				onScroll={(event) => {
					const element = event.currentTarget
					following.current = element.scrollHeight - element.scrollTop - element.clientHeight < 24
				}}>
				{failed && <p className="text-negative">{tr("trading.logs.failed")}</p>}
				{lines === null && !failed && <p className="text-muted-foreground">{tr("common.loading")}</p>}
				{lines?.length === 0 && <p className="text-muted-foreground">{tr(scope === "instance" ? "trading.logs.instanceEmpty" : "trading.logs.empty")}</p>}
				{lines?.map((line, index) => <div key={`${line.ts}:${index}`} className="whitespace-pre-wrap break-words">
					<span className="text-text-disabled">{time(line.ts)} </span>
					<span className={line.level.startsWith("ERR") ? "text-negative" : line.level.startsWith("WARN") ? "text-warning" : "text-text-secondary"}>
						{line.level.padEnd(5)} </span>
					{line.text}
				</div>)}
			</div>
		</DialogContent>
	</Dialog>
}
