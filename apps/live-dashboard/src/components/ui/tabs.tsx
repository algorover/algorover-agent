import * as React from "react"
import * as TabsPrimitive from "@radix-ui/react-tabs"
import { cn } from "@/lib/utils"

const Tabs = ({ className, ...props }: React.ComponentProps<typeof TabsPrimitive.Root>) => <TabsPrimitive.Root data-slot="tabs" className={cn("flex flex-col gap-2", className)} {...props} />
// Visual only: "line" is the page-level underline tab, "pill" a local grouping. Content and hierarchy stay with the caller.
const tabsListVariants = {
  line: "flex w-full items-end gap-0.5 overflow-x-auto border-b border-border text-muted-foreground",
  pill: "inline-flex w-fit flex-wrap items-center gap-2 rounded-full border border-border bg-surface-input p-1 text-muted-foreground",
}
const TabsList = ({ className, variant = "pill", ...props }: React.ComponentProps<typeof TabsPrimitive.List> & { variant?: keyof typeof tabsListVariants }) => <TabsPrimitive.List data-slot="tabs-list" data-variant={variant} className={cn("group/tabs", tabsListVariants[variant], className)} {...props} />
const TabsTrigger = ({ className, ...props }: React.ComponentProps<typeof TabsPrimitive.Trigger>) => <TabsPrimitive.Trigger data-slot="tabs-trigger" className={cn("inline-flex items-center justify-center gap-1.5 whitespace-nowrap border-0 bg-transparent text-muted-foreground transition-colors hover:text-foreground disabled:pointer-events-none disabled:opacity-40 data-[state=active]:text-foreground group-data-[variant=line]/tabs:min-h-12 group-data-[variant=line]/tabs:px-2 group-data-[variant=line]/tabs:py-3 group-data-[variant=line]/tabs:text-base group-data-[variant=line]/tabs:leading-6 group-data-[variant=line]/tabs:font-semibold group-data-[variant=line]/tabs:data-[state=active]:shadow-[inset_0_-2px_0_var(--text)] group-data-[variant=pill]/tabs:min-h-[30px] group-data-[variant=pill]/tabs:rounded-full group-data-[variant=pill]/tabs:px-3 group-data-[variant=pill]/tabs:py-1 group-data-[variant=pill]/tabs:text-sm group-data-[variant=pill]/tabs:leading-[22px] group-data-[variant=pill]/tabs:font-medium group-data-[variant=pill]/tabs:data-[state=active]:bg-selected", className)} {...props} />
const TabsContent = ({ className, ...props }: React.ComponentProps<typeof TabsPrimitive.Content>) => <TabsPrimitive.Content data-slot="tabs-content" className={cn("flex-1 outline-none", className)} {...props} />
export { Tabs, TabsList, TabsTrigger, TabsContent }
