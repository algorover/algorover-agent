/**
 * The attended-confirmation card's model: what the Host said (hidden tool metadata and the
 * App-only result state) and what the card shows for it. The Host decides whether anything can
 * still run; this only chooses words and whether the Confirm button exists (ADR 0020).
 */
import { fill, type UiLocale } from "@algorover/ui-kit";

export type Locale = UiLocale;
type Row = Record<string, unknown>;

export type Snapshot = { title?: string; summary?: string; resource_refs?: string[] };
/** Hidden `_meta["algorover/confirmation"]` of `algorover_result_present`; `expires_at` is newer than the rest. */
export type ConfirmationMeta = {
  result_ref: string;
  binding_id: string;
  revision: number;
  snapshot?: Snapshot;
  details?: unknown;
  expires_at?: string;
};
export type ResultState = {
  result_ref: string;
  revision: number;
  state: "available" | "submitted" | "resolved" | "failed" | "unknown" | "cancelled" | "expired";
  snapshot: Snapshot | null;
  outcome: { status: string; failure_code: string | null } | null;
  expires_at: string | null;
};
export type Display =
  | "loading"
  | "confirmable"
  | "submitting"
  | "submitted"
  | "resolved"
  | "failed"
  | "unknown"
  | "expired"
  | "runtime_not_ready"
  | "reload_required"
  | "remote"
  | "not_approved"
  | "read_failed";

const STATES = new Set(["available", "submitted", "resolved", "failed", "unknown", "cancelled", "expired"]);
const RESULT_REF = /^rr_[A-Za-z0-9_-]{16,128}$/;
/** How long a card keeps re-reading a submission before it says the outcome is not known yet. */
export const SUBMITTED_POLL_MS = 2_000;
export const SUBMITTED_POLL_LIMIT_MS = 120_000;

const record = (value: unknown): Row => (value && typeof value === "object" && !Array.isArray(value) ? value as Row : {});

function snapshot(value: unknown): Snapshot | null {
  const row = record(value);
  if (!value || typeof value !== "object") return null;
  return {
    ...(typeof row.title === "string" ? { title: row.title } : {}),
    ...(typeof row.summary === "string" ? { summary: row.summary } : {}),
    ...(Array.isArray(row.resource_refs) ? { resource_refs: row.resource_refs.filter((item): item is string => typeof item === "string") } : {}),
  };
}

export function parseConfirmationMeta(value: unknown): ConfirmationMeta | null {
  const row = record(value);
  if (typeof row.result_ref !== "string" || !RESULT_REF.test(row.result_ref) || typeof row.binding_id !== "string"
      || !Number.isInteger(row.revision)) return null;
  return {
    result_ref: row.result_ref,
    binding_id: row.binding_id,
    revision: row.revision as number,
    ...(snapshot(row.snapshot) ? { snapshot: snapshot(row.snapshot) as Snapshot } : {}),
    ...(row.details !== undefined ? { details: row.details } : {}),
    ...(typeof row.expires_at === "string" ? { expires_at: row.expires_at } : {}),
  };
}

export function presentedResultRef(structuredContent: unknown): string | null {
  const ref = record(structuredContent).result_ref;
  return typeof ref === "string" && RESULT_REF.test(ref) ? ref : null;
}

export function parseResultState(value: unknown): ResultState | null {
  const row = record(value);
  if (typeof row.result_ref !== "string" || !RESULT_REF.test(row.result_ref) || !Number.isInteger(row.revision)
      || typeof row.state !== "string" || !STATES.has(row.state)) return null;
  const outcome = record(row.outcome);
  return {
    result_ref: row.result_ref,
    revision: row.revision as number,
    state: row.state as ResultState["state"],
    snapshot: snapshot(row.snapshot),
    outcome: typeof outcome.status === "string"
      ? { status: outcome.status, failure_code: typeof outcome.failure_code === "string" ? outcome.failure_code : null }
      : null,
    expires_at: typeof row.expires_at === "string" ? row.expires_at : null,
  };
}

export function displayFor(state: ResultState, now: number, submittedSince: number | null = null): Display {
  switch (state.state) {
    case "available": {
      const deadline = state.expires_at === null ? Number.NaN : Date.parse(state.expires_at);
      return Number.isFinite(deadline) && now >= deadline ? "expired" : "confirmable";
    }
    case "submitted":
      return submittedSince !== null && now - submittedSince > SUBMITTED_POLL_LIMIT_MS ? "unknown" : "submitted";
    case "resolved":
      return "resolved";
    case "failed":
      return "failed";
    case "unknown":
      return "unknown";
    default:
      return "expired";
  }
}

