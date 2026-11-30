/**
 * The cards the model shows with `algorover_view_present` (ADR 0022, ADR 0023). The Host returns
 * the whole view on present, read and act; a card renders exactly that and keeps nothing.
 */
export const PRESENTED_KINDS = ["backtest", "configuration", "monitor", "incident", "task", "leaderboard", "installed", "glossary"] as const;
export type PresentedKind = (typeof PRESENTED_KINDS)[number];

export type HostView = {
  view_id: string;
  kind: PresentedKind;
  revision: number;
  status: string;
  access: "owner" | "read_only";
  conflict: boolean;
  state: Record<string, unknown>;
  model_summary: string;
};

export type Row = Record<string, unknown>;
const VIEW_ID = /^view_[0-9a-f]{32}$/;

export function row(value: unknown): Row {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : {};
}

export function rows(value: unknown): Row[] {
  return Array.isArray(value) ? value.map(row) : [];
}

export function str(value: unknown): string {
  return typeof value === "string" ? value : typeof value === "number" ? String(value) : "";
}

export function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function localName(names: unknown, locale: string): string {
  const known = row(names);
  return str(known[locale]) || str(known.en);
}

export function isPresentedKind(value: unknown): value is PresentedKind {
  return typeof value === "string" && (PRESENTED_KINDS as readonly string[]).includes(value);
}

export function invalidParamsOf(structuredContent: unknown): boolean {
  return row(row(structuredContent).error).code === "invalid_view";
}

export function presentedRefOf(structuredContent: unknown, meta: unknown): { view_id: string; kind: PresentedKind } | null {
  for (const candidate of [row(structuredContent), row(row(meta)["algorover/view"])]) {
    if (typeof candidate.view_id === "string" && VIEW_ID.test(candidate.view_id) && isPresentedKind(candidate.kind)) {
      return { view_id: candidate.view_id, kind: candidate.kind };
    }
  }
  return null;
}

export function parseHostView(value: unknown): HostView | null {
  const view = row(value);
  if (typeof view.view_id !== "string" || !VIEW_ID.test(view.view_id) || !isPresentedKind(view.kind)
      || !Number.isInteger(view.revision) || typeof view.status !== "string"
      || (view.access !== "owner" && view.access !== "read_only") || typeof view.conflict !== "boolean"
      || typeof view.model_summary !== "string" || view.state === null || typeof view.state !== "object") return null;
  return view as unknown as HostView;
}

export function pollDelay(view: HostView): number | null {
  if (view.status === "working") return 2_000;
  if (view.kind === "backtest" && ["queued", "running", "cancelling"].includes(view.status)) return 2_000;
  if (view.kind === "configuration") {
    const job = row(row(view.state.backtest).job);
    if (Object.keys(row(view.state.backtest)).length && !["completed", "failed", "cancelled", "unknown"].includes(str(job.state))) return 3_000;
  }
  if (view.kind === "monitor" && ["active", "stopping", "attention"].includes(view.status)) return 10_000;
  return null;
}

export function unavailableCode(view: HostView): string | null {
  const code = row(view.state.unavailable).code;
  return typeof code === "string" ? code : null;
}
