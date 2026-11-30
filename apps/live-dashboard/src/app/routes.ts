import { useCallback, useEffect, useRef, useState } from "react"

export type DashboardRoute = "marketplace" | "recommendations" | "strategies" | "custom" | "live" | "credentials" | "account"

const routes = new Set<DashboardRoute>(["marketplace", "recommendations", "strategies", "custom", "live", "credentials", "account"])

export function routeFromHash(hash = window.location.hash): DashboardRoute {
  const value = hash.replace(/^#\/?/, "").split("/")[0]
  return routes.has(value as DashboardRoute) ? value as DashboardRoute : "marketplace"
}

/** The exchange and mode a page sends the user to configure. `mode` is what the sender holds; the reader validates it. */
export type CredentialTarget = { venue: string; mode: string }

/** The account (and instance) to open the Live page on, instead of the one the browser remembers. */
export type LiveTarget = { venue: string; mode: string; instanceId?: string | null }

export function credentialsHash({ venue, mode }: CredentialTarget): string {
  return `#/credentials/${encodeURIComponent(venue)}/${encodeURIComponent(mode)}`
}

export function credentialTargetFromHash(hash = window.location.hash): { venue: string; mode: "demo" | "live" } | null {
  const match = /^#\/credentials\/([^/]+)\/(demo|live)$/.exec(hash)
  if (!match) return null
  try {
    return { venue: decodeURIComponent(match[1]), mode: match[2] as "demo" | "live" }
  } catch {
    return null
  }
}

/**
 * What a page with unsaved edits does when the user is about to leave it: it asks, and calls `proceed` once the
 * user agrees to drop the edits. Not calling `proceed` keeps the page.
 */
export type LeaveGuard = (proceed: () => void) => void

// One page is on screen at a time, so one guard is enough.
let leaveGuard: LeaveGuard | null = null

export function useLeaveGuard(guard: LeaveGuard | null) {
  useEffect(() => {
    if (!guard) return
    leaveGuard = guard
    return () => {
      if (leaveGuard === guard) leaveGuard = null
    }
  }, [guard])
}

export function requestLeave(proceed: () => void) {
  if (leaveGuard) leaveGuard(proceed)
  else proceed()
}

export function useDashboardRoute() {
  const [route, setRouteState] = useState<DashboardRoute>(() => routeFromHash())
  // The address of the page on screen, and the address the user has agreed to leave it for.
  const shown = useRef(window.location.hash)
  const approved = useRef<string | null>(null)

  useEffect(() => {
    const update = (event: HashChangeEvent) => {
      const hash = window.location.hash
      const guard = leaveGuard
      if (guard && hash !== approved.current && routeFromHash(hash) !== routeFromHash(shown.current)) {
        // Back, a link or an edited address has already changed the address. Put it back and ask first; the
        // event stops here so that no other listener opens what the new address points at in the meantime.
        event.stopImmediatePropagation()
        window.location.hash = shown.current
        guard(() => {
          approved.current = hash
          window.location.hash = hash
        })
        return
      }
      approved.current = null
      shown.current = hash
      setRouteState(routeFromHash(hash))
    }
    // Capture: this listener decides before any other one sees the change.
    window.addEventListener("hashchange", update, true)
    return () => window.removeEventListener("hashchange", update, true)
  }, [])

  const navigate = useCallback((next: DashboardRoute, credentials?: CredentialTarget) => {
    const hash = credentials ? credentialsHash(credentials) : `#/${next}`
    if (window.location.hash === hash) {
      shown.current = hash
      setRouteState(next)
      return
    }
    const go = () => {
      approved.current = hash
      window.location.hash = hash
    }
    if (next === routeFromHash(shown.current)) go()
    else requestLeave(go)
  }, [])

  return { route, navigate }
}
