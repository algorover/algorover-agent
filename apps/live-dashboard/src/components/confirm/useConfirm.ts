import { createContext, useContext } from "react"

/** ``facts`` list what is confirmed (label, value); ``warnings`` are lines the user must read before confirming. */
export type ConfirmOptions = { title: string; description?: string; confirmLabel?: string; destructive?: boolean
  facts?: Array<{ label: string; value: string }>; warnings?: string[] }
export type Confirm = (options: ConfirmOptions) => Promise<boolean>
export const ConfirmContext = createContext<Confirm | null>(null)

export function useConfirm() {
  const confirm = useContext(ConfirmContext)
  if (!confirm) throw new Error("useConfirm must be used within ConfirmProvider")
  return confirm
}
