import { useState } from "react"
import { ChevronRight, LogIn } from "lucide-react"
import { tr } from "../api/client"
import { type Theme, setTheme, useTheme } from "../app/theme"
import { useLocale } from "../i18n/LocaleProvider"
import type { AccountUser } from "../model/types"
import { AccountIcon, DiscordIcon, LogoutIcon, RefreshIcon, TelegramIcon } from "./icons"
import { RailTip } from "./RailTip"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "./ui/dialog"
import {
	DropdownMenu,
	DropdownMenuContent,
	DropdownMenuItem,
	DropdownMenuRadioGroup,
	DropdownMenuRadioItem,
	DropdownMenuSegment,
	DropdownMenuSeparator,
	DropdownMenuSub,
	DropdownMenuSubContent,
	DropdownMenuSubTrigger,
	DropdownMenuTrigger,
} from "./ui/dropdown-menu"

function AccountAvatar({ user, signedIn, size }: { user: AccountUser | null; signedIn: boolean; size: number }) {
	const [failedUrl, setFailedUrl] = useState<string | null>(null)
	const url = signedIn ? user?.avatar_url : null
	const initial = Array.from((user?.display_name || user?.email || "").trim())[0]?.toLocaleUpperCase()
	const style = { width: size, height: size }
	if (url && failedUrl !== url)
		return <img className="account-avatar" style={style} src={url} alt="" onError={() => setFailedUrl(url)} />
	if (signedIn && initial)
		return (
			<span className="account-avatar" style={style}>
				{initial}
			</span>
		)
	return (
		<span className={`account-avatar${signedIn ? "" : " signed-out"}`} style={style}>
			<AccountIcon size={Math.round(size * 0.6)} />
		</span>
	)
}

const themes: Theme[] = ["light", "dark"]

export function AppearanceSetting() {
	const theme = useTheme()
	return (
		<div
			className="inline-flex gap-1 rounded-lg border border-border bg-surface-input p-1"
			role="group"
			aria-label={tr("theme.appearance")}
		>
			{themes.map((value) => (
				<button
					key={value}
					type="button"
					aria-pressed={theme === value}
					className="rounded-[6px] px-3.5 py-1.5 text-sm leading-5 font-medium text-muted-foreground hover:text-foreground aria-pressed:bg-selected aria-pressed:text-foreground"
					onClick={() => setTheme(value)}
				>
					{tr(`theme.${value}`)}
				</button>
			))}
		</div>
	)
}

/** Language names are shown in their own language. */
const languages = [
	{ locale: "en" as const, name: "English" },
	{ locale: "ko" as const, name: "한국어" },
	{ locale: "zh-CN" as const, name: "简体中文" },
	{ locale: "zh-TW" as const, name: "繁體中文" },
]

/** Official AlgoRover community links; brand names are not translated and the marks keep their brand color. */
const communities = [
	{ name: "Telegram", href: "https://t.me/+8g9d-oCgn0wyMDI0", Icon: TelegramIcon, color: "#26a5e4" },
	{ name: "Discord", href: "https://discord.gg/JrEGprD54", Icon: DiscordIcon, color: "#5865f2" },
]

const section = "rounded-[10px] bg-card p-1.5"
const row = "min-h-10 rounded-[6px] px-2.5 py-2 font-medium text-text-secondary"
const plainRow = "flex min-h-10 items-center justify-between gap-2.5 px-2.5 py-[5px] text-sm leading-5 font-medium text-text-secondary"

