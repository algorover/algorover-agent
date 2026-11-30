import type { ReactNode, SVGProps } from "react"
import { cn } from "@/lib/utils"

// Glyphs from the AlgoRover visual system (assets/icons/ui/*.svg). Paths and viewBoxes are the originals;
// color follows currentColor. Icons without an original here keep lucide-react at the shared 1.6 stroke.

type IconProps = Omit<SVGProps<SVGSVGElement>, "children"> & { size?: number | string }

function StrokeSvg({ size = 16, children, ...props }: IconProps & { children: ReactNode }) {
	return (
		<svg
			xmlns="http://www.w3.org/2000/svg"
			width={size}
			height={size}
			viewBox="0 0 24 24"
			fill="none"
			stroke="currentColor"
			strokeWidth={1.6}
			strokeLinecap="round"
			strokeLinejoin="round"
			aria-hidden="true"
			focusable="false"
			{...props}
		>
			{children}
		</svg>
	)
}

function FillSvg({ size = 16, d, ...props }: IconProps & { d: string }) {
	return (
		<svg
			xmlns="http://www.w3.org/2000/svg"
			width={size}
			height={size}
			viewBox="0 0 1024 1024"
			fill="currentColor"
			aria-hidden="true"
			focusable="false"
			{...props}
		>
			<path d={d} />
		</svg>
	)
}

export function MarketplaceIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<rect x="3" y="3" width="7" height="7" rx="1" />
			<rect x="14" y="3" width="7" height="7" rx="1" />
			<rect x="3" y="14" width="7" height="7" rx="1" />
			<rect x="14" y="14" width="7" height="7" rx="1" />
		</StrokeSvg>
	)
}

export function StrategiesIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M4 5h16v15H4zM8 2v6m8-6v6M8 12h8m-8 4h5" />
		</StrokeSvg>
	)
}

export function EditIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="m16 3 5 5-12 12-6 1 1-6ZM13 6l5 5" />
		</StrokeSvg>
	)
}

export function MonitorIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M2 12h4l3-8 6 16 3-8h4" />
		</StrokeSvg>
	)
}

export function AccountLinkIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M10 13a5 5 0 0 0 7.1 0l3-3a5 5 0 0 0-7.1-7.1l-1.7 1.7" />
			<path d="M14 11a5 5 0 0 0-7.1 0l-3 3a5 5 0 0 0 7.1 7.1l1.7-1.7" />
		</StrokeSvg>
	)
}

export function AccountIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<circle cx="12" cy="8" r="4" />
			<path d="M4 22v-3a8 8 0 0 1 16 0v3" />
		</StrokeSvg>
	)
}

export function MenuIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M4 6h16M4 12h16M4 18h16" />
		</StrokeSvg>
	)
}

export function RefreshIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M20 7a9 9 0 1 0 1 9M20 2v6h-6" />
		</StrokeSvg>
	)
}

export function LogoutIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M9 3H4v18h5m7-14 5 5-5 5m-6-5h11" />
		</StrokeSvg>
	)
}

export function LanguageIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M3 5h12M9 3v2m4 0c-1 7-6 11-10 12m2-10c1 4 4 7 8 9m1 5 4-11 4 11m-7-3h6" />
		</StrokeSvg>
	)
}

export function CopyIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<rect x="8" y="8" width="12" height="12" rx="2" />
			<path d="M16 8V4H4v12h4" />
		</StrokeSvg>
	)
}

export function SettingsIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="M4 7h16M4 17h16" />
			<circle cx="9" cy="7" r="3" />
			<circle cx="15" cy="17" r="3" />
		</StrokeSvg>
	)
}

export function ChevronRightIcon(props: IconProps) {
	return (
		<StrokeSvg {...props}>
			<path d="m8 4 8 8-8 8" />
		</StrokeSvg>
	)
}

export function SearchIcon(props: IconProps) {
	return (
		<FillSvg
			{...props}
			d="M694.857143 475.428571q0-105.691429-75.117714-180.882286t-180.882286-75.117714-180.882286 75.117714-75.117714 180.882286 75.117714 180.882286 180.882286 75.117714 180.882286-75.117714 75.117714-180.882286zM987.428571 950.857143q0 29.696-21.723429 51.419429t-51.419429 21.723429q-30.866286 0-51.419429-21.723429l-196.022857-195.437714q-102.253714 70.875429-227.986286 70.875429-81.700571 0-156.306286-31.744t-128.585143-85.723429-85.723429-128.585143-31.744-156.306286 31.744-156.306286 85.723429-128.585143 128.585143-85.723429 156.306286-31.744 156.306286 31.744 128.585143 85.723429 85.723429 128.585143 31.744 156.306286q0 125.732571-70.875429 227.986286l196.022857 196.022857q21.138286 21.138286 21.138286 51.419429z"
		/>
	)
}

