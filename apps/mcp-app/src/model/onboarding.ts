import { isUiLocale, type UiLocale } from "@algorover/ui-kit";

export type Locale = UiLocale;
export type Profile = "live";
export type AnswerKey =
  | "profit_style"
  | "holding_period"
  | "pain_point"
  | "max_drawdown_pct"
  | "trading_mode"
  | "allocation_band"
  | "universe";
export type Answers = Partial<Record<AnswerKey, string | number>>;

export type Question = {
  key: AnswerKey;
  options: Array<{ label: string; hint: string; value: string | number }>;
  title: string;
  hint: string;
};

type Copy = {
  title: string;
  subtitle: string;
  progress: string;
  back: string;
  reviewTitle: string;
  reviewHint: string;
  confirm: string;
  loading: string;
  retry: string;
  resultsTitle: string;
  resultHint: string;
  view: ViewCopy;
  questions: Question[];
};

/** What the card says about its Host-owned state (ADR 0020). */
type ViewCopy = {
  loading: string;
  runtimeNotReady: string;
  reloadRequired: string;
  unavailable: string;
  legacy: string;
  remote: string;
  readFailed: string;
  notApproved: string;
  failureDetail: string;
  useText: string;
  useTextMessage: string;
  readOnly: string;
  continueHere: string;
  tryAgain: string;
  changed: string;
};

const values = {
  profit_style: ["trend", "reversal", "relative_value"],
  holding_period: ["intraday", "multi_day", "multi_week"],
  pain_point: ["loss_streak", "inactivity", "tail_loss"],
  max_drawdown_pct: [5, 15, 20],
  trading_mode: [
    "long_only_no_leverage",
    "long_short_low_leverage",
    "long_short_high_leverage",
  ],
  allocation_band: ["under_25k", "25k_100k", "over_100k"],
  universe: ["majors", "altcoins", "any"],
} as const;

function options(
  labels: string[],
  hints: string[],
  canonical: readonly (string | number)[],
) {
  return labels.map((label, index) => ({
    label,
    hint: hints[index],
    value: canonical[index],
  }));
}

const enQuestions: Question[] = [
  {
    key: "profit_style",
    title: "How should the strategy seek profit?",
    hint: "Choose the broad behavior you prefer.",
    options: options(
      ["Follow trends", "Trade reversals", "Avoid predicting direction"],
      [
        "Participate while a move continues",
        "Look for prices to turn back",
        "Prefer relative-value opportunities",
      ],
      values.profit_style,
    ),
  },
  {
    key: "holding_period",
    title: "How long should positions usually stay open?",
    hint: "This is a preference, not a hard filter.",
    options: options(
      ["Close the same day", "Hold for days", "Hold for weeks"],
      ["Intraday", "Multi-day", "Multi-week"],
      values.holding_period,
    ),
  },
  {
    key: "pain_point",
    title: "Which experience is hardest to accept?",
    hint: "We use this to compare risk behavior.",
    options: options(
      [
        "Many small losses in a row",
        "Long periods without opportunities",
        "An occasional sudden large loss",
      ],
      ["Loss streaks", "Inactivity", "Tail loss"],
      values.pain_point,
    ),
  },
  {
    key: "max_drawdown_pct",
    title: "If $100K fell temporarily, when might you stop?",
    hint: "Pick the closest point.",
    options: options(
      ["Around $95K", "Around $85K", "Around $80K"],
      ["5% drawdown", "15% drawdown", "20% drawdown"],
      values.max_drawdown_pct,
    ),
  },
  {
    key: "trading_mode",
    title: "How may the strategy trade?",
    hint: "This sets direction and leverage compatibility.",
    options: options(
      [
        "Long only, no leverage",
        "Long and short, low leverage",
        "Higher leverage",
      ],
      ["Maximum 1×", "Maximum 2×", "Maximum 5×"],
      values.trading_mode,
    ),
  },
  {
    key: "allocation_band",
    title: "How much capital will you allocate?",
    hint: "Used only for strategy capacity compatibility.",
    options: options(
      ["Up to $25K", "$25K–$100K", "Over $100K"],
      [
        "$25,000 capacity required",
        "$100,000 capacity required",
        "$150,000 capacity required",
      ],
      values.allocation_band,
    ),
  },
  {
    key: "universe",
    title: "Which trading universe do you prefer?",
    hint: "Any means you do not restrict instruments.",
    options: options(
      ["Majors such as BTC and ETH", "Altcoins", "Any instruments"],
      ["Major assets", "Alternative assets", "No universe restriction"],
      values.universe,
    ),
  },
];

