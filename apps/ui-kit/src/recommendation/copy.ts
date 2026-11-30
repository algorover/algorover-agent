import { fill, type UiLocale } from "../locale";

/**
 * The words of a recommendation card, the same in Dashboard and in the in-chat card (ADR 0021).
 * Reason, trade-off and warning codes come from the Marketplace recommendation contract.
 */
type CardCopy = {
  score: string;
  evidence: string;
  tradeoffs: string;
  capacityDisclaimer: string;
  roles: Record<"best_fit" | "safer" | "more_aggressive", string>;
  returnAnnualized: string;
  /** `return_pct` covers the evidence window; only `annualized_return_pct` is annualized. */
  returnWindow: string;
  drawdown: string;
  sharpe: string;
  moreEvidence: string;
};

export const recommendationCardCopy: Record<UiLocale, CardCopy> = {
  en: {
    score: "Match {{score}}/100",
    evidence: "Why it matches",
    tradeoffs: "Trade-offs",
    capacityDisclaimer: "Capacity is a publisher estimate, not a guarantee.",
    roles: {
      best_fit: "Best fit",
      safer: "Relatively steadier",
      more_aggressive: "More aggressive",
    },
    returnAnnualized: "Return (annualized)",
    returnWindow: "Return (evidence window)",
    drawdown: "Max drawdown",
    sharpe: "Sharpe",
    moreEvidence: "More evidence",
  },
  "zh-CN": {
    score: "匹配度 {{score}}/100",
    evidence: "匹配依据",
    tradeoffs: "需要权衡",
    capacityDisclaimer: "容量为发布者估算，并非保证。",
    roles: {
      best_fit: "最适合",
      safer: "相对更稳",
      more_aggressive: "相对更进取",
    },
    returnAnnualized: "收益率（年化）",
    returnWindow: "收益率（证据窗口）",
    drawdown: "最大回撤",
    sharpe: "夏普率",
    moreEvidence: "更多证据",
  },
  "zh-TW": {
    score: "配對度 {{score}}/100",
    evidence: "配對依據",
    tradeoffs: "需要權衡",
    capacityDisclaimer: "容量為發布者估算，並非保證。",
    roles: {
      best_fit: "最適合",
      safer: "相對較穩",
      more_aggressive: "相對較積極",
    },
    returnAnnualized: "報酬率（年化）",
    returnWindow: "報酬率（證據期間）",
    drawdown: "最大回撤",
    sharpe: "夏普率",
    moreEvidence: "更多證據",
  },
  ko: {
    score: "적합도 {{score}}/100",
    evidence: "추천 근거",
    tradeoffs: "고려할 점",
    capacityDisclaimer: "용량은 게시자 추정치이며 보장되지 않습니다.",
    roles: {
      best_fit: "가장 적합",
      safer: "상대적으로 안정적",
      more_aggressive: "더 공격적",
    },
    returnAnnualized: "수익률(연환산)",
    returnWindow: "수익률(근거 기간)",
    drawdown: "최대 낙폭",
    sharpe: "샤프",
    moreEvidence: "추가 근거",
  }
};

