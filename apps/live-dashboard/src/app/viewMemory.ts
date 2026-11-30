import { type Dispatch, type SetStateAction, useEffect, useState } from "react"

/**
 * Where the user was inside each section (the opened strategy, a tab, a list's filters and page), so that
 * coming back to a section, or reloading the tab, shows the page they left instead of the section's first page.
 *
 * Only positions are kept: names, ids, tabs, filters. Unsaved edits and credential values never are.
 * Keys start with their section's route (`strategies.opened`), so a section can be reset as a whole.
 * sessionStorage keeps the record per browser tab; without it (a private window) the record lives in memory
 * and a reload starts at each section's first page.
 */
const STORAGE_KEY = "algorover.dashboard.viewMemory.v1"

type Stored = { owner: string; values: Record<string, unknown> }

let cache: Stored | null = null

function stored(): Stored {
  if (cache) return cache
  cache = { owner: "", values: {} }
  try {
    const parsed: unknown = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "null")
    if (parsed && typeof parsed === "object") {
      const { owner, values } = parsed as Partial<Stored>
      if (typeof owner === "string" && values && typeof values === "object" && !Array.isArray(values)) cache = { owner, values }
    }
  } catch {
    /* unreadable or blocked storage: start empty */
  }
  return cache
}

function persist() {
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(stored()))
  } catch {
    /* private window or full storage: the in-memory record still serves this page load */
  }
}

export function recallView(key: string): unknown {
  return stored().values[key]
}

export function rememberView(key: string, value: unknown) {
  const record = stored()
  if (Object.is(record.values[key], value)) return
  record.values[key] = value
  persist()
}

export function forgetViews(prefix: string) {
  const record = stored()
  const keys = Object.keys(record.values).filter((key) => key.startsWith(prefix))
  if (!keys.length) return
  for (const key of keys) delete record.values[key]
  persist()
}

export function claimViewMemory(owner: string) {
  const record = stored()
  if (record.owner === owner) return
  // What was browsed before signing in (the Marketplace list) stays with the account that signs in.
  if (record.owner) record.values = {}
  record.owner = owner
  persist()
}

export function clearViewMemory() {
  cache = { owner: "", values: {} }
  try {
    window.sessionStorage.removeItem(STORAGE_KEY)
  } catch {
    /* nothing was stored */
  }
}

export function useRemembered<T>(
  key: string,
  fallback: T,
  valid: (value: unknown) => boolean,
  explicit?: T,
): [T, Dispatch<SetStateAction<T>>] {
  const [value, setValue] = useState<T>(() => {
    if (explicit !== undefined) return explicit
    const remembered = recallView(key)
    return remembered !== undefined && valid(remembered) ? remembered as T : fallback
  })
  useEffect(() => rememberView(key, value), [key, value])
  return [value, setValue]
}

export const isText = (value: unknown): value is string => typeof value === "string"

export const oneOf = <T extends string>(...options: T[]) => (value: unknown): boolean =>
  typeof value === "string" && (options as string[]).includes(value)
