import { EMPTY_VALUE } from "./format";
import type { UiLocale } from "./locale";

/**
 * What an order, fill or position quantity counts. The engine reports quantities in the instrument's own
 * unit, and that differs by exchange: coins where a contract is one coin, contracts of a fixed number of
 * coins elsewhere, shares for an equity (`market.view.quantity_units`, a backtest fill's `quantity_unit`).
 */
export type QuantityUnit = {
  kind: "coin" | "contract" | "share";
  /** The coin a coin quantity counts, or a contract is made of. */
  unit?: string;
  /** Coins in one contract, a decimal string. */
  multiplier?: string;
};

const words: Record<UiLocale, { contracts: string; shares: string; open: string; close: string }> = {
  en: { contracts: "contracts", shares: "shares", open: " (", close: ")" },
  "zh-CN": { contracts: "张", shares: "股", open: "（", close: "）" },
  "zh-TW": { contracts: "張", shares: "股", open: "（", close: "）" },
  ko: { contracts: "계약", shares: "주", open: " (", close: ")" },
};

export function quantityUnitOf(value: unknown): QuantityUnit | null {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return null;
  const { kind, unit, multiplier } = value as Record<string, unknown>;
  if (kind !== "coin" && kind !== "contract" && kind !== "share") return null;
  const name = typeof unit === "string" && unit ? unit : undefined;
  if (kind === "coin" && !name) return null;
  const size = typeof multiplier === "string" && Number.isFinite(Number(multiplier)) && Number(multiplier) > 0 ? multiplier : undefined;
  return { kind, ...(name ? { unit: name } : {}), ...(kind === "contract" && name && size ? { multiplier: size } : {}) };
}

/** A contract quantity in coins; null when the unit has no fixed contract size or the quantity is not a number. */
export function baseQuantity(quantity: unknown, unit: QuantityUnit | null): number | null {
  if (!unit?.multiplier || (typeof quantity !== "number" && (typeof quantity !== "string" || quantity.trim() === ""))) return null;
  const product = Number(quantity) * Number(unit.multiplier);
  // 514.75 * 0.1 is 51.475000000000001 in binary floating point; 12 significant digits drop that tail and
  // keep every digit an exchange quotes.
  return Number.isFinite(product) ? Number(product.toPrecision(12)) : null;
}

/**
 * A quantity with what it counts: `130,835.9 SUI`, `100 shares`, and for contracts the coins first with the
 * contract count kept for comparing with the exchange: `51.475 ETH (514.75 contracts)`.
 *
 * `format` turns a number or decimal string into the caller's own number text and returns `—` when it
 * cannot. Without a unit the result is the plain number, as before units were reported.
 */
export function formatQuantity(quantity: unknown, unit: unknown, options: { locale: UiLocale; format: (value: unknown) => string }): string {
  const plain = options.format(quantity);
  const known = quantityUnitOf(unit);
  if (plain === EMPTY_VALUE || !known) return plain;
  const word = words[options.locale];
  if (known.kind === "share") return `${plain} ${word.shares}`;
  if (known.kind === "coin") return `${plain} ${known.unit}`;
  const coins = baseQuantity(quantity, known);
  const inCoins = coins === null ? EMPTY_VALUE : options.format(coins);
  return inCoins === EMPTY_VALUE ? `${plain} ${word.contracts}` : `${inCoins} ${known.unit}${word.open}${plain} ${word.contracts}${word.close}`;
}
