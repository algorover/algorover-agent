import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "@/lib/utils"

const alertVariants = cva(
	"relative grid w-full grid-cols-[0_1fr] gap-y-0.5 rounded-lg border px-4 py-3 text-sm leading-[22px] has-[>svg]:grid-cols-[calc(var(--spacing)*4)_1fr] has-[>svg]:gap-x-3 [&>svg]:mt-[3px]",
	{
		variants: {
			variant: {
				default: "border-border bg-surface-input text-text-secondary",
				destructive:
					"border-[var(--danger-strong)] bg-[var(--danger)] text-[var(--danger-ink)] [&>svg]:text-current [&_[data-slot=alert-description]]:text-[var(--danger-ink)]",
				warning:
					"border-[var(--warning-border)] bg-[var(--warning-soft)] text-foreground [&>svg]:text-warning [&_[data-slot=alert-description]]:text-text-secondary",
				success:
					"border-[var(--brand-border)] bg-[var(--brand-faint)] text-foreground [&>svg]:text-brand-text [&_[data-slot=alert-description]]:text-text-secondary",
			},
		},
		defaultVariants: { variant: "default" },
	},
)
const Alert = ({ className, variant, ...props }: React.ComponentProps<"div"> & VariantProps<typeof alertVariants>) => (
	<div role="alert" data-slot="alert" className={cn(alertVariants({ variant }), className)} {...props} />
)
const AlertTitle = ({ className, ...props }: React.ComponentProps<"div">) => (
	<div data-slot="alert-title" className={cn("col-start-2 font-semibold text-foreground", className)} {...props} />
)
const AlertDescription = ({ className, ...props }: React.ComponentProps<"div">) => (
	<div
		data-slot="alert-description"
		className={cn("col-start-2 text-sm text-muted-foreground", className)}
		{...props}
	/>
)
export { Alert, AlertTitle, AlertDescription }
