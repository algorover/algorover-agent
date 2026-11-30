import type { UiLocale } from "../locale";

/**
 * The stages of a conversation's task, from the user's needs to a running strategy (ADR 0023).
 * The Host decides each stage's status; the in-chat task card and the Dashboard's task page show
 * the same bar in the same words.
 */
export const TASK_STAGES = ["needs", "recommend", "backtest", "configure", "account", "confirm", "run"] as const;
export type TaskStage = (typeof TASK_STAGES)[number];
export type TaskStageStatus = "done" | "current" | "todo";
export type TaskStageRow = { stage: TaskStage; status: TaskStageStatus };

const labels: Record<UiLocale, Record<TaskStage, string>> = {
  en: { needs: "Needs", recommend: "Strategy", backtest: "Backtest", configure: "Configure", account: "Account", confirm: "Confirm", run: "Run" },
  "zh-CN": { needs: "了解需求", recommend: "选定策略", backtest: "回测", configure: "配置", account: "账户", confirm: "确认", run: "运行" },
  "zh-TW": { needs: "了解需求", recommend: "選定策略", backtest: "回測", configure: "配置", account: "帳戶", confirm: "確認", run: "運行" },
  ko: { needs: "요구 파악", recommend: "전략 선택", backtest: "백테스트", configure: "구성", account: "계정", confirm: "확인", run: "실행" },
};

const statusLabels: Record<UiLocale, Record<TaskStageStatus, string>> = {
  en: { done: "done", current: "current step", todo: "not yet" },
  "zh-CN": { done: "已完成", current: "当前步骤", todo: "未开始" },
  "zh-TW": { done: "已完成", current: "目前步驟", todo: "未開始" },
  ko: { done: "완료", current: "현재 단계", todo: "시작 전" },
};

export function taskStageLabel(stage: TaskStage, locale: UiLocale): string {
  return labels[locale][stage];
}

export function parseTaskStages(value: unknown): TaskStageRow[] {
  if (!Array.isArray(value)) return [];
  const rows = value.filter((row): row is TaskStageRow =>
    row !== null && typeof row === "object" && (TASK_STAGES as readonly string[]).includes((row as TaskStageRow).stage)
    && ["done", "current", "todo"].includes((row as TaskStageRow).status));
  return rows.length === value.length ? rows : [];
}

export function TaskStages({ stages, locale }: { stages: readonly TaskStageRow[]; locale: UiLocale }) {
  return (
    <ol className="task-stages">
      {stages.map(({ stage, status }) => (
        <li key={stage} className={`task-stage status-${status}`} aria-current={status === "current" ? "step" : undefined}
          title={statusLabels[locale][status]}>
          <span className="task-stage-mark" aria-hidden="true" />
          <span className="task-stage-label">{labels[locale][stage]}</span>
        </li>
      ))}
    </ol>
  );
}
