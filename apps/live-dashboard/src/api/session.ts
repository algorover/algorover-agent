/**
 * The page token of the Host gateway (docs/architecture/design/10 section 3, ADR 0015).
 *
 * There is no browser sign-in: any page of this origin reads the gateway's page token (CSRF
 * token) when it opens, and every operation carries it. A restarted Host has a new token; the
 * page takes it up after its first refused request. A link from the assistant names its page
 * in the fragment (`#/_target/v1/strategy/...`).
 */

let csrf: string | null = null
let refreshing: Promise<boolean> | null = null

export class HostUnavailableError extends Error {
	constructor() {
		super("host_unreachable")
		this.name = "HostUnavailableError"
	}
}

type TokenAnswer = { csrf: string; next: string | null }

async function requestToken(fetcher: typeof fetch, open: boolean): Promise<TokenAnswer> {
	const response = await fetcher("/app/api/session", {
		method: "POST",
		headers: { "Content-Type": "application/json" },
		body: JSON.stringify(open ? { open: true } : {}),
		credentials: "same-origin",
	})
	const payload = await response.json().catch(() => ({})) as { csrf?: unknown; next?: unknown }
	if (!response.ok || typeof payload.csrf !== "string" || !payload.csrf) throw new HostUnavailableError()
	return { csrf: payload.csrf, next: typeof payload.next === "string" && payload.next ? payload.next : null }
}

function pageOfHash(): string {
	return window.location.hash.replace(/^#\/?/, "")
}

export async function startSession(fetcher: typeof fetch = fetch): Promise<void> {
	const open = !pageOfHash()
	const answer = await requestToken(fetcher, open).catch((error: unknown) => {
		throw error instanceof HostUnavailableError ? error : new HostUnavailableError()
	})
	csrf = answer.csrf
	if (open && answer.next)
		window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}#${answer.next}`)
}

export function refreshSession(fetcher: typeof fetch = fetch): Promise<boolean> {
	refreshing ??= requestToken(fetcher, false)
		.then((answer) => {
			csrf = answer.csrf
			return true
		})
		.catch(() => false)
		.finally(() => { refreshing = null })
	return refreshing
}

export function csrfToken(): string | null {
	return csrf
}

export function setSessionForTests(value: string | null): void {
	csrf = value
}
