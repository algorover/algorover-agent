import * as React from "react"
import * as TooltipPrimitive from "@radix-ui/react-tooltip"
import { cn } from "@/lib/utils"

const TooltipProvider = TooltipPrimitive.Provider
const Tooltip = TooltipPrimitive.Root
const TooltipTrigger = TooltipPrimitive.Trigger
const TooltipContent = ({ className, sideOffset = 4, ...props }: React.ComponentProps<typeof TooltipPrimitive.Content>) => <TooltipPrimitive.Portal><TooltipPrimitive.Content sideOffset={sideOffset} data-slot="tooltip-content" className={cn("z-[2400] max-w-[min(420px,calc(100vw-16px))] rounded-[6px] border border-menu-border bg-menu px-3 py-2 text-sm leading-[22px] text-foreground shadow-[var(--overlay-shadow)] [overflow-wrap:anywhere]", className)} {...props} /></TooltipPrimitive.Portal>
export { Tooltip, TooltipTrigger, TooltipContent, TooltipProvider }
