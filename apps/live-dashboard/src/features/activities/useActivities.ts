import { useEffect, useState } from "react"
import { callOperation } from "../../api/operations"

/** An activity the Server publishes: English base text and link, with optional translations per field. */
export type Activity = {
	id: number
	title: string
	description: string
	url: string
	translations?: Partial<Record<string, { title?: string; description?: string; url?: string }>>
}

/** Where a field is looked for, in order, before the English base: a Chinese page reads the other Chinese text first. */
const FALLBACK_LOCALES: Record<string, string[]> = { "zh-CN": ["zh-CN", "zh-TW"], "zh-TW": ["zh-TW", "zh-CN"] }

export function localizedActivity(activity: Activity, locale: string): Pick<Activity, "title" | "description" | "url"> {
	const sources = (FALLBACK_LOCALES[locale] ?? [locale]).map((candidate) => activity.translations?.[candidate])
	const pick = (field: "title" | "description") => sources.find((source) => source?.[field])?.[field] || activity[field]
	// A translated link that is not plain https is passed over like a missing one.
	const url = sources.find((source) => source?.url && httpsLink(source.url))?.url || activity.url
	return { title: pick("title"), description: pick("description"), url }
}

type Answer = { available: boolean; activities: Activity[] }

/** How long a loaded list is shown before the page asks again (while it is visible). */
const REFRESH_MS = 10 * 60_000

function httpsLink(value: string): boolean {
	try {
		return new URL(value).protocol === "https:"
	} catch {
		return false
	}
}

export function useActivities(): Activity[] {
	const [activities, setActivities] = useState<Activity[]>([])
	useEffect(() => {
		let closed = false
		let loadedAt = 0
		const load = async () => {
			loadedAt = Date.now()
			try {
				const answer = await callOperation<Answer>("app.activities.list")
				if (!closed && answer.available) setActivities(answer.activities.filter((activity) => httpsLink(activity.url)))
			} catch {
				// A Host without the operation, or one that did not answer: keep what is shown.
			}
		}
		const refresh = () => {
			if (document.visibilityState === "visible" && Date.now() - loadedAt >= REFRESH_MS) void load()
		}
		void load()
		const timer = window.setInterval(refresh, 60_000)
		document.addEventListener("visibilitychange", refresh)
		return () => {
			closed = true
			window.clearInterval(timer)
			document.removeEventListener("visibilitychange", refresh)
		}
	}, [])
	return activities
}
