import { CaretIcon } from "@/components/icons"
import { cn } from "@/lib/utils"
import {
	DropdownMenu,
	DropdownMenuContent,
	DropdownMenuRadioGroup,
	DropdownMenuRadioItem,
	DropdownMenuTrigger,
} from "./dropdown-menu"

const showChecked = (menu: HTMLDivElement | null) => {
	menu?.querySelector('[data-state="checked"]')?.scrollIntoView?.({ block: "nearest" })
}

export type SelectOption<Value extends string> = {
	value: Value
	label: string
	/** Shown but not choosable; ``hint`` says why. */
	disabled?: boolean
	hint?: string
}

export function Select<Value extends string>({
	ariaLabel,
	value,
	options,
	onValueChange,
	disabled = false,
	onOpenChange,
	className,
	contentClassName,
}: {
	ariaLabel: string
	value: Value
	options: SelectOption<Value>[]
	onValueChange: (value: Value) => void
	disabled?: boolean
	onOpenChange?: (open: boolean) => void
	className?: string
	contentClassName?: string
}) {
	const selected = options.find((option) => option.value === value)

	return (
		<DropdownMenu onOpenChange={onOpenChange}>
			<DropdownMenuTrigger asChild>
				<button
					type="button"
					aria-label={ariaLabel}
					disabled={disabled}
					className={cn("ui-select-trigger", className)}
				>
					<span>{selected?.label ?? value}</span>
					<CaretIcon size={12} />
				</button>
			</DropdownMenuTrigger>
			<DropdownMenuContent align="start" ref={showChecked} className={cn("ui-select-content", contentClassName)}>
				<DropdownMenuRadioGroup value={value} onValueChange={(next) => onValueChange(next as Value)}>
					{options.map((option) => (
						<DropdownMenuRadioItem value={option.value} key={option.value} disabled={option.disabled}>
							{option.hint ? (
								<span className="ui-select-option">
									{option.label}
									<small>{option.hint}</small>
								</span>
							) : (
								option.label
							)}
						</DropdownMenuRadioItem>
					))}
				</DropdownMenuRadioGroup>
			</DropdownMenuContent>
		</DropdownMenu>
	)
}
