import { formatDecimal, formatFraction, formatPercentValue, marketName } from "../format";
import { fill, type UiLocale } from "../locale";

/**
 * The facts of a trading start as the engine froze them (`details.kind = trading_prepared_intent`
 * on a Host confirmation). The Dashboard dialog and the in-chat card list exactly these, in the
 * same words (ADR 0021): what the user confirms is the engine's intent, not the page's own idea.
 */
export type PreparedIntent = {
  prepared_ref?: string | null;
  mode?: string | null;
  venue?: string | null;
  expires_at?: string | null;
  summary?: Record<string, unknown> | null;
  plan?: {
    instruments?: ReadonlyArray<{
      instrument_id?: string | null;
      bar_types?: readonly string[] | null;
      leverage?: number | null;
      leverage_control?: string | null;
    }> | null;
    max_total_exposure_fraction?: number | null;
    order_fraction?: number | null;
    max_equivalent_leverage?: number | null;
    starting_capital_policy?: string | null;
    notices?: ReadonlyArray<{ code?: string | null; parameters?: Record<string, unknown> | null }> | null;
    /** The package's multi-market declaration as resolved for this start; absent without one. */
    multi_market?: { signal_instruments?: readonly string[] | null; opening_requires?: string | null } | null;
  } | null;
};

export type PreparedFactKey =
  | "strategy" | "configuration" | "basePreset" | "venue" | "mode" | "wallet" | "signer" | "subaccount" | "instruments" | "signalMarkets" | "openingRule" | "barTypes" | "leverage" | "maxExposure" | "startingCapital" | "evidence";
export type PreparedFact = { key: PreparedFactKey; label: string; value: string };
/** `safety`: the API key advice every start shows; `live`: real funds trade. */
export type PreparedFacts = { facts: PreparedFact[]; warnings: string[]; live: boolean; safety: string };

/**
 * The newest local backtest of the same strategy, which the Host puts beside a start's frozen
 * intent (`details.evidence`, ADR 0022). A reference, not a forecast.
 */
export type StartEvidence = {
  run_ref?: string | null;
  preset?: string | null;
  /** The exchange the backtest simulated; it may differ from the exchange the start runs on. */
  venue?: string | null;
  metrics?: { return_pct?: number; annualized_return_pct?: number; max_drawdown_pct?: number; sharpe?: number } | null;
};

type Copy = {
  facts: Record<PreparedFactKey, string>;
  /** `opening_requires: all_markets`: what the user agrees to when one market is restricted. */
  allMarkets: string;
  startingCapital: Record<string, string>;
  notices: Record<string, string>;
  mode: Record<"demo" | "live", string>;
  evidence: string;
  evidenceVenue: string;
  evidenceVenueMismatch: string;
  apiKey: string;
};

