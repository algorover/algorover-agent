import * as React from "react"
import * as DialogPrimitive from "@radix-ui/react-dialog"
import { X } from "lucide-react"
import { cn } from "@/lib/utils"

const Dialog = DialogPrimitive.Root
const DialogTrigger = DialogPrimitive.Trigger
const DialogClose = DialogPrimitive.Close
const DialogPortal = DialogPrimitive.Portal
const DialogOverlay = ({ className, ...props }: React.ComponentProps<typeof DialogPrimitive.Overlay>) => <DialogPrimitive.Overlay data-slot="dialog-overlay" className={cn("fixed inset-0 z-[1700] bg-[var(--backdrop)] data-[state=open]:animate-in data-[state=closed]:animate-out", className)} {...props} />
const DialogContent = ({ className, children, showCloseButton = true, ...props }: React.ComponentProps<typeof DialogPrimitive.Content> & { showCloseButton?: boolean }) => <DialogPortal><DialogOverlay /><DialogPrimitive.Content data-slot="dialog-content" className={cn("fixed left-1/2 top-1/2 z-[1900] grid max-h-[calc(100dvh-32px)] w-[calc(100%-2rem)] max-w-[640px] -translate-x-1/2 -translate-y-1/2 gap-4 overflow-y-auto rounded-[20px] border border-border bg-card p-6 text-card-foreground shadow-[var(--dialog-shadow)]", className)} {...props}>{children}{showCloseButton && <DialogPrimitive.Close className="absolute right-4 top-4 grid size-7 place-items-center rounded-[6px] text-text-secondary hover:bg-hover hover:text-foreground"><X className="size-4" /><span className="sr-only">Close</span></DialogPrimitive.Close>}</DialogPrimitive.Content></DialogPortal>
const DialogHeader = ({ className, ...props }: React.ComponentProps<"div">) => <div data-slot="dialog-header" className={cn("flex flex-col gap-2 text-left", className)} {...props} />
const DialogFooter = ({ className, ...props }: React.ComponentProps<"div">) => <div data-slot="dialog-footer" className={cn("flex flex-col-reverse gap-2 pt-2 sm:flex-row sm:flex-wrap sm:justify-end", className)} {...props} />
const DialogTitle = ({ className, ...props }: React.ComponentProps<typeof DialogPrimitive.Title>) => <DialogPrimitive.Title data-slot="dialog-title" className={cn("pr-8 text-2xl leading-8 font-bold", className)} {...props} />
const DialogDescription = ({ className, ...props }: React.ComponentProps<typeof DialogPrimitive.Description>) => <DialogPrimitive.Description data-slot="dialog-description" className={cn("text-sm leading-[22px] text-muted-foreground", className)} {...props} />
export { Dialog, DialogTrigger, DialogClose, DialogContent, DialogHeader, DialogFooter, DialogTitle, DialogDescription }
