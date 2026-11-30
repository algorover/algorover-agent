import type { LiveTarget } from "./routes"

export type StrategyHandoffTarget = {
	kind: "strategy"
	slug: string
	version: string
	content_sha256: string
}

const slugPattern = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const versionPattern = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$/

function strategyTarget(value: unknown): StrategyHandoffTarget | null {
	if (!value || typeof value !== "object" || Array.isArray(value)) return null
	const target = value as Record<string, unknown>
	if (Object.keys(target).sort().join(",") !== "content_sha256,kind,slug,version"
		|| target.kind !== "strategy"
		|| typeof target.slug !== "string" || target.slug.length > 80 || !slugPattern.test(target.slug)
		|| typeof target.version !== "string" || target.version.length > 64 || !versionPattern.test(target.version)
		|| typeof target.content_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(target.content_sha256)) return null
	return {
		kind: "strategy",
		slug: target.slug,
		version: target.version,
		content_sha256: target.content_sha256,
	}
}

export function strategyTargetFromHash(hash = window.location.hash): StrategyHandoffTarget | null {
	const match = /^#\/_target\/v1\/strategy\/([^/]+)\/([^/]+)\/([0-9a-f]{64})$/.exec(hash)
	if (!match) return null
	try {
		return strategyTarget({
			kind: "strategy",
			slug: decodeURIComponent(match[1]),
			version: decodeURIComponent(match[2]),
			content_sha256: match[3],
		})
	} catch {
		return null
	}
}

/** One custom strategy the conversation worked on, at one revision when given. */
export type CustomStrategyTarget = { customId: string; revision: number | null }

export function customStrategyTargetFromHash(hash = window.location.hash): CustomStrategyTarget | null {
	const match = /^#\/_target\/v1\/custom\/([a-z0-9]{6})(?:\/r([1-9][0-9]{0,5}))?$/.exec(hash)
	return match ? { customId: match[1], revision: match[2] ? Number(match[2]) : null } : null
}

export function liveTargetFromHash(hash = window.location.hash): LiveTarget | null {
	const match = /^#\/_target\/v1\/trading-account\/([A-Z][A-Z0-9_]{1,31})\/(demo|live)(?:\/(si_[0-9a-z]{1,61}))?$/.exec(hash)
	return match ? { venue: match[1], mode: match[2], instanceId: match[3] ?? null } : null
}

export function redeemCodeFromHash(hash = window.location.hash): string | null {
	const match = /^#\/_target\/v1\/redeem\/([0-9A-Za-z-]{16,32})$/.exec(hash)
	return match ? match[1] : null
}
