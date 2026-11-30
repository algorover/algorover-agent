import { useRef, useState } from "react";
import type { UiLocale } from "@algorover/ui-kit";
import { appLog, callTool, canCallServerTools, canOpenLinks, canSendMessage, openDashboardLink, type CardHost } from "../bridge/host.js";
import { dashboardNavigationResult, type DashboardTarget } from "../model/dashboard.js";

const copies: Record<UiLocale, Record<"open" | "retry" | "opening" | "unavailable" | "prepareFailed" | "navigationFailed", string>> = {
  en: {
    open: "Open in Dashboard", retry: "Try opening again", opening: "Opening Dashboard…",
    unavailable: "Dashboard is unavailable in this host", prepareFailed: "Dashboard could not be prepared. Please try again.",
    navigationFailed: "Dashboard started, but the link could not be opened. Please try again.",
  },
  "zh-CN": {
    open: "在 Dashboard 查看", retry: "重新打开 Dashboard", opening: "正在打开 Dashboard…",
    unavailable: "当前宿主无法打开 Dashboard", prepareFailed: "Dashboard 准备失败，请重试。",
    navigationFailed: "Dashboard 已启动，但链接打开失败，请重试。",
  },
  "zh-TW": {
    open: "在 Dashboard 查看", retry: "重新開啟 Dashboard", opening: "正在開啟 Dashboard…",
    unavailable: "目前宿主無法開啟 Dashboard", prepareFailed: "Dashboard 準備失敗，請重試。",
    navigationFailed: "Dashboard 已啟動，但連結開啟失敗，請重試。",
  },
  ko: {
    open: "Dashboard에서 보기", retry: "Dashboard 다시 열기", opening: "Dashboard 여는 중…",
    unavailable: "현재 호스트에서 Dashboard를 열 수 없음", prepareFailed: "Dashboard를 준비하지 못했습니다. 다시 시도해 주세요.",
    navigationFailed: "Dashboard가 시작되었지만 링크를 열지 못했습니다. 다시 시도해 주세요.",
  },
};

type Phase = "idle" | "opening" | "failed";

function row(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

const canPrepare = (host: CardHost | null): host is CardHost =>
  host !== null && canCallServerTools(host) && (canOpenLinks(host) || canSendMessage(host));

let actionSequence = 0;

export function DashboardAction({ host, locale, target, onOpened, label: named }: {
  host: CardHost | null;
  locale: UiLocale;
  target: DashboardTarget;
  onOpened?: () => void;
  label?: string;
}) {
  const copy = copies[locale];
  const [phase, setPhase] = useState<Phase>("idle");
  const [problem, setProblem] = useState<string | null>(null);
  const busy = useRef(false);
  const ready = canPrepare(host);

  async function open(): Promise<void> {
    if (!canPrepare(host) || busy.current) return;
    busy.current = true;
    const requestId = `dashboard-${Date.now().toString(36)}-${(++actionSequence).toString(36)}`;
    let stage: "prepare" | "navigate" = "prepare";
    appLog(host, "info", "dashboard_click", target.kind === "strategy"
      ? { request_id: requestId, slug: target.slug, version: target.version, content_sha256: target.content_sha256.slice(0, 12) }
      : { request_id: requestId, target: target.kind });
    setPhase("opening");
    setProblem(null);
    try {
      const result = await callTool(host, "algorover_dashboard_open", { target });
      const outcomes = row(result.structuredContent)?.outcomes;
      const outcome = Array.isArray(outcomes) ? row(outcomes[0]) : null;
      appLog(host, result.isError === true ? "error" : "info", "dashboard_tool_result", {
        request_id: requestId,
        is_error: result.isError === true,
        operation_id: outcome?.operation_id ?? null,
        status: outcome?.status ?? null,
        failure_code: row(outcome?.failure)?.code ?? null,
      });
      if (result.isError === true) throw new Error("dashboard_tool_error");
      const navigation = dashboardNavigationResult(result.structuredContent);
      if (!navigation.url) throw new Error(navigation.code);
      appLog(host, "info", "dashboard_navigation_ready", { request_id: requestId, url: navigation.url, profile: navigation.profile });
      stage = "navigate";
      const attempt = await openDashboardLink(host, navigation.url, navigation.profile, locale);
      appLog(host, attempt.opened ? "info" : "error", "dashboard_open_link_result", {
        request_id: requestId, opened: attempt.opened, mode: attempt.mode,
      });
      if (!attempt.opened) throw new Error("dashboard_open_link_failed");
      setPhase("idle");
      onOpened?.();
    } catch (error: unknown) {
      appLog(host, "error", "dashboard_action_failed", {
        request_id: requestId, stage, code: error instanceof Error ? error.message : "unknown",
      });
      setPhase("failed");
      setProblem(stage === "prepare" ? copy.prepareFailed : copy.navigationFailed);
    } finally {
      busy.current = false;
    }
  }

  const label = !ready ? copy.unavailable : phase === "opening" ? copy.opening : phase === "failed" ? copy.retry : named ?? copy.open;
  return (
    <div className="strategy-action">
      <button type="button" className="dashboard-action" disabled={!ready || phase === "opening"} onClick={() => void open()}>
        {label}
      </button>
      {problem && <p className="action-status">{problem}</p>}
    </div>
  );
}
