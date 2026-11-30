import * as React from "react"
import { cn } from "@/lib/utils"

const Table = ({ className, ...props }: React.ComponentProps<"table">) => <div data-slot="table-container" className="relative w-full overflow-x-auto"><table data-slot="table" className={cn("w-full caption-bottom text-sm leading-[22px]", className)} {...props} /></div>
const TableHeader = ({ className, ...props }: React.ComponentProps<"thead">) => <thead data-slot="table-header" className={cn("[&_tr]:border-b [&_tr]:hover:bg-transparent", className)} {...props} />
const TableBody = ({ className, ...props }: React.ComponentProps<"tbody">) => <tbody data-slot="table-body" className={cn("[&_tr:last-child]:border-0", className)} {...props} />
const TableRow = ({ className, ...props }: React.ComponentProps<"tr">) => <tr data-slot="table-row" className={cn("border-b transition-colors hover:bg-hover data-[state=selected]:bg-selected", className)} {...props} />
const TableHead = ({ className, ...props }: React.ComponentProps<"th">) => <th data-slot="table-head" className={cn("h-10 px-2 text-left align-middle text-xs leading-5 font-normal text-muted-foreground", className)} {...props} />
const TableCell = ({ className, ...props }: React.ComponentProps<"td">) => <td data-slot="table-cell" className={cn("p-2 align-middle", className)} {...props} />
export { Table, TableHeader, TableBody, TableRow, TableHead, TableCell }
