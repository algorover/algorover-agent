import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { createPortal } from "react-dom"
import { X } from "lucide-react"

import { cn } from "@/lib/utils"
import { ToastContext, type ToastInput, type ToastMessage } from "./use-toast"

function ToastItem({ dismissLabel, toast, onDismiss }: { dismissLabel: string; toast: ToastMessage; onDismiss: (id: number) => void }) {
	useEffect(() => {
		const timer = window.setTimeout(() => onDismiss(toast.id), toast.durationMs)
		return () => window.clearTimeout(timer)
	}, [onDismiss, toast.durationMs, toast.id])

	return (
		<div
			aria-live={toast.variant === "destructive" ? "assertive" : "polite"}
			className={cn(
				"pointer-events-auto grid grid-cols-[minmax(0,1fr)_auto] items-start gap-3 rounded-[10px] border border-border-strong bg-selected px-4 py-3 text-xs leading-5 text-foreground shadow-[var(--overlay-shadow)] [overflow-wrap:anywhere]",
				toast.variant === "destructive" && "border-[var(--danger-strong)] bg-[var(--danger)] text-[var(--danger-ink)]",
			)}
			role="status"
		>
			<div className="grid gap-1">
				{toast.title && <b className="text-sm leading-[22px] font-semibold">{toast.title}</b>}
				<span className={cn("text-text-secondary", toast.variant === "destructive" && "text-[var(--danger-ink)]")}>{toast.description}</span>
			</div>
			<button className="grid size-6 place-items-center rounded-[4px] opacity-80 hover:bg-[color-mix(in_srgb,currentColor_12%,transparent)] hover:opacity-100" type="button" aria-label={dismissLabel} onClick={() => onDismiss(toast.id)}>
				<X className="size-4" />
			</button>
		</div>
	)
}

function ToastProvider({ children, dismissLabel = "Dismiss" }: { children: ReactNode; dismissLabel?: string }) {
	const [toasts, setToasts] = useState<ToastMessage[]>([])
	const [mounted, setMounted] = useState(false)
	const nextId = useRef(1)
	const dismissToast = useCallback((id: number) => setToasts((current) => current.filter((toast) => toast.id !== id)), [])
	useEffect(() => setMounted(true), [])
	const toast = useCallback((message: ToastInput) => {
		const id = nextId.current++
		setToasts((current) => [
			...current,
			{
				id,
				title: message.title,
				description: message.description,
				variant: message.variant ?? "default",
				durationMs: message.durationMs ?? 5000,
			},
		].slice(-3))
		return id
	}, [])
	const value = useMemo(() => ({ toast, dismissToast }), [dismissToast, toast])

	return (
		<ToastContext.Provider value={value}>
			{children}
			{mounted && createPortal(
				<div className="pointer-events-none fixed inset-x-0 top-4 z-[2300] mx-auto grid w-[min(calc(100%-2rem),42rem)] gap-2" data-slot="toast-viewport">
					{toasts.map((item) => <ToastItem dismissLabel={dismissLabel} key={item.id} toast={item} onDismiss={dismissToast} />)}
				</div>,
				document.body,
			)}
		</ToastContext.Provider>
	)
}

export { ToastProvider }
