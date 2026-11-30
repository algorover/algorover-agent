import { useEffect, useState, type ComponentType } from "react";
import { createRoot } from "react-dom/client";
import { useApp, useHostStyles } from "@modelcontextprotocol/ext-apps/react";
import type { CardHost, ToolResult } from "./host.js";

/** What every card receives from its shell: the host once connected, and what the host delivered. */
export type CardProps = {
  host: CardHost | null;
  /** The tool's arguments (`ui/notifications/tool-input`); a hint until the result arrives. */
  toolInput: Record<string, unknown> | null;
  /** The tool's result (`ui/notifications/tool-result`), or what ChatGPT exposes as globals. */
  toolResult: ToolResult | null;
  connectFailed: boolean;
};

type Globals = { toolOutput?: unknown; toolResponseMetadata?: Record<string, unknown> };

function useCardHost(name: string): CardProps {
  const [toolInput, setToolInput] = useState<Record<string, unknown> | null>(null);
  const [toolResult, setToolResult] = useState<ToolResult | null>(null);
  const { app, error } = useApp({
    appInfo: { name, version: "1.0.0" },
    capabilities: {},
    strict: true,
    onAppCreated: (created) => {
      created.addEventListener("toolinput", ({ arguments: input }) => {
        setToolInput(input && typeof input === "object" ? input as Record<string, unknown> : {});
      });
      created.addEventListener("toolresult", (result) => setToolResult(result as ToolResult));
    },
  });
  // Colours, fonts and theme follow the host (Codex light/dark).
  useHostStyles(app);
  useEffect(() => {
    const onGlobals = (event: Event) => {
      const globals = (event as CustomEvent<{ globals?: Globals }>).detail?.globals;
      if (globals?.toolOutput === undefined && globals?.toolResponseMetadata === undefined) return;
      setToolResult({ structuredContent: globals.toolOutput, _meta: globals.toolResponseMetadata });
    };
    window.addEventListener("openai:set_globals", onGlobals);
    return () => window.removeEventListener("openai:set_globals", onGlobals);
  }, []);
  // App provides every CardHost method; the cast only narrows its wider SDK types.
  return { host: app as unknown as CardHost | null, toolInput, toolResult, connectFailed: error !== null };
}

export function mountCard(name: string, Card: ComponentType<CardProps>): void {
  const root = document.getElementById("app");
  if (!root) throw new Error("missing app root");
  function Shell() {
    const props = useCardHost(name);
    return <Card {...props} />;
  }
  createRoot(root).render(<Shell />);
}
