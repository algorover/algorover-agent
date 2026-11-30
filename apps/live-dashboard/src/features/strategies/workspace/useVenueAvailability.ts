import { useCallback, useEffect, useRef, useState } from "react"
import { callOperation } from "../../../api/operations"
import type { VenueAvailability } from "../../../model/types"

/** Pending market lists are read again every 2 seconds, at most 6 times. */
const POLL_MS = 2000
const POLL_LIMIT = 6

export type VenueAvailabilityState =
	| { status: "idle" | "loading" }
	/** The installed Host cannot answer: the page keeps its existing venue list. */
	| { status: "unavailable" }
	| { status: "ready"; data: VenueAvailability }

type Identity = { slug?: string; version?: string; preset?: string }

export function useVenueAvailability({ slug, version, preset }: Identity) {
	const [state, setState] = useState<VenueAvailabilityState>({ status: "idle" })
	const key = `${slug}|${version}|${preset}`
	const keyRef = useRef(key)
	const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
	const polls = useRef(0)
	const started = useRef(false)

	const ask = useCallback(async (refresh: string[], quiet: boolean) => {
		if (!slug || !version || !preset) {
			setState({ status: "unavailable" })
			return
		}
		const asked = keyRef.current
		if (!quiet) setState((current) => (current.status === "ready" ? current : { status: "loading" }))
		try {
			const data = await callOperation<VenueAvailability>("strategy.venue.availability", {
				strategy_slug: slug, strategy_version: version, preset, ...(refresh.length ? { refresh } : {}),
			})
			if (asked !== keyRef.current) return
			setState({ status: "ready", data })
			clearTimeout(timer.current)
			if (data.listings.some((item) => item.status === "pending") && polls.current < POLL_LIMIT) {
				polls.current += 1
				timer.current = setTimeout(() => void ask([], true), POLL_MS)
			}
		} catch {
			if (asked === keyRef.current) setState((current) => (current.status === "ready" ? current : { status: "unavailable" }))
		}
	}, [slug, version, preset])

	useEffect(() => {
		keyRef.current = key
		started.current = false
		polls.current = 0
		clearTimeout(timer.current)
		setState({ status: "idle" })
		return () => clearTimeout(timer.current)
	}, [key])

	const load = useCallback(() => {
		if (started.current) return
		started.current = true
		void ask([], false)
	}, [ask])
	const retry = useCallback((venues: string[]) => {
		polls.current = 0
		void ask(venues, true)
	}, [ask])
	return { state, load, retry }
}
