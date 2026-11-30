/**
 * Trading events over server-sent events (docs/architecture/design/12 section 2).
 *
 * The cursor holds, per trading account, the last applied event sequence; a reconnect
 * resumes from it. `trading.resync` means events were missed: reload the snapshot. The page
 * token goes in the URL (an EventSource cannot send headers); a refused stream may mean the
 * Host restarted with a new token, so a reconnect after an error reads the token again.
 */

import { csrfToken, refreshSession } from "./session"

export type TradingEventMessage = {
	type: "event"
	trading_account_key: string
	seq: number
	event_type: string
	ts: string
	payload: Record<string, unknown>
}

export type TradingStreamHandlers = {
	onEvent: (message: TradingEventMessage) => void
	onResync: (tradingAccountKey: string | null) => void
	/** A service event: the whole status, or only its engines or power (``eventType``). */
	onService?: (eventType: string, payload: Record<string, unknown>) => void
	onUnavailable?: () => void
}

const reconnectMilliseconds = 2000

export type TradingStream = {
	close: () => void
	/**
	 * Reconnect with the current ``cursor()``. The gateway relays only the accounts named in
	 * the cursor when the stream opens, so call this once accounts are loaded or added.
	 */
	reconnect: () => void
}

export function openTradingEvents(cursor: () => Record<string, number>, handlers: TradingStreamHandlers): TradingStream {
	let source: EventSource | null = null
	let timer: ReturnType<typeof setTimeout> | null = null
	let closed = false

	const connect = () => {
		if (closed || typeof EventSource === "undefined") return
		const value = Object.entries(cursor()).map(([key, seq]) => `${key}:${seq}`).join(",")
		source = new EventSource(`/app/api/events?csrf=${encodeURIComponent(csrfToken() ?? "")}&cursor=${encodeURIComponent(value)}`)
		source.addEventListener("trading.event", (event) => handlers.onEvent(JSON.parse((event as MessageEvent).data)))
		source.addEventListener("trading.resync", (event) => {
			const value = JSON.parse((event as MessageEvent).data) as { trading_account_key?: string }
			handlers.onResync(value.trading_account_key ?? null)
		})
		source.addEventListener("trading.service", (event) => {
			const message = JSON.parse((event as MessageEvent).data) as { event_type?: string; payload?: Record<string, unknown> }
			handlers.onService?.(message.event_type ?? "", message.payload ?? {})
		})
		source.addEventListener("trading.service_unavailable", () => handlers.onUnavailable?.())
		source.onerror = () => {
			source?.close()
			source = null
			if (!closed) timer = setTimeout(() => void refreshSession().then(connect), reconnectMilliseconds)
		}
	}

	connect()
	return {
		close: () => {
			closed = true
			if (timer) clearTimeout(timer)
			source?.close()
		},
		reconnect: () => {
			if (closed) return
			if (timer) clearTimeout(timer)
			timer = null
			source?.close()
			source = null
			connect()
		},
	}
}