export function AccountMenu({
	signedIn,
	user,
	version,
	environment,
	collapsed,
	active,
	onOpenAccount,
	onSignIn,
	onSignOut,
}: {
	signedIn: boolean
	user: AccountUser | null
	/** The product version of the Runtime serving this page; empty when it does not say. */
	version: string
	/** Named only outside production, where it tells testers which Marketplace the page talks to. */
	environment: { label: string; origin?: string } | null
	collapsed: boolean
	/** The account center is the open page. */
	active: boolean
	onOpenAccount: () => void
	onSignIn: () => void
	onSignOut: () => void
}) {
	const theme = useTheme()
	const { resolvedLocale, applyLocale, applyAutomatic } = useLocale()
	const [versionOpen, setVersionOpen] = useState(false)
	const name = signedIn ? user?.display_name || user?.email || tr("account.title") : tr("account.signedOut")
	const email = signedIn && user?.display_name ? user.email : undefined
	const label = tr(signedIn ? "account.open" : "account.menu")
	const versionLabel = version ? `V${version}` : "—"
	const automatic = new URLSearchParams(window.location.search).get("lang") === "auto"
	const chooseLanguage = (value: string) => {
		if (value === "auto") void applyAutomatic()
		else void applyLocale(value as typeof resolvedLocale, "manual")
	}
	return (
		<>
			<DropdownMenu>
				<RailTip label={label} show={collapsed}>
					<DropdownMenuTrigger asChild>
						<button
							className={`account-trigger${active ? " active" : ""}`}
							aria-label={label}
							aria-current={active ? "page" : undefined}
						>
							<AccountAvatar user={user} signedIn={signedIn} size={24} />
							<span className="nav-text">{signedIn ? name : tr("auth.signIn")}</span>
						</button>
					</DropdownMenuTrigger>
				</RailTip>
				<DropdownMenuContent
					side="top"
					align="start"
					sideOffset={8}
					className="grid max-h-[var(--radix-dropdown-menu-content-available-height)] w-80 gap-2 rounded-[14px] p-2"
				>
					<div className={`${section} flex items-center gap-3 px-3 py-3.5`}>
						<AccountAvatar user={user} signedIn={signedIn} size={32} />
						<div className="grid min-w-0 gap-0.5">
							<b className="truncate text-sm leading-5 font-semibold">{name}</b>
							{email && <span className="truncate text-xs leading-[18px] text-muted-foreground">{email}</span>}
							{environment && (
								<span className="runtime" title={environment.origin}>
									<i />
									{environment.label}
								</span>
							)}
						</div>
					</div>
					<div className={section}>
						{signedIn ? (
							<DropdownMenuItem className={`${row} text-foreground`} onSelect={onOpenAccount}>
								<AccountIcon size={18} />
								{tr("account.center")}
							</DropdownMenuItem>
						) : (
							<DropdownMenuItem className={`${row} text-foreground`} onSelect={onSignIn}>
								<LogIn size={18} />
								{tr("auth.signIn")}
							</DropdownMenuItem>
						)}
					</div>
					<div className={section}>
						<div className={plainRow}>
							<span>{tr("theme.appearance")}</span>
							<DropdownMenuRadioGroup
								className="flex gap-0.5 rounded-lg border border-border bg-surface-input p-[3px]"
								aria-label={tr("theme.appearance")}
								value={theme}
								onValueChange={(value) => setTheme(value as Theme)}
							>
								{themes.map((value) => (
									// Choosing a theme keeps the menu open, so the change is seen where it was made.
									<DropdownMenuSegment key={value} value={value} onSelect={(event) => event.preventDefault()}>
										{tr(`theme.${value}`)}
									</DropdownMenuSegment>
								))}
							</DropdownMenuRadioGroup>
						</div>
						<DropdownMenuSub>
							<DropdownMenuSubTrigger className={row}>
								<span>{tr("language.label")}</span>
								<span className="ml-auto text-foreground">
									{languages.find((language) => language.locale === resolvedLocale)?.name}
								</span>
								<ChevronRight size={14} aria-hidden="true" />
							</DropdownMenuSubTrigger>
							<DropdownMenuSubContent>
								<DropdownMenuRadioGroup value={automatic ? "auto" : resolvedLocale} onValueChange={chooseLanguage}>
									<DropdownMenuRadioItem value="auto">{tr("common.automatic")}</DropdownMenuRadioItem>
									<DropdownMenuSeparator />
									{languages.map((language) => (
										<DropdownMenuRadioItem key={language.locale} value={language.locale}>
											{language.name}
										</DropdownMenuRadioItem>
									))}
								</DropdownMenuRadioGroup>
							</DropdownMenuSubContent>
						</DropdownMenuSub>
						<DropdownMenuItem className={row} onSelect={() => setVersionOpen(true)}>
							<span>{tr("update.check")}</span>
							<span className="ml-auto font-normal text-muted-foreground">{versionLabel}</span>
							<RefreshIcon size={16} />
						</DropdownMenuItem>
						<div className={plainRow}>
							<span>{tr("community.label")}</span>
							<div className="flex items-center gap-1">
								{communities.map(({ name: community, href, Icon, color }) => (
									<DropdownMenuItem key={community} asChild className="size-8 min-h-0 justify-center rounded-[6px] p-0">
										<a href={href} target="_blank" rel="noopener noreferrer" aria-label={community} style={{ color }}>
											<Icon size={20} />
										</a>
									</DropdownMenuItem>
								))}
							</div>
						</div>
					</div>
					{signedIn && (
						<div className={section}>
							<DropdownMenuItem className={`${row} text-negative focus:text-negative`} onSelect={onSignOut}>
								<LogoutIcon size={18} />
								{tr("auth.signOut")}
							</DropdownMenuItem>
						</div>
					)}
				</DropdownMenuContent>
			</DropdownMenu>
			<Dialog open={versionOpen} onOpenChange={setVersionOpen}>
				<DialogContent className="max-w-[440px]">
					<DialogHeader>
						<DialogTitle>{tr("update.title")}</DialogTitle>
						<DialogDescription>{tr("update.hint")}</DialogDescription>
					</DialogHeader>
					<dl className="m-0 flex items-center justify-between gap-4 rounded-[10px] bg-surface-input px-4 py-3 text-sm leading-[22px]">
						<dt className="text-muted-foreground">{tr("update.current")}</dt>
						<dd className="m-0 font-semibold">{versionLabel}</dd>
					</dl>
				</DialogContent>
			</Dialog>
		</>
	)
}