const copies: Record<UiLocale, Copy> = {
  en: {
    facts: { strategy: "Strategy", configuration: "Configuration", basePreset: "Base preset", venue: "Exchange", mode: "Mode", wallet: "Account wallet", signer: "Signing wallet", subaccount: "Subaccount", instruments: "Markets", signalMarkets: "Signal only (never traded)", openingRule: "Opening rule", barTypes: "Bars",
      leverage: "Order multiplier", maxExposure: "Max total exposure", startingCapital: "Starting capital", evidence: "Latest local backtest" },
    startingCapital: { exchange_account_total_at_start_v1: "Total balance of the exchange account when the strategy starts" },
    notices: {
      leverage_venue_account: "Leverage follows the {{venue}} account setting; AlgoRover cannot set or verify it.",
      leverage_unverified: "Leverage is set when connecting, but {{venue}} does not confirm it.",
      cash_account_order_multiplier: "{{venue}} trades from a cash spot account that cannot borrow, so leverage is 1×. The order multiplier {{multiplier}}× only scales order size; an order larger than the free balance is rejected by the exchange.",
      position_mode_unverified: "AlgoRover cannot read whether the {{venue}} account is one-way or hedge. If it does not match this strategy, the exchange rejects the order.",
      order_lookup_unverified: "{{venue}} order lookup has not been verified. If an order's status cannot be confirmed, AlgoRover never resends it; the market stays reduce-only until the status is known.",
    },
    allMarkets: "No new position on any market while one of them is restricted (stale data, unresolved order, halt)",
    mode: { demo: "Demo", live: "Live" },
    evidence: "Return over its window {{return}} · max drawdown {{drawdown}} · Sharpe {{sharpe}} (historical, not a forecast)",
    evidenceVenue: "Backtest exchange: {{venue}}",
    evidenceVenueMismatch: "Backtested on {{venue}}, not on {{runVenue}} (this run's exchange): this is not a {{runVenue}} result",
    apiKey: "Use an exchange API key without withdrawal permission; AlgoRover never needs to withdraw.",
  },
  "zh-CN": {
    facts: { strategy: "策略", configuration: "配置", basePreset: "基础预设", venue: "交易所", mode: "模式", wallet: "账户钱包地址", signer: "签名钱包地址", subaccount: "子账户", instruments: "市场", signalMarkets: "只看行情（不交易）", openingRule: "开仓规则", barTypes: "K 线",
      leverage: "下单倍数", maxExposure: "最大总敞口", startingCapital: "初始资金", evidence: "最近一次本地回测" },
    startingCapital: { exchange_account_total_at_start_v1: "策略启动时交易所账户的总余额" },
    notices: {
      leverage_venue_account: "杠杆沿用 {{venue}} 账户的设置，AlgoRover 无法设置或核对。",
      leverage_unverified: "杠杆在连接时设置，但 {{venue}} 不回报确认。",
      cash_account_order_multiplier: "{{venue}} 是现货现金账户，不能借款，实际杠杆为 1 倍。下单倍数 {{multiplier}}× 只放大每笔下单金额；超过可用余额的订单会被交易所拒绝。",
      position_mode_unverified: "无法读取 {{venue}} 账户当前是单向还是双向。若与本策略要求不符，交易所会在下单时拒绝。",
      order_lookup_unverified: "{{venue}} 的订单查询尚未验证。订单状态无法确认时，AlgoRover 不会重发订单，该标的会保持只减仓，直到状态明确。",
    },
    allMarkets: "任何一个市场受限（行情过期、订单结果未知、暂停）时，所有市场都不开新仓",
    mode: { demo: "模拟盘", live: "实盘" },
    evidence: "回测窗口收益 {{return}} · 最大回撤 {{drawdown}} · 夏普 {{sharpe}}（历史模拟，不代表未来）",
    evidenceVenue: "回测交易所：{{venue}}",
    evidenceVenueMismatch: "回测在 {{venue}} 上运行，与本次运行的 {{runVenue}} 不同：这不是 {{runVenue}} 的回测结果",
    apiKey: "请使用没有提现权限的交易所 API Key；AlgoRover 从不需要提现。",
  },
  "zh-TW": {
    facts: { strategy: "策略", configuration: "配置", basePreset: "基礎預設", venue: "交易所", mode: "模式", wallet: "帳戶錢包地址", signer: "簽名錢包地址", subaccount: "子帳戶", instruments: "市場", signalMarkets: "只看行情（不交易）", openingRule: "開倉規則", barTypes: "K 線",
      leverage: "下單倍數", maxExposure: "最大總曝險", startingCapital: "初始資金", evidence: "最近一次本機回測" },
    startingCapital: { exchange_account_total_at_start_v1: "策略啟動時交易所帳戶的總餘額" },
    notices: {
      leverage_venue_account: "槓桿沿用 {{venue}} 帳戶的設定，AlgoRover 無法設定或核對。",
      leverage_unverified: "槓桿在連線時設定，但 {{venue}} 不回報確認。",
      cash_account_order_multiplier: "{{venue}} 是現貨現金帳戶，不能借款，實際槓桿為 1 倍。下單倍數 {{multiplier}}× 只放大每筆下單金額；超過可用餘額的訂單會被交易所拒絕。",
      position_mode_unverified: "無法讀取 {{venue}} 帳戶目前是單向還是雙向。若與本策略要求不符，交易所會在下單時拒絕。",
      order_lookup_unverified: "{{venue}} 的訂單查詢尚未驗證。訂單狀態無法確認時，AlgoRover 不會重發訂單，該標的會保持只減倉，直到狀態明確。",
    },
    allMarkets: "任何一個市場受限（行情過期、訂單結果未知、暫停）時，所有市場都不開新倉",
    mode: { demo: "模擬盤", live: "實盤" },
    evidence: "回測窗口報酬 {{return}} · 最大回撤 {{drawdown}} · 夏普 {{sharpe}}（歷史模擬，不代表未來）",
    evidenceVenue: "回測交易所：{{venue}}",
    evidenceVenueMismatch: "回測在 {{venue}} 上執行，與本次運行的 {{runVenue}} 不同：這不是 {{runVenue}} 的回測結果",
    apiKey: "請使用沒有提現權限的交易所 API Key；AlgoRover 從不需要提現。",
  },
  ko: {
    facts: { strategy: "전략", configuration: "구성", basePreset: "기반 프리셋", venue: "거래소", mode: "모드", wallet: "계정 지갑 주소", signer: "서명 지갑 주소", subaccount: "하위 계정", instruments: "마켓", signalMarkets: "시세 참고 전용 (거래 안 함)", openingRule: "진입 규칙", barTypes: "봉",
      leverage: "주문 배수", maxExposure: "최대 총 노출", startingCapital: "시작 자본", evidence: "최근 로컬 백테스트" },
    startingCapital: { exchange_account_total_at_start_v1: "전략 시작 시점의 거래소 계정 총잔고" },
    notices: {
      leverage_venue_account: "레버리지는 {{venue}} 계정 설정을 따르며 AlgoRover이 설정하거나 확인할 수 없습니다.",
      leverage_unverified: "레버리지는 연결할 때 설정되지만 {{venue}}가 확인해 주지 않습니다.",
      cash_account_order_multiplier: "{{venue}}는 차입할 수 없는 현물 현금 계정이므로 레버리지는 1배입니다. 주문 배수 {{multiplier}}×는 주문 금액만 키우며, 사용 가능 잔고를 넘는 주문은 거래소가 거절합니다.",
      position_mode_unverified: "{{venue}} 계정이 단방향인지 양방향인지 읽을 수 없습니다. 전략과 다르면 거래소가 주문을 거절합니다.",
      order_lookup_unverified: "{{venue}}의 주문 조회는 아직 검증되지 않았습니다. 주문 상태를 확인할 수 없으면 AlgoRover은 주문을 다시 보내지 않으며, 상태가 확인될 때까지 해당 종목은 감소 전용으로 유지됩니다.",
    },
    allMarkets: "마켓 하나라도 제한되면(시세 지연, 미확인 주문, 일시중지) 모든 마켓에서 신규 진입을 하지 않습니다",
    mode: { demo: "데모", live: "라이브" },
    evidence: "기간 수익률 {{return}} · 최대 낙폭 {{drawdown}} · 샤프 {{sharpe}} (과거 시뮬레이션, 미래 예측 아님)",
    evidenceVenue: "백테스트 거래소: {{venue}}",
    evidenceVenueMismatch: "백테스트는 {{venue}}에서 실행되었으며 이번 실행의 {{runVenue}}와(과) 다릅니다: {{runVenue}}의 결과가 아닙니다",
    apiKey: "출금 권한이 없는 거래소 API 키를 사용하세요. AlgoRover은 출금이 필요 없습니다.",
  },
};

