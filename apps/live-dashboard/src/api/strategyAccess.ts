/**
 * Agent redeem codes and per-strategy access. The Server owns codes, entitlements and the
 * download gate; the page only shows them and asks the user before a code is used.
 */

import i18n from "../i18n"
import { JobFailure } from "./jobs"
import { callOperation, newIdempotencyKey, OperationError } from "./operations"
import type { MarketplaceStrategy } from "../model/types"

/**
 * ``entitled`` is true only while the entitlement is valid. ``expires_at`` is set for a
 * redeem-code strategy this account holds, also once it has lapsed (then it is in the past).
 */
export type StrategyAccess = { mode: "open" | "redeem_code"; entitled: boolean | null; expires_at: string | null }

export type ResolvedRedeemCode = {
	code_status: "available" | "used" | "disabled"
	/** Days of access a claim grants; a renewal adds them to the current expiry. */
	validity_days: number
	/**
	 * A universal code belongs to no strategy (``strategy`` and ``agent`` are null): it is spent on one
	 * Invite-only strategy chosen when it is redeemed, and has no per-strategy viewer state before that.
	 */
	universal?: boolean
	/** Where this account spent a universal code; null for an unused one or one used by someone else. */
	claimed_strategy?: { slug: string; name: string } | null
	strategy: {
		slug: string
		name: string
		summary?: string
		available: boolean
		access_mode: "open" | "redeem_code"
		current_version: string | null
		content_sha256: string | null
	} | null
	agent: { display_name: string } | null
	/** Present when signed in; ``expires_at`` is the current (or lapsed) expiry of this account's access. */
	viewer?: { entitled: boolean; used_by_viewer: boolean; expires_at: string | null }
}

export type RedeemClaim = {
	/** ``already_entitled``: access without an expiry has nothing to extend; the code stays unused. */
	result: "claimed" | "renewed" | "already_entitled" | "already_claimed_by_you" | "not_required"
	/** Null only for a universal code this account used earlier whose strategy the Server no longer names. */
	strategy: { slug: string; name: string } | null
	entitlement: { status: "active" | "revoked"; granted_at: string; expires_at: string | null } | null
	/** The expiry the renewal extended; only for ``renewed``. */
	previous_expires_at?: string
}

export async function loadStrategyAccess(slugs: string[], signal?: AbortSignal): Promise<Record<string, StrategyAccess>> {
	const unique = [...new Set(slugs)].slice(0, 100)
	if (!unique.length) return {}
	try {
		const result = await callOperation<{ items?: Array<StrategyAccess & { slug: string }> }>(
			"catalog.strategy.access", { slugs: unique }, { signal })
		return Object.fromEntries((result.items ?? []).map(({ slug, mode, entitled, expires_at }) =>
			[slug, { mode, entitled, expires_at: expires_at ?? null }]))
	} catch {
		return {}
	}
}

export const resolveRedeemCode = (code: string) =>
	callOperation<ResolvedRedeemCode>("redeem.code.resolve", { code })

export const claimRedeemCode = (code: string, idempotencyKey = newIdempotencyKey("redeem"), strategySlug?: string) =>
	callOperation<RedeemClaim>("redeem.code.claim", {
		code, idempotency_key: idempotencyKey, ...(strategySlug ? { strategy_slug: strategySlug } : {}) })

export async function browseRedeemStrategies(query: string, signal?: AbortSignal): Promise<MarketplaceStrategy[]> {
	const page = await callOperation<{ strategies?: MarketplaceStrategy[] }>("catalog.strategy.browse",
		{ query, locale: i18n.language, page: 1, page_size: 50, access: "redeem_code", sort: "return" }, { signal })
	return page.strategies ?? []
}

export const isEntitlementRequired = (error: unknown): boolean =>
	(error instanceof OperationError || error instanceof JobFailure) && error.code === "entitlement_required"

export const isEntitlementCode = (code: string | null | undefined): boolean =>
	code === "entitlement_required" || code === "entitlement_expired"

export const accessTime = (value: string): string => {
	const date = new Date(value)
	return Number.isNaN(date.getTime()) ? value : date.toLocaleString(i18n.language,
		{ year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
}

export function formatRedeemInput(value: string): string {
	const compact = value.toUpperCase().replace(/[^0-9A-Z]/g, "").slice(0, 18)
	const prefixed = compact.startsWith("EP") && compact.length > 2
	const body = prefixed ? compact.slice(2) : compact
	const groups = body.match(/.{1,4}/g) ?? []
	return [...(prefixed ? ["EP"] : []), ...groups].join("-")
}
