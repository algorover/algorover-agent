import { createContext, useContext } from "react"

type ToastVariant = "default" | "destructive"
export type ToastInput = {
	title?: string
	description: string
	variant?: ToastVariant
	durationMs?: number
}
export type ToastMessage = {
	id: number
	title?: string
	description: string
	variant: ToastVariant
	durationMs: number
}
export type ToastContextValue = { toast: (message: ToastInput) => number; dismissToast: (id: number) => void }

export const ToastContext = createContext<ToastContextValue | null>(null)

export function useToast() {
	const context = useContext(ToastContext)
	if (!context) throw new Error("useToast must be used within ToastProvider")
	return context
}
