import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "@/lib/utils"

const badgeVariants = cva("inline-flex w-fit items-center gap-1 whitespace-nowrap rounded-[4px] border border-transparent bg-tag px-2 py-0.5 text-xs leading-5 font-medium", { variants: { variant: { default: "text-brand-text", secondary: "text-tag-text", pill: "rounded-full border-0 bg-hover px-2.5 py-0 leading-6 font-normal text-text-secondary", destructive: "text-negative", outline: "border-border bg-transparent text-text-secondary" } }, defaultVariants: { variant: "default" } })
function Badge({ className, variant, ...props }: React.ComponentProps<"span"> & VariantProps<typeof badgeVariants>) { return <span data-slot="badge" className={cn(badgeVariants({ variant }), className)} {...props} /> }
export { Badge }
