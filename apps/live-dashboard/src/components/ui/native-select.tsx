import * as React from "react"
import { CaretIcon } from "@/components/icons"
import { cn } from "@/lib/utils"

function NativeSelect({ className, children, ...props }: React.ComponentProps<"select">) { return <div data-slot="native-select-wrapper" className="relative"><select data-slot="native-select" className={cn("min-h-10 w-full appearance-none truncate rounded-[9px] border border-input bg-surface-input px-3 pr-9 text-sm leading-[22px] text-foreground hover:border-border-strong focus-visible:border-ring focus-visible:outline-none disabled:pointer-events-none disabled:opacity-40", className)} {...props}>{children}</select><CaretIcon size={12} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-muted-foreground" /></div> }
const NativeSelectOption = (props: React.ComponentProps<"option">) => <option data-slot="native-select-option" {...props} />
export { NativeSelect, NativeSelectOption }
