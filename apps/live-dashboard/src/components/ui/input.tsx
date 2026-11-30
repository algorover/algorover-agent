import * as React from "react"
import { cn } from "@/lib/utils"

function Input({ className, type, ...props }: React.ComponentProps<"input">) { return <input type={type} data-slot="input" className={cn("min-h-10 w-full min-w-0 rounded-[9px] border border-input bg-surface-input px-3 py-2 text-sm leading-[22px] text-foreground transition-colors placeholder:text-muted-foreground hover:border-border-strong focus-visible:border-ring focus-visible:outline-none aria-invalid:border-negative read-only:text-text-secondary disabled:pointer-events-none disabled:opacity-40", className)} {...props} /> }
export { Input }