const zhQuestions: Question[] = [
  {
    key: "profit_style",
    title: "你希望策略主要怎样盈利？",
    hint: "选择偏好的大致方式。",
    options: options(
      ["顺着行情走", "交易价格反转", "尽量不猜方向"],
      ["行情延续时参与", "寻找价格转折", "偏好相对价值机会"],
      values.profit_style,
    ),
  },
  {
    key: "holding_period",
    title: "你希望一笔交易通常持有多久？",
    hint: "这是偏好，不是硬过滤条件。",
    options: options(
      ["当天结束", "持有几天", "持有几周"],
      ["日内", "多日", "多周"],
      values.holding_period,
    ),
  },
  {
    key: "pain_point",
    title: "哪种体验最难接受？",
    hint: "用于比较策略的风险行为。",
    options: options(
      ["连续很多次小亏", "很久没有机会", "偶尔突然大亏"],
      ["连续亏损", "长时间空窗", "尾部损失"],
      values.pain_point,
    ),
  },
  {
    key: "max_drawdown_pct",
    title: "投入 10 万美元，短期变成多少会考虑停止？",
    hint: "请选择最接近的一档。",
    options: options(
      ["9.5 万左右", "8.5 万左右", "8 万左右"],
      ["5% 回撤", "15% 回撤", "20% 回撤"],
      values.max_drawdown_pct,
    ),
  },
  {
    key: "trading_mode",
    title: "策略可以采用哪种交易方式？",
    hint: "用于方向和杠杆兼容检查。",
    options: options(
      ["只做多、不加杠杆", "多空、少量杠杆", "较高杠杆"],
      ["最高 1 倍", "最高 2 倍", "最高 5 倍"],
      values.trading_mode,
    ),
  },
  {
    key: "allocation_band",
    title: "你计划投入多少资金？",
    hint: "仅用于策略容量兼容检查。",
    options: options(
      ["2.5 万美元以内", "2.5 万～10 万美元", "10 万美元以上"],
      ["按 2.5 万美元检查", "按 10 万美元检查", "按 15 万美元检查"],
      values.allocation_band,
    ),
  },
  {
    key: "universe",
    title: "你偏好哪些交易品种？",
    hint: "多个品种都可以表示不限制品种。",
    options: options(
      ["BTC、ETH 等主流币", "山寨币", "多个品种都可以"],
      ["主流资产", "其他加密资产", "不限制交易品种"],
      values.universe,
    ),
  },
];

const baseCopy: Omit<Copy, "questions"> = {
  title: "Find the right strategy",
  subtitle: "Seven preferences, one evidence-based comparison.",
  progress: "Question {{current}} of 7",
  back: "Back",
  reviewTitle: "Review your preferences",
  reviewHint:
    "Confirm these choices before AlgoRover computes the recommendation.",
  confirm: "Confirm and recommend",
  loading: "Comparing published strategy evidence…",
  retry: "Change answers",
  resultsTitle: "Your strategy matches",
  resultHint:
    "Compare the best fit with a relatively steadier and a more aggressive alternative.",
  view: {
    loading: "Loading your questionnaire…",
    runtimeNotReady: "AlgoRover is not running. Start it in the chat, then continue here.",
    reloadRequired: "AlgoRover was updated. Reload Codex to continue this questionnaire.",
    unavailable: "This questionnaire is no longer available. Open the questionnaire again in the chat.",
    legacy: "This questionnaire is from an earlier AlgoRover version and cannot be continued. Open the questionnaire again in the chat.",
    remote: "Open this conversation in Codex on your computer to continue this questionnaire.",
    readFailed: "Your questionnaire could not be loaded right now.",
    notApproved: "This card needs your permission to read the questionnaire. Choose \"Always allow\" in the permission prompt, then try again.",
    failureDetail: "Details: {{detail}}",
    useText: "Answer in the chat instead",
    useTextMessage: "The questionnaire card is not usable here. Please continue the strategy onboarding with text questions.",
    readOnly: "This questionnaire belongs to the original conversation.",
    continueHere: "Continue here",
    tryAgain: "Try again",
    changed: "This questionnaire changed elsewhere; showing its current state.",
  },
};