const englishCodes: Record<string, string> = {
  PROFIT_STYLE_PRIMARY_MATCHED: "Primary profit style matches",
  PROFIT_STYLE_SECONDARY_MATCHED: "Profit style is supported",
  HOLDING_PERIOD_MATCHED: "Holding period matches",
  HOLDING_PERIOD_ADJACENT: "Holding period is close",
  PAIN_POINT_LOW_EXPOSURE: "Lower exposure to your main pain point",
  DRAWDOWN_WITHIN_PREFERENCE: "Historical drawdown is within your preference",
  DIRECTION_MATCHED: "Trading direction is compatible",
  LEVERAGE_HEADROOM: "Leverage has headroom",
  UNIVERSE_MATCHED: "Trading universe matches",
  CAPACITY_COVERS_ALLOCATION: "Estimated capacity covers the allocation",
  EVIDENCE_HIGH_QUALITY: "Evidence exceeds the minimum sample",
  PROFIT_STYLE_NOT_MATCHED: "Profit style differs",
  HOLDING_PERIOD_DIFFERENT: "Holding period differs",
  LOSS_STREAK_ABOVE_PREFERENCE: "Loss streaks may be higher than preferred",
  INACTIVITY_ABOVE_PREFERENCE: "Inactive periods may be longer than preferred",
  TAIL_LOSS_ABOVE_PREFERENCE: "Tail losses may be higher than preferred",
  DRAWDOWN_ABOVE_PREFERENCE: "Historical drawdown exceeds the preference",
  DIRECTION_PARTIAL_MATCH: "Trading direction is only partly aligned",
  LEVERAGE_NEAR_LIMIT: "Required leverage is near your limit",
  UNIVERSE_PARTIAL_MATCH: "Trading universe only partly matches",
  UNIVERSE_NOT_MATCHED: "Trading universe differs",
  MINIMUM_EVIDENCE_SAMPLE: "Evidence meets only the minimum sample",
  BACKTEST_NOT_FUTURE_PERFORMANCE: "Backtests do not predict future performance",
  PUBLISHER_ESTIMATED_CAPACITY: "Capacity is estimated by the publisher",
  LIMITED_ROLE_DIFFERENTIATION: "Available roles have limited differentiation",
}

const chineseCodes: Record<string, string> = {
  PROFIT_STYLE_PRIMARY_MATCHED: "主要盈利方式匹配",
  PROFIT_STYLE_SECONDARY_MATCHED: "策略支持偏好的盈利方式",
  HOLDING_PERIOD_MATCHED: "持有周期匹配",
  HOLDING_PERIOD_ADJACENT: "持有周期接近",
  PAIN_POINT_LOW_EXPOSURE: "对最关注风险的暴露较低",
  DRAWDOWN_WITHIN_PREFERENCE: "历史回撤在偏好范围内",
  DIRECTION_MATCHED: "交易方向兼容",
  LEVERAGE_HEADROOM: "杠杆留有余量",
  UNIVERSE_MATCHED: "交易品种匹配",
  CAPACITY_COVERS_ALLOCATION: "估算容量覆盖投入资金",
  EVIDENCE_HIGH_QUALITY: "证据样本高于最低要求",
  PROFIT_STYLE_NOT_MATCHED: "盈利方式存在差异",
  HOLDING_PERIOD_DIFFERENT: "持有周期存在差异",
  LOSS_STREAK_ABOVE_PREFERENCE: "连续亏损可能高于偏好",
  INACTIVITY_ABOVE_PREFERENCE: "无交易空窗可能较长",
  TAIL_LOSS_ABOVE_PREFERENCE: "尾部损失可能高于偏好",
  DRAWDOWN_ABOVE_PREFERENCE: "历史回撤高于偏好",
  DIRECTION_PARTIAL_MATCH: "交易方向仅部分匹配",
  LEVERAGE_NEAR_LIMIT: "所需杠杆接近上限",
  UNIVERSE_PARTIAL_MATCH: "交易品种仅部分匹配",
  UNIVERSE_NOT_MATCHED: "交易品种存在差异",
  MINIMUM_EVIDENCE_SAMPLE: "证据仅达到最低样本要求",
  BACKTEST_NOT_FUTURE_PERFORMANCE: "回测不代表未来表现",
  PUBLISHER_ESTIMATED_CAPACITY: "容量由发布者估算",
  LIMITED_ROLE_DIFFERENTIATION: "可用角色的差异有限",
}

