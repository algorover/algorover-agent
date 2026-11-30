import * as React from "react"
import * as AlertDialogPrimitive from "@radix-ui/react-alert-dialog"
import { cn } from "@/lib/utils"

const AlertDialog = AlertDialogPrimitive.Root
const AlertDialogTrigger = AlertDialogPrimitive.Trigger
const AlertDialogPortal = AlertDialogPrimitive.Portal
const AlertDialogOverlay = ({ className, ...props }: React.ComponentProps<typeof AlertDialogPrimitive.Overlay>) => (
	<AlertDialogPrimitive.Overlay
		className={cn("fixed inset-0 z-[1700] bg-[var(--backdrop)]", className)}
		{...props}
	/>
)
const AlertDialogContent = ({ className, ...props }: React.ComponentProps<typeof AlertDialogPrimitive.Content>) => (
	<AlertDialogPortal>
		<AlertDialogOverlay />
		<AlertDialogPrimitive.Content
			className={cn(
				"fixed left-1/2 top-1/2 z-[1900] grid max-h-[calc(100dvh-32px)] w-[calc(100%-2rem)] max-w-[640px] -translate-x-1/2 -translate-y-1/2 gap-4 overflow-y-auto rounded-[20px] border border-border bg-card p-6 text-card-foreground shadow-[var(--dialog-shadow)]",
				className,
			)}
			{...props}
		/>
	</AlertDialogPortal>
)
const AlertDialogHeader = ({ className, ...props }: React.ComponentProps<"div">) => (
	<div className={cn("flex flex-col gap-2 text-left", className)} {...props} />
)
const AlertDialogFooter = ({ className, ...props }: React.ComponentProps<"div">) => (
	<div className={cn("flex flex-col-reverse gap-2 pt-2 sm:flex-row sm:flex-wrap sm:justify-end", className)} {...props} />
)
const AlertDialogTitle = ({ className, ...props }: React.ComponentProps<typeof AlertDialogPrimitive.Title>) => (
	<AlertDialogPrimitive.Title className={cn("text-2xl leading-8 font-bold", className)} {...props} />
)
const AlertDialogDescription = ({
	className,
	...props
}: React.ComponentProps<typeof AlertDialogPrimitive.Description>) => (
	<AlertDialogPrimitive.Description className={cn("text-sm leading-[22px] text-muted-foreground", className)} {...props} />
)
const AlertDialogAction = AlertDialogPrimitive.Action
const AlertDialogCancel = AlertDialogPrimitive.Cancel
export {
	AlertDialog,
	AlertDialogTrigger,
	AlertDialogContent,
	AlertDialogHeader,
	AlertDialogFooter,
	AlertDialogTitle,
	AlertDialogDescription,
	AlertDialogAction,
	AlertDialogCancel,
}
