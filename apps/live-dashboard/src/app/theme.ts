import { useSyncExternalStore } from "react"

/** The design system's two color themes; dark is the default. Switching changes colors only. */
export type Theme = "dark" | "light"

// The saved choice lives under this key. public/theme.js applies it before the first paint; applySavedTheme
// applies it again at startup, so the choice survives a build or cache where theme.js did not run.
const STORAGE_KEY = "algorover.theme"
const listeners = new Set<() => void>()

export function applySavedTheme() {
	let saved: string | null = null
	try {
		saved = localStorage.getItem(STORAGE_KEY)
	} catch {
		// Storage can be disabled: the default dark theme.
	}
	document.documentElement.dataset.theme = saved === "light" ? "light" : "dark"
}

export function currentTheme(): Theme {
	return document.documentElement.dataset.theme === "light" ? "light" : "dark"
}

export function setTheme(theme: Theme) {
	document.documentElement.dataset.theme = theme
	try {
		localStorage.setItem(STORAGE_KEY, theme)
	} catch {
		// Private window: the choice lasts until the page closes.
	}
	for (const listener of listeners) listener()
}

function subscribe(listener: () => void) {
	listeners.add(listener)
	return () => {
		listeners.delete(listener)
	}
}

export function useTheme(): Theme {
	return useSyncExternalStore(subscribe, currentTheme)
}

export function themeColor(token: string): string {
	return getComputedStyle(document.documentElement).getPropertyValue(`--${token}`).trim()
}
