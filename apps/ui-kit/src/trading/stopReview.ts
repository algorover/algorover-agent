import { EMPTY_VALUE, formatDecimal, formatExactDecimal, marketName } from "../format";
import type { UiLocale } from "../locale";
import { formatQuantity } from "../quantity";

/**
 * What a stop, halt or flatten will touch, read by the Host just before the user decides
 * (`details.kind = trading_stop_review` on a confirmation, ADR 0022). The Dashboard dialog and the
 * in-chat cards list the same positions and orders in the same words.
 */
export type StopReview = {
  operation: "stop" | "halt" | "flatten";
  stop_policy?: "keep" | "flatten" | null;
  venue?: string | null;
  mode?: string | null;
  instance?: { instance_id?: string | null; display_name?: string | null; actual_reason?: string | null } | null;
  instrument_id?: string | null;
  positions: ReadonlyArray<Record<string, unknown>>;
  open_orders: ReadonlyArray<Record<string, unknown>>;
  prices_known?: boolean;
  complete?: boolean;
};

export type StopReviewFacts = {
  /** One sentence: what this command does and what it leaves. */
  effect: string;
  positions: string[];
  orders: string[];
  /** Read failures and missing prices: reasons to look at the Dashboard first. */
  warnings: string[];
  labels: { positions: string; orders: string; none: string };
  /** Whether money moves at market (closing positions). */
  closes: boolean;
};

type Copy = {
  effect: Record<"stop_keep" | "cancel_close" | "stop_flatten" | "halt" | "flatten", string>;
  positions: string;
  orders: string;
  none: string;
  unknown: string;
  side: Record<string, string>;
  reduceOnly: string;
  incomplete: string;
  pricesUnknown: string;
};

const copies: Record<UiLocale, Copy> = {
  en: {
    effect: {
      stop_keep: "Stops the strategy: no new orders and unfilled entry orders are cancelled. Positions and their protective orders stay and are still watched.",
      cancel_close: "The strategy has already stopped. Cancels the close orders the exchange is still holding; the positions stay. They show as kept once the exchange confirms the cancels.",
      stop_flatten: "Cancels the strategy's orders, closes all its positions at market (reduce-only), then stops.",
      halt: "Pauses new entries: opening orders are cancelled; positions and protective orders stay. Release the halt to continue.",
      flatten: "Closes this market's position at market (reduce-only) and cancels its orders.",
    },
    positions: "Positions", orders: "Open orders", none: "None", unknown: "Unknown",
    side: { long: "Long", short: "Short", buy: "Buy", sell: "Sell" },
    reduceOnly: "reduce-only",
    incomplete: "Part of the account could not be read just now; check the Dashboard before confirming.",
    pricesUnknown: "The strategy is not connected, so prices and unrealized P&L are not known.",
  },
  "zh-CN": {
    effect: {
      stop_keep: "停止策略：不再下新单，未成交的开仓单会撤销。现有持仓和它们的止盈止损单保留，仍会继续监控。",
      cancel_close: "策略已经停止。撤销交易所里尚未成交的平仓单，持仓保留；撤单经交易所确认后显示为持仓已保留。",
      stop_flatten: "撤销策略的挂单，按市价平掉它的全部持仓（只减仓），然后停止。",
      halt: "暂停开新仓：撤销开仓挂单，保留持仓和止盈止损单。解除暂停后继续。",
      flatten: "按市价平掉该市场的持仓（只减仓），并撤销它的挂单。",
    },
    positions: "持仓", orders: "挂单", none: "无", unknown: "未知",
    side: { long: "多", short: "空", buy: "买", sell: "卖" },
    reduceOnly: "只减仓",
    incomplete: "账户的部分信息暂时读取不到，确认前请先在 Dashboard 查看。",
    pricesUnknown: "策略未连接交易所，价格和未实现盈亏暂时未知。",
  },
  "zh-TW": {
    effect: {
      stop_keep: "停止策略：不再下新單，未成交的開倉單會撤銷。現有持倉和它們的停利停損單保留，仍會持續監控。",
      cancel_close: "策略已經停止。撤銷交易所裡尚未成交的平倉單，持倉保留；撤單經交易所確認後顯示為持倉已保留。",
      stop_flatten: "撤銷策略的掛單，以市價平掉它的全部持倉（只減倉），然後停止。",
      halt: "暫停開新倉：撤銷開倉掛單，保留持倉和停利停損單。解除暫停後繼續。",
      flatten: "以市價平掉該市場的持倉（只減倉），並撤銷它的掛單。",
    },
    positions: "持倉", orders: "掛單", none: "無", unknown: "未知",
    side: { long: "多", short: "空", buy: "買", sell: "賣" },
    reduceOnly: "只減倉",
    incomplete: "帳戶的部分資訊暫時讀取不到，確認前請先在 Dashboard 查看。",
    pricesUnknown: "策略未連線交易所，價格和未實現損益暫時未知。",
  },
  ko: {
    effect: {
      stop_keep: "전략을 중지합니다: 새 주문을 내지 않고 미체결 진입 주문은 취소됩니다. 포지션과 보호 주문은 유지되며 계속 감시됩니다.",
      cancel_close: "전략은 이미 중지되었습니다. 거래소에 남아 있는 미체결 청산 주문을 취소하고 포지션은 유지합니다. 거래소가 취소를 확인하면 포지션 유지로 표시됩니다.",
      stop_flatten: "전략의 주문을 취소하고 모든 포지션을 시장가로 청산(감소 전용)한 뒤 중지합니다.",
      halt: "신규 진입을 일시 중지합니다: 진입 주문은 취소되고 포지션과 보호 주문은 유지됩니다. 일시 중지를 해제하면 계속됩니다.",
      flatten: "이 마켓의 포지션을 시장가로 청산(감소 전용)하고 주문을 취소합니다.",
    },
    positions: "포지션", orders: "미체결 주문", none: "없음", unknown: "알 수 없음",
    side: { long: "롱", short: "숏", buy: "매수", sell: "매도" },
    reduceOnly: "감소 전용",
    incomplete: "계정 일부를 지금 읽을 수 없습니다. 확인하기 전에 Dashboard에서 확인하세요.",
    pricesUnknown: "전략이 거래소에 연결되어 있지 않아 가격과 미실현 손익을 알 수 없습니다.",
  },
};

