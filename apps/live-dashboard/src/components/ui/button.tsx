import * as React from "react"
import { Slot } from "@radix-ui/react-slot"
import { cva, type VariantProps } from "class-variance-authority"

import { cn } from "@/lib/utils"

const buttonVariants = cva(
  "inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-[6px] border border-transparent text-sm leading-5 font-medium transition-colors disabled:pointer-events-none disabled:opacity-40 aria-invalid:border-negative [&_svg]:pointer-events-none [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "border-[var(--brand)] bg-[var(--brand)] text-[var(--brand-ink)] hover:border-[var(--brand-hover)] hover:bg-[var(--brand-hover)] active:bg-[var(--brand-active)]",
        destructive: "border-[var(--danger)] bg-[var(--danger)] text-[var(--danger-ink)] hover:border-[var(--danger-strong)] hover:bg-[var(--danger-strong)]",
        outline: "border-input bg-surface-input text-foreground hover:border-border-strong hover:bg-hover",
        secondary: "border-input bg-surface-input text-foreground hover:border-border-strong hover:bg-hover",
        ghost: "text-text-secondary hover:bg-hover hover:text-foreground",
        link: "border-0 px-0 font-normal text-text-secondary underline-offset-4 hover:text-brand-text hover:underline",
      },
      size: {
        default: "h-8 px-3",
        sm: "h-7 px-2",
        lg: "h-10 px-4",
        icon: "size-8",
      },
    },
    defaultVariants: { variant: "default", size: "default" },
  },
)

function Button({ className, variant, size, asChild = false, ...props }: React.ComponentProps<"button"> & VariantProps<typeof buttonVariants> & { asChild?: boolean }) {
  const Comp = asChild ? Slot : "button"
  return <Comp data-slot="button" className={cn(buttonVariants({ variant, size, className }))} {...props} />
}

export { Button }
