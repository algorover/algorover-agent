import { type CSSProperties, type FocusEvent as ReactFocusEvent, type HTMLAttributes, type PointerEvent as ReactPointerEvent, type WheelEvent as ReactWheelEvent, useEffect, useLayoutEffect, useRef, useState } from "react"
import { tr } from "../../api/client"
import { Tooltip, TooltipContent, TooltipTrigger } from "../../components/ui/tooltip"
import { useLocale } from "../../i18n/LocaleProvider"
import { type Activity, localizedActivity } from "./useActivities"
import "./activities.scss"

/** How long one activity stays before the carousel moves to the next. */
export const ROTATE_MS = 6000
/** The grace between leaving the gift (or its card) and the card closing, so the pointer can cross the gap. */
const CLOSE_DELAY_MS = 150
const SWIPE_MIN_PX = 40
const WHEEL_IDLE_MS = 180

const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false

/** One activity: its text in the page language (English where a field is not translated), the dots and the link. */
function ActivityBody({ activities, index, onSelect }: { activities: Activity[]; index: number; onSelect: (index: number) => void }) {
	const { resolvedLocale } = useLocale()
	const activity = activities[index]
	const { title, description, url } = localizedActivity(activity, resolvedLocale)
	return (
		<>
			<div key={activity.id} className="activity-copy">
				<strong title={title}>{title}</strong>
				<Tooltip delayDuration={0}>
					<TooltipTrigger asChild><span tabIndex={0}>{description}</span></TooltipTrigger>
					<TooltipContent side="right">{description}</TooltipContent>
				</Tooltip>
			</div>
			<div className="activity-footer">
				{activities.length > 1 && (
					<div className="activity-dots" role="group" aria-label={tr("activities.label")}>
						{activities.map((item, position) => (
							<button
								key={item.id}
								type="button"
								aria-label={tr("activities.slide", { index: position + 1 })}
								aria-current={position === index}
								onClick={() => onSelect(position)}
							/>
						))}
					</div>
				)}
				<a className="activity-action" href={url} target="_blank" rel="noopener noreferrer">
					{tr("activities.view")}
					<span aria-hidden="true">↗</span>
				</a>
			</div>
		</>
	)
}

function useActivitySwipe(index: number, count: number, onSelect: (index: number) => void) {
	const start = useRef<{ pointerId: number; x: number; y: number } | null>(null)
	const wheel = useRef({ delta: 0, lastAt: 0, handled: false })
	return {
		onPointerDown(event: ReactPointerEvent<HTMLElement>) {
			if (event.button !== 0 || (event.target as Element).closest("a, button")) return
			start.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY }
			event.currentTarget.setPointerCapture?.(event.pointerId)
		},
		onPointerUp(event: ReactPointerEvent<HTMLElement>) {
			const from = start.current
			start.current = null
			if (!from || from.pointerId !== event.pointerId || count < 2) return
			const dx = event.clientX - from.x
			const dy = event.clientY - from.y
			if (Math.abs(dx) < SWIPE_MIN_PX || Math.abs(dx) <= Math.abs(dy)) return
			onSelect((index + (dx < 0 ? 1 : count - 1)) % count)
		},
		onPointerCancel() { start.current = null },
		onWheel(event: ReactWheelEvent<HTMLElement>) {
			if (count < 2 || event.ctrlKey) return
			const gesture = wheel.current
			const now = Date.now()
			// Trackpad momentum extends the same gesture until wheel events go quiet.
			if (now - gesture.lastAt >= WHEEL_IDLE_MS) {
				gesture.delta = 0
				gesture.handled = false
			}
			gesture.lastAt = now
			if (gesture.handled || Math.abs(event.deltaX) <= Math.abs(event.deltaY)) return
			if (Math.sign(gesture.delta) !== Math.sign(event.deltaX)) gesture.delta = 0
			gesture.delta += event.deltaX
			if (Math.abs(gesture.delta) < SWIPE_MIN_PX) return
			gesture.handled = true
			onSelect((index + (gesture.delta > 0 ? 1 : count - 1)) % count)
		},
	}
}