const traditionalCodes: Record<string, string> = {
  PROFIT_STYLE_PRIMARY_MATCHED: "主要獲利方式相符",
  PROFIT_STYLE_SECONDARY_MATCHED: "策略支援偏好的獲利方式",
  HOLDING_PERIOD_MATCHED: "持有週期相符",
  HOLDING_PERIOD_ADJACENT: "持有週期接近",
  PAIN_POINT_LOW_EXPOSURE: "對最關注風險的暴露較低",
  DRAWDOWN_WITHIN_PREFERENCE: "歷史回撤在偏好範圍內",
  DIRECTION_MATCHED: "交易方向相容",
  LEVERAGE_HEADROOM: "槓桿留有餘裕",
  UNIVERSE_MATCHED: "交易品種相符",
  CAPACITY_COVERS_ALLOCATION: "估算容量涵蓋投入資金",
  EVIDENCE_HIGH_QUALITY: "證據樣本高於最低要求",
  PROFIT_STYLE_NOT_MATCHED: "獲利方式存在差異",
  HOLDING_PERIOD_DIFFERENT: "持有週期存在差異",
  LOSS_STREAK_ABOVE_PREFERENCE: "連續虧損可能高於偏好",
  INACTIVITY_ABOVE_PREFERENCE: "無交易空窗可能較長",
  TAIL_LOSS_ABOVE_PREFERENCE: "尾部損失可能高於偏好",
  DRAWDOWN_ABOVE_PREFERENCE: "歷史回撤高於偏好",
  DIRECTION_PARTIAL_MATCH: "交易方向僅部分相符",
  LEVERAGE_NEAR_LIMIT: "所需槓桿接近上限",
  UNIVERSE_PARTIAL_MATCH: "交易品種僅部分相符",
  UNIVERSE_NOT_MATCHED: "交易品種存在差異",
  MINIMUM_EVIDENCE_SAMPLE: "證據僅達到最低樣本要求",
  BACKTEST_NOT_FUTURE_PERFORMANCE: "回測不代表未來表現",
  PUBLISHER_ESTIMATED_CAPACITY: "容量由發布者估算",
  LIMITED_ROLE_DIFFERENTIATION: "可用角色的差異有限",
}

const koreanCodes: Record<string, string> = {
  PROFIT_STYLE_PRIMARY_MATCHED: "주요 수익 방식이 일치합니다",
  PROFIT_STYLE_SECONDARY_MATCHED: "선호 수익 방식을 지원합니다",
  HOLDING_PERIOD_MATCHED: "보유 기간이 일치합니다",
  HOLDING_PERIOD_ADJACENT: "보유 기간이 비슷합니다",
  PAIN_POINT_LOW_EXPOSURE: "가장 우려하는 위험에 대한 노출이 낮습니다",
  DRAWDOWN_WITHIN_PREFERENCE: "과거 낙폭이 선호 범위 안입니다",
  DIRECTION_MATCHED: "거래 방향이 호환됩니다",
  LEVERAGE_HEADROOM: "레버리지 여유가 있습니다",
  UNIVERSE_MATCHED: "거래 대상이 일치합니다",
  CAPACITY_COVERS_ALLOCATION: "추정 용량이 배정액을 충족합니다",
  EVIDENCE_HIGH_QUALITY: "근거 표본이 최소 기준을 넘습니다",
  PROFIT_STYLE_NOT_MATCHED: "수익 방식이 다릅니다",
  HOLDING_PERIOD_DIFFERENT: "보유 기간이 다릅니다",
  LOSS_STREAK_ABOVE_PREFERENCE: "연속 손실이 선호보다 클 수 있습니다",
  INACTIVITY_ABOVE_PREFERENCE: "비활성 기간이 선호보다 길 수 있습니다",
  TAIL_LOSS_ABOVE_PREFERENCE: "꼬리 손실이 선호보다 클 수 있습니다",
  DRAWDOWN_ABOVE_PREFERENCE: "과거 낙폭이 선호 범위를 넘습니다",
  DIRECTION_PARTIAL_MATCH: "거래 방향이 일부만 일치합니다",
  LEVERAGE_NEAR_LIMIT: "필요 레버리지가 한도에 가깝습니다",
  UNIVERSE_PARTIAL_MATCH: "거래 대상이 일부만 일치합니다",
  UNIVERSE_NOT_MATCHED: "거래 대상이 다릅니다",
  MINIMUM_EVIDENCE_SAMPLE: "근거가 최소 표본 기준만 충족합니다",
  BACKTEST_NOT_FUTURE_PERFORMANCE: "백테스트는 미래 성과를 예측하지 않습니다",
  PUBLISHER_ESTIMATED_CAPACITY: "용량은 게시자가 추정했습니다",
  LIMITED_ROLE_DIFFERENTIATION: "사용 가능한 역할의 차이가 제한적입니다",
}

