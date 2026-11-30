import * as React from "react"
import { cn } from "@/lib/utils"

const Field = ({ className, ...props }: React.ComponentProps<"div">) => <div data-slot="field" className={cn("grid gap-2", className)} {...props} />
const FieldLabel = ({ className, ...props }: React.ComponentProps<"label">) => <label data-slot="field-label" className={cn("inline-flex items-center gap-0.5 text-sm leading-[22px] font-normal text-text-secondary", className)} {...props} />
const FieldDescription = ({ className, ...props }: React.ComponentProps<"p">) => <p data-slot="field-description" className={cn("text-xs leading-5 text-muted-foreground", className)} {...props} />
const FieldError = ({ className, ...props }: React.ComponentProps<"p">) => <p data-slot="field-error" className={cn("text-xs leading-5 text-negative", className)} {...props} />
export { Field, FieldLabel, FieldDescription, FieldError }