const record = (value: unknown): Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const text = (value: unknown): string => (typeof value === "string" || typeof value === "number" ? String(value) : "");
const texts = (value: unknown): string[] => (Array.isArray(value) ? value.map(text).filter(Boolean) : []);

export function preparedIntentOf(details: unknown): PreparedIntent | null {
  const value = record(details);
  return value.kind === "trading_prepared_intent" && value.prepared !== null && typeof value.prepared === "object"
    ? value.prepared as PreparedIntent : null;
}

export function startEvidenceOf(details: unknown): StartEvidence | null | undefined {
  const value = record(details);
  if (value.kind !== "trading_prepared_intent" || !("evidence" in value)) return undefined;
  return value.evidence !== null && typeof value.evidence === "object" ? value.evidence as StartEvidence : null;
}

export function preparedConfigurationName(prepared: PreparedIntent): string {
  const summary = record(prepared.summary);
  const configuration = record(summary.configuration);
  const name = text(configuration.name);
  if (!name) return text(summary.preset);
  return typeof configuration.revision === "number" && configuration.revision > 0 ? `${name} r${configuration.revision}` : name;
}

export function preparedIntentFacts(prepared: PreparedIntent, options: {
  locale: UiLocale; strategyName?: string; evidence?: StartEvidence | null;
}): PreparedFacts {
  const copy = copies[options.locale];
  const summary = record(prepared.summary);
  const account = record(summary.dydx_account);
  const plan = prepared.plan ?? null;
  const instruments = Array.isArray(plan?.instruments) ? plan.instruments.map(record) : [];
  const mode = text(prepared.mode);
  const venue = text(prepared.venue ?? summary.venue);
  const multiplier = summary.order_multiplier;
  const leverage = typeof multiplier === "number" && Number.isFinite(multiplier) && multiplier > 0
    ? `${text(multiplier)}×` : "";
  const policy = text(plan?.starting_capital_policy);
  const strategy = options.strategyName
    ? [options.strategyName, text(summary.version)].filter(Boolean).join(" ")
    : text(summary.display_name) || [text(summary.strategy), text(summary.version)].filter(Boolean).join(" ");
  const savedName = text(record(summary.configuration).name);
  const values: Array<[PreparedFactKey, string]> = [
    ["strategy", strategy],
    ["configuration", preparedConfigurationName(prepared)],
    ["basePreset", savedName && text(summary.preset) !== savedName ? text(summary.preset) : ""],
    ["venue", venue],
    ["mode", mode === "demo" || mode === "live" ? copy.mode[mode] : mode],
    ["wallet", text(account.wallet_address)],
    ["signer", text(account.signer_address)],
    ["subaccount", text(account.subaccount)],
    ["instruments", (instruments.length ? instruments.map((item) => text(item.instrument_id)) : texts(summary.instruments)).map(marketName).join(" · ")],
    ["signalMarkets", texts(plan?.multi_market?.signal_instruments).map(marketName).join(" · ")],
    ["openingRule", plan?.multi_market?.opening_requires === "all_markets" ? copy.allMarkets : ""],
    ["barTypes", (instruments.length ? instruments.flatMap((item) => texts(item.bar_types)) : texts(summary.bar_types)).join(" · ")],
    ["leverage", leverage],
    ["maxExposure", formatFraction(
      typeof plan?.max_total_exposure_fraction === "number" ? plan.max_total_exposure_fraction : summary.max_total_exposure_fraction as number | undefined,
      options.locale)],
    ["startingCapital", policy ? copy.startingCapital[policy] ?? policy : ""],
    ["evidence", evidenceText(options.evidence, copy, venue)],
  ];
  const warnings = (Array.isArray(plan?.notices) ? plan.notices : []).map((notice) => {
    const code = text(notice?.code);
    const parameters = record(notice?.parameters);
    return copy.notices[code] ? fill(copy.notices[code], { venue: text(parameters.venue) || venue, ...stringValues(parameters) }) : code;
  }).filter(Boolean);
  return {
    facts: values.filter(([, value]) => value).map(([key, value]) => ({ key, label: copy.facts[key], value })),
    warnings,
    live: mode === "live",
    safety: copy.apiKey,
  };
}

function evidenceText(evidence: StartEvidence | null | undefined, copy: Copy, runVenue: string): string {
  if (!evidence) return "";
  const metrics = evidence.metrics ?? {};
  const line = fill(copy.evidence, { return: formatPercentValue(metrics.return_pct), drawdown: formatPercentValue(metrics.max_drawdown_pct), sharpe: formatDecimal(metrics.sharpe) });
  const venue = text(evidence.venue).trim().toUpperCase();
  if (!venue) return line;
  const differs = runVenue !== "" && venue !== runVenue.trim().toUpperCase();
  return `${line} · ${fill(differs ? copy.evidenceVenueMismatch : copy.evidenceVenue, { venue, runVenue: runVenue.trim().toUpperCase() })}`;
}

function stringValues(values: Record<string, unknown>): Record<string, string> {
  return Object.fromEntries(Object.entries(values).map(([key, value]) => [key, text(value)]).filter(([, value]) => value));
}
