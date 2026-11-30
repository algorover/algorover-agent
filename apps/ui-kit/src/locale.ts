/** The four languages every AlgoRover surface ships. */
export const UI_LOCALES = ["en", "zh-CN", "zh-TW", "ko"] as const;
export type UiLocale = (typeof UI_LOCALES)[number];

export function isUiLocale(value: unknown): value is UiLocale {
  return typeof value === "string" && (UI_LOCALES as readonly string[]).includes(value);
}

export function normalizeLocale(value: string | null | undefined): UiLocale {
  const tag = (value ?? "").toLowerCase();
  if (tag.startsWith("zh")) return /(^|-)(tw|hk|mo|hant)(-|$)/.test(tag) ? "zh-TW" : "zh-CN";
  if (tag.startsWith("ko")) return "ko";
  return "en";
}

export function fill(template: string, values: Record<string, string | number | null | undefined> = {}): string {
  return template.replace(/\{\{(\w+)\}\}/g, (_, key: string) => {
    const value = values[key];
    return value == null ? "" : String(value);
  });
}