export function remainingText(state: ResultState, now: number): string | null {
  if (state.state !== "available" || state.expires_at === null) return null;
  const left = Date.parse(state.expires_at) - now;
  if (!Number.isFinite(left) || left <= 0) return null;
  const seconds = Math.ceil(left / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function modelSummary(state: ResultState, copy: Copy): string | null {
  if (state.state !== "resolved" && state.state !== "failed" && state.state !== "unknown") return null;
  const title = state.snapshot?.title ?? "";
  const refs = state.snapshot?.resource_refs?.length ? fill(copy.context.references, { refs: state.snapshot.resource_refs.join(", ") }) : "";
  const code = state.outcome?.failure_code ? fill(copy.context.code, { code: state.outcome.failure_code }) : "";
  return `${fill(copy.context[state.state], { title })}${code}${refs}`.slice(0, 2048);
}


type Copy = {
  reviewRequired: string;
  confirm: string;
  submitting: string;
  remaining: string;
  status: Record<Exclude<Display, "loading" | "confirmable" | "submitting">, string>;
  loading: string;
  retry: string;
  failureCode: string;
  references: string;
  missingBinding: string;
  /** Said above the facts of a live start: real funds trade. */
  live: string;
  /** A live start: the user ticks this before Confirm works (ADR 0022). */
  liveAck: string;
  steps: [string, string, string];
  leverageBadge: string;
  exposureBadge: string;
  context: { resolved: string; failed: string; unknown: string; code: string; references: string };
};

const en: Copy = {
  reviewRequired: "Review required",
  confirm: "Confirm exact intent",
  submitting: "Submitting…",
  remaining: "Confirm within {{time}}",
  loading: "Loading the confirmation…",
  retry: "Check again",
  status: {
    submitted: "Running… this card updates when it finishes.",
    resolved: "Done: {{title}}.",
    failed: "{{title}} failed. You can ask AlgoRover in the chat to diagnose it.",
    unknown: "The outcome is unknown. Check the runtime state before trying again; do not submit it again.",
    expired: "This confirmation has expired or is no longer valid. Prepare it again in the chat.",
    runtime_not_ready: "AlgoRover is not running. Start it in the chat to see this confirmation.",
    reload_required: "AlgoRover was updated. Reload Codex to use this card.",
    remote: "Open this conversation in Codex on your computer to see this card.",
    not_approved: "This card needs your permission to read the confirmation. Choose \"Always allow\" in the permission prompt, then try again.",
    read_failed: "This confirmation could not be read right now.",
  },
  failureCode: "Code: {{code}}",
  references: "Reference: {{refs}}",
  missingBinding: "This card cannot confirm (its confirmation data is missing). Prepare it again in the chat.",
  live: "This is live trading: it uses real funds on the exchange.",
  liveAck: "I understand this trades real funds on the exchange.",
  steps: ["Prepared", "Confirm", "Running"],
  leverageBadge: "{{value}}× leverage",
  exposureBadge: "max exposure {{value}}",
  context: {
    resolved: "AlgoRover confirmation: {{title}} has run.",
    failed: "AlgoRover confirmation: {{title}} failed.",
    unknown: "AlgoRover confirmation: the outcome of {{title}} is unknown; check the runtime state before any new action.",
    code: " Code: {{code}}.",
    references: " Reference: {{refs}}.",
  },
};

const zhCN: Copy = {
  reviewRequired: "需要确认",
  confirm: "确认执行",
  submitting: "正在提交…",
  remaining: "请在 {{time}} 内确认",
  loading: "正在读取确认状态…",
  retry: "重新查看",
  status: {
    submitted: "正在执行…完成后本卡片会自动更新。",
    resolved: "已执行：{{title}}。",
    failed: "{{title}} 执行失败。可以在对话里让 AlgoRover 诊断原因。",
    unknown: "结果未知：请先查看运行状态，不要重复提交。",
    expired: "确认已过期或失效，请在对话中重新准备。",
    runtime_not_ready: "AlgoRover 未运行，请在对话中启动后再查看。",
    reload_required: "AlgoRover 已更新，请重新加载 Codex 后再使用本卡片。",
    remote: "请在电脑上的 Codex 中查看此卡片。",
    not_approved: "卡片需要你的授权才能读取确认状态。请在授权弹窗中选择“始终允许”，然后重试。",
    read_failed: "暂时无法读取确认状态。",
  },
  failureCode: "代码：{{code}}",
  references: "编号：{{refs}}",
  missingBinding: "本卡片缺少确认数据，无法在这里确认。请在对话中重新准备。",
  live: "这是实盘：将使用交易所里的真实资金。",
  liveAck: "我了解这会使用交易所里的真实资金交易。",
  steps: ["已准备", "确认", "运行"],
  leverageBadge: "{{value}}× 杠杆",
  exposureBadge: "最大敞口 {{value}}",
  context: {
    resolved: "AlgoRover 确认结果：{{title}} 已执行。",
    failed: "AlgoRover 确认结果：{{title}} 执行失败。",
    unknown: "AlgoRover 确认结果：{{title}} 结果未知，任何新操作前先查看运行状态。",
    code: "代码：{{code}}。",
    references: "编号：{{refs}}。",
  },
};

const zhTW: Copy = {
  ...zhCN,
  reviewRequired: "需要確認",
  confirm: "確認執行",
  submitting: "正在提交…",
  remaining: "請在 {{time}} 內確認",
  loading: "正在讀取確認狀態…",
  retry: "重新查看",
  status: {
    submitted: "正在執行…完成後本卡片會自動更新。",
    resolved: "已執行：{{title}}。",
    failed: "{{title}} 執行失敗。可以在對話中讓 AlgoRover 診斷原因。",
    unknown: "結果未知：請先查看執行狀態，不要重複提交。",
    expired: "確認已過期或失效，請在對話中重新準備。",
    runtime_not_ready: "AlgoRover 未執行，請在對話中啟動後再查看。",
    reload_required: "AlgoRover 已更新，請重新載入 Codex 後再使用本卡片。",
    remote: "請在電腦上的 Codex 中查看此卡片。",
    not_approved: "卡片需要你的授權才能讀取確認狀態。請在授權視窗中選擇「一律允許」，然後重試。",
    read_failed: "暫時無法讀取確認狀態。",
  },
  failureCode: "代碼：{{code}}",
  references: "編號：{{refs}}",
  missingBinding: "本卡片缺少確認資料，無法在這裡確認。請在對話中重新準備。",
  live: "這是實盤：將使用交易所裡的真實資金。",
  liveAck: "我了解這會使用交易所裡的真實資金交易。",
  steps: ["已準備", "確認", "運行"],
  leverageBadge: "{{value}}× 槓桿",
  exposureBadge: "最大曝險 {{value}}",
  context: {
    resolved: "AlgoRover 確認結果：{{title}} 已執行。",
    failed: "AlgoRover 確認結果：{{title}} 執行失敗。",
    unknown: "AlgoRover 確認結果：{{title}} 結果未知，任何新操作前先查看執行狀態。",
    code: "代碼：{{code}}。",
    references: "編號：{{refs}}。",
  },
};

const ko: Copy = {
  ...en,
  reviewRequired: "확인 필요",
  confirm: "정확한 의도 확인",
  submitting: "제출하는 중…",
  remaining: "{{time}} 안에 확인하세요",
  loading: "확인 상태를 불러오는 중…",
  retry: "다시 확인",
  status: {
    submitted: "실행 중… 완료되면 이 카드가 자동으로 업데이트됩니다.",
    resolved: "실행됨: {{title}}.",
    failed: "{{title}} 실패. 채팅에서 AlgoRover에게 원인 진단을 요청할 수 있습니다.",
    unknown: "결과를 알 수 없습니다. 다시 제출하지 말고 먼저 실행 상태를 확인하세요.",
    expired: "확인이 만료되었거나 더 이상 유효하지 않습니다. 채팅에서 다시 준비하세요.",
    runtime_not_ready: "AlgoRover이 실행 중이 아닙니다. 채팅에서 시작한 뒤 확인하세요.",
    reload_required: "AlgoRover이 업데이트되었습니다. Codex를 다시 불러온 뒤 이 카드를 사용하세요.",
    remote: "컴퓨터의 Codex에서 이 카드를 확인하세요.",
    not_approved: "이 카드가 확인 상태를 읽으려면 허용이 필요합니다. 권한 창에서 '항상 허용'을 선택한 뒤 다시 시도하세요.",
    read_failed: "지금은 확인 상태를 읽을 수 없습니다.",
  },
  failureCode: "코드: {{code}}",
  references: "참조: {{refs}}",
  missingBinding: "이 카드에는 확인 데이터가 없어 여기서 확인할 수 없습니다. 채팅에서 다시 준비하세요.",
  live: "실거래입니다: 거래소의 실제 자금을 사용합니다.",
  liveAck: "거래소의 실제 자금으로 거래한다는 것을 이해했습니다.",
  steps: ["준비됨", "확인", "실행"],
  leverageBadge: "레버리지 {{value}}×",
  exposureBadge: "최대 노출 {{value}}",
  context: {
    resolved: "AlgoRover 확인 결과: {{title}} 실행됨.",
    failed: "AlgoRover 확인 결과: {{title}} 실패.",
    unknown: "AlgoRover 확인 결과: {{title}}의 결과를 알 수 없습니다. 새 작업 전에 실행 상태를 확인하세요.",
    code: " 코드: {{code}}.",
    references: " 참조: {{refs}}.",
  },
};

export const confirmationCopies: Record<Locale, Copy> = { en, "zh-CN": zhCN, "zh-TW": zhTW, ko };