const codeCopy: Record<UiLocale, Record<string, string>> = {
  en: englishCodes,
  "zh-CN": chineseCodes,
  "zh-TW": traditionalCodes,
  ko: koreanCodes,
};

export const recommendationCodeLabel = (locale: UiLocale, code: string): string =>
  codeCopy[locale][code] ?? englishCodes[code] ?? code;

const detailCopy: Record<UiLocale, Record<string, string>> = {
  en: {
    holding: "Median holding",
    trades: "Trades / 30d",
    streak: "Max loss streak",
    worst: "Worst trade",
    direction: "Direction",
    leverage: "Required leverage",
    capacity: "Estimated capacity",
    capacitySource: "Publisher estimate",
    window: "Evidence window",
    sample: "Closed positions",
    evidenceStatus: "Evidence status",
    recommendable: "Recommendable (90 days, ≥30 positions)",
    minutes: "{{value}} min",
  },
  "zh-CN": {
    holding: "持仓中位数",
    trades: "每 30 天交易",
    streak: "最大连续亏损",
    worst: "最差单笔",
    direction: "交易方向",
    leverage: "所需杠杆",
    capacity: "估算容量",
    capacitySource: "发布者估算",
    window: "证据窗口",
    sample: "已平仓仓位",
    evidenceStatus: "证据状态",
    recommendable: "可推荐（90 天，至少 30 个仓位）",
    minutes: "{{value}} 分钟",
  },
  "zh-TW": {
    holding: "持倉中位數",
    trades: "每 30 天交易",
    streak: "最大連續虧損",
    worst: "最差單筆",
    direction: "交易方向",
    leverage: "所需槓桿",
    capacity: "估算容量",
    capacitySource: "發布者估算",
    window: "證據期間",
    sample: "已平倉部位",
    evidenceStatus: "證據狀態",
    recommendable: "可推薦（90 天，至少 30 個部位）",
    minutes: "{{value}} 分鐘",
  },
  ko: {
    holding: "중앙 보유 시간",
    trades: "30일 거래 수",
    streak: "최대 연속 손실",
    worst: "최악 단일 거래",
    direction: "거래 방향",
    leverage: "필요 레버리지",
    capacity: "추정 용량",
    capacitySource: "게시자 추정",
    window: "근거 기간",
    sample: "청산 포지션",
    evidenceStatus: "근거 상태",
    recommendable: "추천 가능(90일, 포지션 30개 이상)",
    minutes: "{{value}}분",
  },
}

export const recommendationDetailLabel = (locale: UiLocale, key: string, value?: string | number): string =>
  fill(detailCopy[locale][key] ?? detailCopy.en[key] ?? key, { value });

const valueCopy: Record<UiLocale, Record<string, string>> = {
  en: {
    conservative: "Conservative",
    balanced: "Balanced",
    aggressive: "Aggressive",
    long: "Long",
    long_only: "Long only",
    long_short: "Long and short",
    market_neutral: "Market neutral",
  },
  ko: {
    conservative: "보수적",
    balanced: "균형형",
    aggressive: "공격적",
    long: "롱",
    long_only: "롱 전용",
    long_short: "롱·숏",
    market_neutral: "시장 중립",
  },
  "zh-CN": {
    conservative: "保守",
    balanced: "均衡",
    aggressive: "进取",
    long: "做多",
    long_only: "只做多",
    long_short: "多空",
    market_neutral: "市场中性",
  },
  "zh-TW": {
    conservative: "保守",
    balanced: "均衡",
    aggressive: "積極",
    long: "做多",
    long_only: "只做多",
    long_short: "多空",
    market_neutral: "市場中立",
  },
}

