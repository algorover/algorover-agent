/**
 * How a card reads the answer to an App-only tool call (ADR 0020). The plugin answers
 * `runtime_not_ready` instead of starting AlgoRover, an older plugin process does not know a
 * newer tool, and the Host forgets records past their retention.
 */
export type CardFailure = "runtime_not_ready" | "reload_required" | "unavailable" | "not_approved" | "failed";
export type CardCall =
  | { ok: true; value: Record<string, unknown> }
  /** `detail` is what the assistant or the plugin said when nothing named the reason. */
  | { ok: false; failure: CardFailure; code: string; detail?: string };

type Row = Record<string, unknown>;

const NOT_RUNNING = new Set(["stopped", "not_installed", "update_required", "awaiting_confirmation", "deferred"]);

function row(value: unknown): Row | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : null;
}

/** One short line of an unnamed failure, for the card and the log. */
function detailOf(text: string): string | undefined {
  const line = text.replace(/\s+/g, " ").trim().slice(0, 160);
  return line === "" ? undefined : line;
}

function textOf(content: unknown): string {
  if (!Array.isArray(content)) return "";
  return content.map((block) => (typeof row(block)?.text === "string" ? row(block)!.text as string : "")).join(" ");
}

// Assistants that ask the user before a card may call a tool answer a refusal, a dismissed prompt
// or an unanswered one as an error result with this text; the plugin was never called.
const NOT_APPROVED = /UI tool approval (?:timed out|cancelled)|denied UI tool call/i;

export function classifyToolResult(result: { isError?: boolean; structuredContent?: unknown; content?: unknown }): CardCall {
  const content = row(result.structuredContent);
  if (result.isError !== true && content !== null) return { ok: true, value: content };
  const said = textOf(result.content);
  if (content === null && NOT_APPROVED.test(said)) return { ok: false, failure: "not_approved", code: "tool_not_approved" };
  const message = typeof content?.message === "string" ? content.message : "";
  const state = typeof content?.state === "string" ? content.state : "";
  if (state === "stale_session") return { ok: false, failure: "reload_required", code: message || state };
  if (message === "runtime_not_ready" || message === "runtime_operation_pending" || NOT_RUNNING.has(state)) {
    return { ok: false, failure: "runtime_not_ready", code: message || state };
  }
  return { ok: false, failure: "failed", code: message || "tool_failed", ...(message ? {} : { detail: detailOf(said) }) };
}

export function classifyToolError(error: unknown): CardCall {
  const text = error instanceof Error ? error.message : typeof error === "string" ? error : "";
  // The Host and the plugin name the reason in the JSON-RPC error message.
  for (const [code, failure] of [
    ["tool_not_found", "reload_required"],
    ["view_unavailable", "unavailable"],
    ["result_unavailable", "unavailable"],
    ["runtime_not_ready", "runtime_not_ready"],
    ["host_unavailable", "runtime_not_ready"],
    ["result_revision_conflict", "failed"],
    ["confirmation_mismatch", "failed"],
  ] as const) {
    if (text.includes(code)) return { ok: false, failure, code };
  }
  if (NOT_APPROVED.test(text)) return { ok: false, failure: "not_approved", code: "tool_not_approved" };
  return { ok: false, failure: "failed", code: "tool_failed", detail: detailOf(text) };
}