function ActivityGift({ activities, index, onSelect, onOpenChange, reading }: {
	activities: Activity[]
	index: number
	onSelect: (index: number) => void
	/** Told whether the card is showing, so the carousel only rotates while it is. */
	onOpenChange: (open: boolean) => void
	/** The card's own "being read" handlers: the same ones as on the expanded card. */
	reading: HTMLAttributes<HTMLElement>
}) {
	const swipe = useActivitySwipe(index, activities.length, onSelect)
	const [open, setOpen] = useState(false)
	useEffect(() => {
		onOpenChange(open)
		return () => onOpenChange(false)
	}, [open, onOpenChange])
	const [position, setPosition] = useState<CSSProperties>({ visibility: "hidden" })
	const root = useRef<HTMLDivElement>(null)
	const trigger = useRef<HTMLButtonElement>(null)
	const card = useRef<HTMLElement>(null)
	const closing = useRef(0)
	const dismissing = useRef(false)
	const hold = () => {
		window.clearTimeout(closing.current)
		setOpen(true)
	}
	const release = () => {
		window.clearTimeout(closing.current)
		closing.current = window.setTimeout(() => setOpen(false), CLOSE_DELAY_MS)
	}
	useEffect(() => () => window.clearTimeout(closing.current), [])
	// Beside the button with the bottom edges level, kept inside the window.
	useLayoutEffect(() => {
		if (!open || !trigger.current || !card.current) return
		const anchor = trigger.current.getBoundingClientRect()
		const { offsetWidth: width, offsetHeight: height } = card.current
		setPosition({
			left: Math.max(8, Math.min(anchor.right + 12, window.innerWidth - width - 8)),
			top: Math.max(8, Math.min(anchor.bottom - height, window.innerHeight - height - 8)),
		})
	}, [open, index])
	useEffect(() => {
		if (!open) return
		const close = () => setOpen(false)
		const outside = (event: PointerEvent) => {
			if (!root.current?.contains(event.target as Node)) close()
		}
		document.addEventListener("pointerdown", outside)
		window.addEventListener("resize", close)
		window.addEventListener("hashchange", close)
		return () => {
			document.removeEventListener("pointerdown", outside)
			window.removeEventListener("resize", close)
			window.removeEventListener("hashchange", close)
		}
	}, [open])
	return (
		<div
			ref={root}
			className="activity-gift"
			onPointerEnter={hold}
			onPointerLeave={release}
			onFocus={() => {
				if (!dismissing.current) hold()
			}}
			onBlur={(event) => {
				if (!event.currentTarget.contains(event.relatedTarget)) release()
			}}
			onKeyDown={(event) => {
				if (event.key !== "Escape" || !open) return
				window.clearTimeout(closing.current)
				setOpen(false)
				// Focus goes back to the button without that reopening the card.
				dismissing.current = true
				trigger.current?.focus({ preventScroll: true })
				dismissing.current = false
			}}
		>
			<button
				ref={trigger}
				type="button"
				aria-label={tr("activities.center")}
				aria-haspopup="dialog"
				aria-expanded={open}
				aria-controls="activity-popover"
				onClick={hold}
			>
				<span className="activity-gift-icon" aria-hidden="true">
					<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
						<rect x="3" y="8" width="18" height="4" rx="1" />
						<path d="M5 12v8h14v-8M12 8v12M12 8H7.5a2.5 2.5 0 1 1 2.45-3C10.45 6.3 12 8 12 8Zm0 0h4.5a2.5 2.5 0 1 0-2.45-3C13.55 6.3 12 8 12 8Z" />
					</svg>
				</span>
			</button>
			{open && (
				<section ref={card} id="activity-popover" className="activity-card activity-popover" style={position} role="dialog" aria-label={tr("activities.label")} {...swipe} {...reading}>
					<ActivityBody activities={activities} index={index} onSelect={onSelect} />
				</section>
			)}
		</div>
	)
}

export function ActivityCard({ activities, collapsed }: { activities: Activity[]; collapsed: boolean }) {
	const [selected, setSelected] = useState(0)
	const [paused, setPaused] = useState(false)
	const [giftOpen, setGiftOpen] = useState(false)
	// The expanded card is always showing; the gift's card only while it is open.
	const showing = collapsed ? giftOpen : true
	const count = activities.length
	// The list can shrink under the selection when it is read again.
	const index = count ? selected % count : 0
	const swipe = useActivitySwipe(index, count, setSelected)
	// A card that went away (the sidebar changed shape, the gift's card closed) is no longer being read.
	useEffect(() => setPaused(false), [showing, collapsed])
	useEffect(() => {
		// Reading a card is not interrupted: the rotation waits while the pointer or the focus is on it.
		if (count < 2 || !showing || paused || reducedMotion()) return
		const timer = window.setInterval(() => {
			if (document.visibilityState === "visible") setSelected((current) => (current + 1) % count)
		}, ROTATE_MS)
		return () => window.clearInterval(timer)
		// A manual choice starts the wait again.
	}, [count, showing, paused, selected])
	const reading = {
		onPointerEnter: () => setPaused(true),
		onPointerLeave: () => setPaused(false),
		onFocus: () => setPaused(true),
		onBlur: (event: ReactFocusEvent<HTMLElement>) => {
			if (!event.currentTarget.contains(event.relatedTarget)) setPaused(false)
		},
	}
	if (!count) return null
	if (collapsed) return <ActivityGift activities={activities} index={index} onSelect={setSelected} onOpenChange={setGiftOpen} reading={reading} />
	return (
		<section
			className="activity-card"
			aria-label={tr("activities.label")}
			aria-roledescription="carousel"
			{...swipe}
			{...reading}
		>
			<ActivityBody activities={activities} index={index} onSelect={setSelected} />
		</section>
	)
}
