import { ArrowUpDown } from "lucide-react"
import { cn } from "../lib/utils"
import { CaretIcon } from "./icons"
import { Button } from "./ui/button"
import { DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "./ui/dropdown-menu"

export type FilterMenuOption<Value extends string> = { value: Value; label: string }

export function FilterMenu<Value extends string>({ ariaLabel, value, options, onValueChange, className, showSortIcon = true }: { ariaLabel: string; value: Value; options: FilterMenuOption<Value>[]; onValueChange: (value: Value) => void; className?: string; showSortIcon?: boolean }) {
  const selected = options.find((option) => option.value === value)
  return <DropdownMenu><DropdownMenuTrigger asChild><Button type="button" variant="outline" aria-label={ariaLabel} className={cn("min-w-48 justify-between px-3 text-xs font-medium text-foreground shadow-none", className)}><span className="flex min-w-0 items-center gap-2">{showSortIcon && <ArrowUpDown className="size-3.5 text-muted-foreground" />}<span className="truncate">{selected?.label}</span></span><CaretIcon size={12} className="text-muted-foreground" /></Button></DropdownMenuTrigger><DropdownMenuContent align="start" className="w-[var(--radix-dropdown-menu-trigger-width)] min-w-48 rounded-lg p-1.5"><DropdownMenuRadioGroup value={value} onValueChange={(next) => onValueChange(next as Value)}>{options.map((option) => <DropdownMenuRadioItem className="rounded-md py-2 pl-8 pr-3 text-xs" value={option.value} key={option.value}>{option.label}</DropdownMenuRadioItem>)}</DropdownMenuRadioGroup></DropdownMenuContent></DropdownMenu>
}
