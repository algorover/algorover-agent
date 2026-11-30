import { normalizeLocale, type UiLocale } from "@algorover/ui-kit";
import { classifyToolError, classifyToolResult, type CardCall } from "../model/card-call.js";

/** A tool result as a host hands it to a card (MCP `CallToolResult`, only what cards read). */
export type ToolResult = {
  content?: unknown[];
  structuredContent?: unknown;
  isError?: boolean;
  _meta?: Record<string, unknown>;
};

/**
 * What a card needs from its host. The ext-apps `App` provides all of it; tests provide a fake
 * host with the same shape, so every card runs without a browser or a real Codex.
 */
export interface CardHost {
  callServerTool(params: { name: string; arguments?: Record<string, unknown> }): Promise<ToolResult>;
  updateModelContext(params: { content: Array<{ type: "text"; text: string }> }): Promise<unknown>;
  sendMessage(params: { role: "user"; content: Array<{ type: "text"; text: string }> }): Promise<unknown>;
  openLink(params: { url: string }): Promise<{ isError?: boolean }>;
  sendLog(params: { level: "debug" | "info" | "warning" | "error"; logger?: string; data: unknown }): Promise<unknown>;
  getHostCapabilities(): HostCapabilities | undefined;
  getHostContext(): { locale?: string; availableDisplayModes?: string[] } | undefined;
  /** Hosts with a full-screen mode (Codex) let a card ask for it; others have no such method. */
  requestDisplayMode?(params: { mode: "inline" | "fullscreen" | "pip" }): Promise<unknown>;
  getHostVersion(): { name?: string; version?: string } | undefined;
}

export type HostCapabilities = {
  serverTools?: unknown;
  openLinks?: unknown;
  message?: unknown;
  logging?: unknown;
  updateModelContext?: unknown;
};

export async function callTool(host: CardHost, name: string, args: Record<string, unknown>): Promise<ToolResult> {
  return host.callServerTool({ name, arguments: args });
}

export async function callCardTool(host: CardHost, name: string, args: Record<string, unknown>): Promise<CardCall> {
  let answer: CardCall;
  try {
    answer = classifyToolResult(await callTool(host, name, args));
  } catch (error: unknown) {
    answer = classifyToolError(error);
  }
  // A call the assistant refused never reaches the plugin, so its log is the only record of why.
  if (!answer.ok && (answer.failure === "failed" || answer.failure === "not_approved")) {
    appLog(host, "warning", "card_tool_failed", { tool: name, failure: answer.failure, code: answer.code, detail: answer.detail ?? null });
  }
  return answer;
}

export async function updateModelContext(host: CardHost, text: string): Promise<void> {
  if (host.getHostCapabilities()?.updateModelContext === undefined) return;
  try {
    await host.updateModelContext({ content: text ? [{ type: "text", text }] : [] });
  } catch {
    appLog(host, "warning", "model_context_update_failed");
  }
}

export function hostLocale(host: CardHost | null): UiLocale {
  return normalizeLocale(host?.getHostContext()?.locale);
}

export function canGoFullscreen(host: CardHost | null): boolean {
  return host !== null && typeof host.requestDisplayMode === "function"
    && (host.getHostContext()?.availableDisplayModes ?? []).includes("fullscreen");
}

export function canSendMessage(host: CardHost): boolean {
  return host.getHostCapabilities()?.message !== undefined;
}

export function canOpenLinks(host: CardHost): boolean {
  return host.getHostCapabilities()?.openLinks !== undefined;
}

export function canCallServerTools(host: CardHost): boolean {
  return host.getHostCapabilities()?.serverTools !== undefined;
}

export async function sendUserMessage(host: CardHost, text: string): Promise<void> {
  await host.sendMessage({ role: "user", content: [{ type: "text", text }] });
}

export async function openExternalLink(host: CardHost, url: string): Promise<boolean> {
  return (await host.openLink({ url })).isError !== true;
}

export type DashboardProfile = "live";
export type DashboardOpenAttempt = {
  opened: boolean;
  mode: "conversation-link" | "standard-link";
};

/**
 * The message a Dashboard button posts to the conversation, in the card's language: the host
 * shows it as the user's own message, so a fixed language would pull the reply into that language.
 */
const dashboardReadyMessages: Record<UiLocale, (url: string) => string> = {
  en: (url) => `Dashboard is ready. Click to open: ${url}`,
  "zh-CN": (url) => `Dashboard 已准备好，请点击打开：${url}`,
  "zh-TW": (url) => `Dashboard 已準備好，請點擊開啟：${url}`,
  ko: (url) => `Dashboard가 준비되었습니다. 클릭하여 여세요: ${url}`,
};

export function dashboardReadyMessage(locale: UiLocale, url: string): string {
  return dashboardReadyMessages[locale](url);
}

export async function openDashboardLink(
  host: CardHost,
  url: string,
  profile: DashboardProfile | null,
  locale: UiLocale,
): Promise<DashboardOpenAttempt> {
  const reuseKey = profile === "live" ? "algorover-live-dashboard" : null;
  const version = host.getHostVersion();
  const capabilities = host.getHostCapabilities();
  appLog(host, "info", "dashboard_open_intent", {
    url,
    target: "dashboard",
    reuse_key: reuseKey,
    focus: true,
    host_name: version?.name ?? null,
    host_version: version?.version ?? null,
    open_links: capabilities?.openLinks !== undefined,
    protocol_request: canSendMessage(host) ? "ui/message" : "ui/open-link",
    protocol_params: canSendMessage(host) ? ["text"] : ["url"],
  });
  if (canSendMessage(host)) {
    try {
      await sendUserMessage(host, dashboardReadyMessage(locale, url));
      appLog(host, "info", "dashboard_conversation_link_sent", {
        opened: false,
        reuse_key: reuseKey,
      });
      return { opened: true, mode: "conversation-link" };
    } catch (error: unknown) {
      appLog(host, "warning", "dashboard_conversation_link_failed", {
        error: error instanceof Error ? error.message : "unknown",
      });
    }
  }
  const opened = await openExternalLink(host, url);
  appLog(host, opened ? "info" : "error", "dashboard_open_intent_result", {
    mode: "standard-link",
    opened,
    reuse_key: reuseKey,
    protocol_params: ["url"],
  });
  return { opened, mode: "standard-link" };
}

export function appLog(
  host: CardHost,
  level: "debug" | "info" | "warning" | "error",
  event: string,
  fields: Record<string, unknown> = {},
): void {
  const payload = { event, ...fields };
  if (host.getHostCapabilities()?.logging === undefined) {
    console.info("[algorover-mcp-app]", payload);
    return;
  }
  void host.sendLog({
    level,
    logger: "algorover-mcp-app",
    data: JSON.stringify(payload),
  }).catch(() => {});
}