export const recommendationValueLabel = (locale: UiLocale, value: string): string =>
  valueCopy[locale][value] ?? value;

const recommendationErrors: Record<UiLocale, Record<string, string>> = {
  en: {
    CATALOG_COVERAGE_INSUFFICIENT:
      "Not enough matching strategies are available yet. More strategies are coming; you can also adjust your trading mode or allocation and try again.",
    INVALID_ARGUMENT: "Some choices are invalid. Go back and review your answers.",
    RATE_LIMITED: "Too many recommendation requests. Try again later.",
    SERVICE_UNAVAILABLE: "The recommendation service is temporarily unavailable. Try again later.",
    AUTH_SERVICE_UNAVAILABLE: "The sign-in service is temporarily unavailable. Try again later.",
  },
  "zh-CN": {
    CATALOG_COVERAGE_INSUFFICIENT: "暂未找到足够匹配的策略，更多策略敬请期待。您也可以调整交易模式或资金档位后重试。",
    INVALID_ARGUMENT: "部分选择无效，请返回检查答案。",
    RATE_LIMITED: "推荐请求过于频繁，请稍后重试。",
    SERVICE_UNAVAILABLE: "推荐服务暂时不可用，请稍后重试。",
    AUTH_SERVICE_UNAVAILABLE: "登录服务暂时不可用，请稍后重试。",
  },
  "zh-TW": {
    CATALOG_COVERAGE_INSUFFICIENT: "暫未找到足夠符合條件的策略，更多策略敬請期待。您也可以調整交易模式或資金級距後再試。",
    INVALID_ARGUMENT: "部分選擇無效，請返回檢查答案。",
    RATE_LIMITED: "推薦要求過於頻繁，請稍後再試。",
    SERVICE_UNAVAILABLE: "推薦服務暫時無法使用，請稍後再試。",
    AUTH_SERVICE_UNAVAILABLE: "登入服務暫時無法使用，請稍後再試。",
  },
  ko: {
    CATALOG_COVERAGE_INSUFFICIENT:
      "아직 충분한 수의 맞는 전략을 찾지 못했습니다. 더 많은 전략이 곧 제공됩니다. 거래 방식이나 투자 금액 구간을 조정해 다시 시도할 수도 있습니다.",
    INVALID_ARGUMENT: "일부 선택이 올바르지 않습니다. 답변을 다시 확인하세요.",
    RATE_LIMITED: "추천 요청이 너무 많습니다. 잠시 후 다시 시도하세요.",
    SERVICE_UNAVAILABLE: "추천 서비스를 일시적으로 사용할 수 없습니다. 나중에 다시 시도하세요.",
    AUTH_SERVICE_UNAVAILABLE: "로그인 서비스를 일시적으로 사용할 수 없습니다. 나중에 다시 시도하세요.",
  },
}

const recommendationFallbackError: Record<UiLocale, string> = {
  en: "We couldn't complete this recommendation. Please try again later.",
  "zh-CN": "本次推荐暂未完成，请稍后重试。",
  "zh-TW": "本次推薦暫未完成，請稍後再試。",
  ko: "이번 추천을 완료하지 못했습니다. 잠시 후 다시 시도하세요.",
};

export function recommendationErrorLabel(locale: UiLocale, code: string | null | undefined): string {
  const key = typeof code === "string" ? code.toUpperCase() : "";
  return Object.hasOwn(recommendationErrors[locale], key) ? recommendationErrors[locale][key] : recommendationFallbackError[locale];
}
