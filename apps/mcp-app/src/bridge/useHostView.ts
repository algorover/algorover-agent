import { useCallback, useEffect, useRef, useState } from "react";
import type { CardCall } from "../model/card-call.js";
import { invalidParamsOf, parseHostView, pollDelay, presentedRefOf, type HostView, type PresentedKind } from "../model/presented.js";
import { actionId } from "../model/view.js";
import { callCardTool, updateModelContext, type CardHost, type ToolResult } from "./host.js";

/** Why there is no view to show (yet). */
export type ViewNotice = "loading" | "runtimeNotReady" | "reloadRequired" | "unavailable" | "remote" | "readFailed" | "notApproved" | "invalidParams";

export type HostViewHandle = {
  view: HostView | null;
  notice: ViewNotice;
  /** What the assistant said when the read failed without a named reason. */
  detail: string | null;
  busy: boolean;
  /** The last action the Host refused (a value out of range, a step no longer possible). */
  refused: boolean;
  read: () => Promise<void>;
  act: (action: string, payload?: Record<string, unknown>) => Promise<void>;
};

export function useHostView(host: CardHost | null, toolResult: ToolResult | null): HostViewHandle {
  const [ref, setRef] = useState<{ view_id: string; kind: PresentedKind } | null>(null);
  const [view, setView] = useState<HostView | null>(null);
  const [notice, setNotice] = useState<ViewNotice>("loading");
  const [detail, setDetail] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState(false);
  const reported = useRef<string | null>(null);
  const viewRef = useRef<HostView | null>(null);
  // Every read and action is numbered when it starts; an answer older than one already shown is dropped.
  const sequence = useRef(0);
  const applied = useRef(0);

  const show = useCallback((next: HostView) => {
    // Answers can arrive out of order (a read started before an action may end after it): the Host's
    // revisions only grow, so an older answer about the same view never replaces a newer one.
    const current = viewRef.current;
    if (current !== null && current.view_id === next.view_id && next.revision < current.revision) return;
    viewRef.current = next;
    setView(next);
    if (reported.current === null) {
      reported.current = next.model_summary;
    } else if (next.model_summary !== reported.current && host !== null) {
      reported.current = next.model_summary;
      void updateModelContext(host, next.model_summary);
    }
  }, [host]);

  const settle = useCallback((answer: CardCall, started: number) => {
    if (started < applied.current) return;
    applied.current = started;
    if (answer.ok) {
      const next = parseHostView(answer.value);
      if (next !== null) return show(next);
      return setNotice("readFailed");
    }
    // A read that fails keeps the last view on screen; only a card without one shows the reason.
    if (viewRef.current === null) {
      setDetail(answer.detail ?? null);
      setNotice(answer.failure === "runtime_not_ready" ? "runtimeNotReady"
        : answer.failure === "reload_required" ? "reloadRequired"
        : answer.failure === "unavailable" ? "unavailable"
        : answer.failure === "not_approved" ? "notApproved" : "readFailed");
    }
  }, [show]);

  const read = useCallback(async () => {
    if (host === null || ref === null) return;
    const started = ++sequence.current;
    settle(await callCardTool(host, "algorover_view_get", { view_id: viewRef.current?.view_id ?? ref.view_id, kind: ref.kind }), started);
  }, [host, ref, settle]);

  const act = useCallback(async (action: string, payload: Record<string, unknown> = {}) => {
    const current = viewRef.current;
    if (host === null || current === null || busy) return;
    setBusy(true);
    setRefused(false);
    const started = ++sequence.current;
    const answer = await callCardTool(host, "algorover_view_act", {
      view_id: current.view_id, kind: current.kind, expected_revision: current.revision, action_id: actionId(), action, payload,
    });
    setBusy(false);
    if (!answer.ok && answer.failure === "failed") {
      setRefused(true);  // the Host refused this action; the view itself is unchanged
      return void read();
    }
    settle(answer, started);
  }, [host, busy, settle, read]);

  // Which view, from the tool result; its structuredContent is the Host's view when it was shown.
  useEffect(() => {
    if (toolResult === null) return;
    const named = presentedRefOf(toolResult.structuredContent, toolResult._meta);
    if (named === null) {
      // Params the Host refused (the model corrects them and shows the card again), a host that
      // redacts tool results (a phone viewing a desktop thread), or a Runtime that was not running.
      const content = toolResult.structuredContent;
      setNotice(invalidParamsOf(content) ? "invalidParams"
        : content !== null && typeof content === "object" && typeof (content as Record<string, unknown>).message === "string"
          ? "runtimeNotReady" : "remote");
      return;
    }
    setRef((current) => current ?? named);
    const presented = parseHostView(toolResult.structuredContent);
    if (presented !== null && viewRef.current === null) {
      viewRef.current = presented;
      reported.current = presented.model_summary;
      setView(presented);
    }
  }, [toolResult]);

  // Read once connected: the Host's answer now, not when the model showed the card.
  useEffect(() => {
    if (host !== null && ref !== null) void read();
  }, [host, ref]);

  // Read again while the view changes by itself.
  useEffect(() => {
    if (view === null) return undefined;
    const delay = pollDelay(view);
    if (delay === null) return undefined;
    const timer = setTimeout(() => void read(), delay);
    return () => clearTimeout(timer);
  }, [view, read]);

  return { view, notice, detail, busy, refused, read, act };
}
