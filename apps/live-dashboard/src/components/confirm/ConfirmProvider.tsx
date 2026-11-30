import { useCallback, useRef, useState, type ReactNode } from "react"
import { tr } from "../../api/client"
import { Button } from "../ui/button"
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "../ui/alert-dialog"

import { ConfirmContext, type Confirm, type ConfirmOptions } from "./useConfirm"

export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [options, setOptions] = useState<ConfirmOptions | null>(null)
  const resolver = useRef<((accepted: boolean) => void) | null>(null)
  const confirm = useCallback<Confirm>((next) => new Promise((resolve) => {
    resolver.current?.(false)
    resolver.current = resolve
    setOptions(next)
  }), [])
  const finish = (accepted: boolean) => {
    resolver.current?.(accepted)
    resolver.current = null
    setOptions(null)
  }

  return <ConfirmContext.Provider value={confirm}>{children}<AlertDialog open={options != null} onOpenChange={(open) => { if (!open) finish(false) }}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{options?.title}</AlertDialogTitle>{options?.description && <AlertDialogDescription className="whitespace-pre-line break-words">{options.description}</AlertDialogDescription>}</AlertDialogHeader>{options?.facts?.length ? <dl className="confirm-facts grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm" aria-label={tr("confirmations.factsTitle")}>{options.facts.map((fact) => <div key={fact.label} className="contents"><dt className="text-muted-foreground">{fact.label}</dt><dd className="break-words">{fact.value}</dd></div>)}</dl> : null}{options?.warnings?.length ? <ul role="alert" className="grid gap-1 text-sm text-warning">{options.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul> : null}<AlertDialogFooter><AlertDialogCancel asChild><Button variant="outline" onClick={() => finish(false)}>{tr("common.cancel")}</Button></AlertDialogCancel><AlertDialogAction asChild><Button variant={options?.destructive ? "destructive" : "default"} onClick={() => finish(true)}>{options?.confirmLabel ?? tr("common.confirm")}</Button></AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog></ConfirmContext.Provider>
}
