// The envelope the plugin's algorover_activities tool returns: the running activities, already in
// the reader's language (English where a text has no translation).

export type ActivitiesLocale = "en" | "ko" | "zh-CN" | "zh-TW";

export type ActivityItem = {
  id: number;
  title: string;
  description: string;
  /** Rules, rewards and how to take part; null when the operator wrote none. */
  details: string | null;
  url: string;
};

export type ActivitiesEnvelope = {
  schema: "algorover-activities-v1";
  locale: ActivitiesLocale;
  /** False when the list could not be read; there is then nothing to show. */
  available: boolean;
  activities: ActivityItem[];
};

const locales = new Set<ActivitiesLocale>(["en", "ko", "zh-CN", "zh-TW"]);
const row = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
const filled = (value: unknown): value is string => typeof value === "string" && value.trim() !== "";

export function httpsLink(value: unknown): value is string {
  if (typeof value !== "string") return false;
  try {
    return new URL(value).protocol === "https:";
  } catch {
    return false;
  }
}

function parseActivity(value: unknown): ActivityItem | null {
  const item = row(value);
  if (!item || !Number.isInteger(item.id) || !filled(item.title) || !filled(item.description) || !httpsLink(item.url)
      || (item.details !== null && item.details !== undefined && !filled(item.details))) return null;
  return { id: item.id as number, title: item.title, description: item.description,
    details: filled(item.details) ? item.details : null, url: item.url };
}

export function parseActivitiesEnvelope(value: unknown): ActivitiesEnvelope | null {
  const envelope = row(value);
  if (!envelope || envelope.schema !== "algorover-activities-v1" || !locales.has(envelope.locale as ActivitiesLocale)
      || typeof envelope.available !== "boolean" || !Array.isArray(envelope.activities) || envelope.activities.length > 5) return null;
  const activities = envelope.activities.map(parseActivity);
  if (activities.some((activity) => activity === null)) return null;
  return { schema: "algorover-activities-v1", locale: envelope.locale as ActivitiesLocale,
    available: envelope.available, activities: activities as ActivityItem[] };
}