export const copies: Record<Locale, Copy> = {
  en: { ...baseCopy, questions: enQuestions },
  "zh-CN": {
    ...baseCopy,
    title: "查找合适的策略",
    subtitle: "完成七项偏好，再根据已发布证据进行比较。",
    progress: "第 {{current}} 题，共 7 题",
    back: "返回",
    reviewTitle: "确认你的偏好",
    reviewHint: "确认后，AlgoRover 才会计算正式推荐。",
    confirm: "确认并推荐",
    loading: "正在比较已发布策略证据…",
    retry: "修改答案",
    resultsTitle: "为你匹配的策略",
    resultHint: "比较最适合、相对更稳和相对更进取的三个选择。",
    view: {
      loading: "正在读取问卷…",
      runtimeNotReady: "AlgoRover 未运行，请在对话中启动后再继续。",
      reloadRequired: "AlgoRover 已更新，请重新加载 Codex 后继续本问卷。",
      unavailable: "此问卷已失效，请在对话中重新打开问卷。",
      legacy: "此问卷来自旧版 AlgoRover，无法继续，请在对话中重新打开问卷。",
      remote: "请在电脑上的 Codex 中继续此问卷。",
      readFailed: "暂时无法读取问卷。",
      notApproved: "卡片需要你的授权才能读取问卷。请在授权弹窗中选择“始终允许”，然后重试。",
      failureDetail: "详情：{{detail}}",
      useText: "改用文字问答",
      useTextMessage: "问卷卡片在这里无法使用，请改用文字提问完成策略引导。",
      readOnly: "此问卷属于原对话。",
      continueHere: "在这里继续",
      tryAgain: "重试",
      changed: "问卷已在别处更新，以下是当前状态。",
    },
    questions: zhQuestions,
  },
  "zh-TW": {
    ...baseCopy,
    title: "尋找合適的策略",
    subtitle: "完成七項偏好，再根據已發布證據進行比較。",
    progress: "第 {{current}} 題，共 7 題",
    back: "返回",
    reviewTitle: "確認你的偏好",
    reviewHint: "確認後，AlgoRover 才會計算正式推薦。",
    confirm: "確認並推薦",
    loading: "正在比較已發布策略證據…",
    retry: "修改答案",
    resultsTitle: "為你配對的策略",
    resultHint: "比較最適合、相對較穩和相對較積極的三個選擇。",
    view: {
      loading: "正在讀取問卷…",
      runtimeNotReady: "AlgoRover 未執行，請在對話中啟動後再繼續。",
      reloadRequired: "AlgoRover 已更新，請重新載入 Codex 後繼續本問卷。",
      unavailable: "此問卷已失效，請在對話中重新開啟問卷。",
      legacy: "此問卷來自舊版 AlgoRover，無法繼續，請在對話中重新開啟問卷。",
      remote: "請在電腦上的 Codex 中繼續此問卷。",
      readFailed: "暫時無法讀取問卷。",
      notApproved: "卡片需要你的授權才能讀取問卷。請在授權視窗中選擇「一律允許」，然後重試。",
      failureDetail: "詳情：{{detail}}",
      useText: "改用文字問答",
      useTextMessage: "問卷卡片在這裡無法使用，請改用文字提問完成策略引導。",
      readOnly: "此問卷屬於原對話。",
      continueHere: "在這裡繼續",
      tryAgain: "重試",
      changed: "問卷已在別處更新，以下是目前狀態。",
    },
    questions: zhQuestions,
  },
  ko: {
    ...baseCopy,
    title: "알맞은 전략 찾기",
    subtitle: "일곱 가지 선호를 선택하고 게시된 근거를 비교하세요.",
    progress: "7개 중 {{current}}번째 질문",
    back: "뒤로",
    reviewTitle: "선호 확인",
    reviewHint: "확인 후 AlgoRover이 추천을 계산합니다.",
    confirm: "확인하고 추천받기",
    loading: "게시된 전략 근거를 비교하는 중…",
    retry: "답변 변경",
    resultsTitle: "추천 전략",
    resultHint:
      "가장 적합한 전략과 더 안정적이거나 공격적인 대안을 비교하세요.",
    view: {
      loading: "설문을 불러오는 중…",
      runtimeNotReady: "AlgoRover이 실행 중이 아닙니다. 채팅에서 시작한 뒤 계속하세요.",
      reloadRequired: "AlgoRover이 업데이트되었습니다. Codex를 다시 불러온 뒤 이 설문을 계속하세요.",
      unavailable: "이 설문은 더 이상 사용할 수 없습니다. 채팅에서 설문을 다시 여세요.",
      legacy: "이 설문은 이전 AlgoRover 버전에서 만들어져 계속할 수 없습니다. 채팅에서 설문을 다시 여세요.",
      remote: "컴퓨터의 Codex에서 이 설문을 계속하세요.",
      readFailed: "지금은 설문을 불러올 수 없습니다.",
      notApproved: "이 카드가 설문을 읽으려면 허용이 필요합니다. 권한 창에서 '항상 허용'을 선택한 뒤 다시 시도하세요.",
      failureDetail: "세부 정보: {{detail}}",
      useText: "채팅에서 답하기",
      useTextMessage: "여기에서는 설문 카드를 사용할 수 없습니다. 텍스트 질문으로 전략 온보딩을 계속해 주세요.",
      readOnly: "이 설문은 원래 대화에 속해 있습니다.",
      continueHere: "여기에서 계속",
      tryAgain: "다시 시도",
      changed: "다른 곳에서 설문이 변경되어 현재 상태를 표시합니다.",
    },
    questions: enQuestions,
  },
};

export const answerKeys = Object.keys(values) as AnswerKey[];

export function isLocale(value: unknown): value is Locale {
  return isUiLocale(value);
}

export function isProfile(value: unknown): value is Profile {
  return value === "live";
}

export function validAnswers(value: unknown): value is Answers {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const row = value as Record<string, unknown>;
  return Object.keys(row).every((key) => answerKeys.includes(key as AnswerKey));
}