export function CaretIcon(props: IconProps) {
	return (
		<FillSvg
			{...props}
			d="M996.15907247 328.14500484L563.28904348 801.50013527a68.12063536 68.12063536 0 0 1-51.17031884 23.15130434c-19.58956521 0-38.22933334-8.42944927-51.17031885-23.15130434L28.07837681 328.14500484c-21.13298551-22.32023188-27.66284058-54.85078261-16.74017391-83.58214494s37.27953623-48.79582609 67.91049275-51.52649274h865.38388406c30.74968117 2.61194203 57.22527536 22.55768116 68.14794203 51.4077681 11.0413913 28.85008696 4.51153623 61.26191304-16.62144927 83.70086958z"
		/>
	)
}

export function RequiredMark({ className }: { className?: string }) {
	return (
		<span
			className={cn("inline-grid h-3.5 w-2 shrink-0 place-items-center text-negative", className)}
			aria-hidden="true"
		>
			<svg
				xmlns="http://www.w3.org/2000/svg"
				width="8"
				height="8"
				viewBox="0 0 8 8"
				fill="none"
				stroke="currentColor"
				strokeWidth={1.2}
				strokeLinecap="round"
				focusable="false"
			>
				<path d="M4 0.8v6.4M1.2 2.4l5.6 3.2M1.2 5.6l5.6-3.2" />
			</svg>
		</span>
	)
}

function BrandSvg({ size = 16, d, ...props }: IconProps & { d: string }) {
	return (
		<svg xmlns="http://www.w3.org/2000/svg" width={size} height={size} viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false" {...props}>
			<path d={d} />
		</svg>
	)
}

export function TelegramIcon(props: IconProps) {
	return (
		<BrandSvg
			{...props}
			d="M11.944 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.056 0zm4.962 7.224c.1-.002.321.023.465.14a.506.506 0 0 1 .171.325c.016.093.036.306.02.472-.18 1.898-.962 6.502-1.36 8.627-.168.9-.499 1.201-.82 1.23-.696.065-1.225-.46-1.9-.902-1.056-.693-1.653-1.124-2.678-1.8-1.185-.78-.417-1.21.258-1.91.177-.184 3.247-2.977 3.307-3.23.007-.032.014-.15-.056-.212s-.174-.041-.249-.024c-.106.024-1.793 1.14-5.061 3.345-.48.33-.913.49-1.302.48-.428-.008-1.252-.241-1.865-.44-.752-.245-1.349-.374-1.297-.789.027-.216.325-.437.893-.663 3.498-1.524 5.83-2.529 6.998-3.014 3.332-1.386 4.025-1.627 4.476-1.635z"
		/>
	)
}

export function DiscordIcon(props: IconProps) {
	return (
		<BrandSvg
			{...props}
			d="M20.317 4.37a19.791 19.791 0 0 0-4.885-1.515.074.074 0 0 0-.079.037c-.21.375-.444.865-.608 1.25a18.27 18.27 0 0 0-5.487 0 12.64 12.64 0 0 0-.617-1.25.077.077 0 0 0-.079-.037A19.736 19.736 0 0 0 3.677 4.37a.07.07 0 0 0-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 0 0 .031.057 19.9 19.9 0 0 0 5.993 3.03.078.078 0 0 0 .084-.028c.462-.63.874-1.295 1.226-1.994a.076.076 0 0 0-.041-.106 13.107 13.107 0 0 1-1.872-.892.077.077 0 0 1-.008-.128c.126-.094.252-.192.372-.291a.074.074 0 0 1 .077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 0 1 .078.01c.12.098.246.198.373.292a.077.077 0 0 1-.006.127 12.299 12.299 0 0 1-1.873.892.077.077 0 0 0-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 0 0 .084.028 19.839 19.839 0 0 0 6.002-3.03.077.077 0 0 0 .032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 0 0-.031-.03zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"
		/>
	)
}