const record = (value: unknown): Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const text = (value: unknown): string => (typeof value === "string" || typeof value === "number" ? String(value) : "");
const decimal = (value: unknown): number | null => {
  if (typeof value !== "number" && (typeof value !== "string" || value.trim() === "")) return null;
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

export function stopReviewOf(details: unknown): StopReview | null {
  const value = record(details);
  if (value.kind !== "trading_stop_review" || !["stop", "halt", "flatten"].includes(text(value.operation))) return null;
  const rows = (items: unknown) => (Array.isArray(items) ? items.map(record) : []);
  return { ...(value as unknown as StopReview), positions: rows(value.positions), open_orders: rows(value.open_orders) };
}

export function stopReviewFacts(review: StopReview, options: { locale: UiLocale }): StopReviewFacts {
  const copy = copies[options.locale];
  const side = (value: unknown) => copy.side[text(value).toLowerCase()] ?? text(value);
  // dYdX demo keeps the exact decimal strings the exchange returns; other exchanges show decimal strings and numbers with the existing rounding rules.
  const dydxDemo = text(review.venue).toUpperCase() === "DYDX" && review.mode === "demo";
  const amountOf = (value: unknown, digits = 2) => dydxDemo ? formatExactDecimal(value, digits)
    : formatDecimal(decimal(value), digits);
  // The quantity with what it counts (coins, or contracts shown as coins); a row without a unit stays a plain number.
  const quantityOf = (row: Record<string, unknown>) =>
    formatQuantity(row.quantity, row.quantity_unit, { locale: options.locale, format: (value) => amountOf(value, 8) });
  // A stop that keeps positions, asked of a strategy that already stopped while the exchange holds its close
  // orders (a closed session), only cancels those orders.
  const keep = review.instance?.actual_reason === "close_pending" ? "cancel_close" : "stop_keep";
  const key = review.operation === "stop" ? (review.stop_policy === "flatten" ? "stop_flatten" : keep) : review.operation;
  const positions = review.positions.map((row) => {
    const amount = amountOf(row.unrealized_pnl);
    const prefix = typeof row.unrealized_pnl === "number" ? (row.unrealized_pnl >= 0 ? "+" : "") : (/^[+-]/.test(amount) ? "" : "+");
    const pnl = amount !== EMPTY_VALUE ? ` · ${prefix}${amount} ${text(row.currency)}`.trimEnd() : "";
    return `${marketName(text(row.instrument_id))} ${side(row.side)} ${quantityOf(row)}${pnl}`;
  });
  const orders = review.open_orders.map((row) => {
    const quantity = quantityOf(row);
    const price = amountOf(row.price, 8);
    return [marketName(text(row.instrument_id)), side(row.side), text(row.order_type).toLowerCase(),
      quantity !== EMPTY_VALUE ? quantity : "", price !== EMPTY_VALUE ? `@ ${price}` : "",
      row.reduce_only === true ? `(${copy.reduceOnly})` : ""].filter(Boolean).join(" ");
  });
  const warnings = [
    ...(review.complete === false ? [copy.incomplete] : []),
    ...(review.prices_known === false && review.positions.length ? [copy.pricesUnknown] : []),
  ];
  return {
    effect: copy.effect[key],
    positions,
    orders,
    warnings,
    // When the read is incomplete, an empty list does not prove the account has no positions or open orders.
    labels: { positions: copy.positions, orders: copy.orders, none: review.complete === false ? copy.unknown : copy.none },
    closes: key === "stop_flatten" || key === "flatten",
  };
}
