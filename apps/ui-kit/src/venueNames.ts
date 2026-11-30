/** How exchanges are written on the pages; the only place the pages spell an exchange's name. */

// In a sentence ("Binance did not answer").
const NAMES: Record<string, string> = {
  ALPACA: "Alpaca", ASTER: "Aster", BINANCE: "Binance", BITHUMB: "Bithumb", BITGET: "Bitget", BYBIT: "Bybit", DERIBIT: "Deribit", DYDX: "dYdX",
  GATEIO: "Gate.io", HYPERLIQUID: "Hyperliquid", KALSHI: "Kalshi", KRAKEN: "Kraken", LIGHTER: "Lighter", OKX: "OKX", UPBIT: "Upbit",
};
// In pickers and tables the id itself is shown, except where the id is not what people call the exchange.
const LABELS: Record<string, string> = { COINBASE_INTL: "COINBASE" };

/** The exchange as pickers and tables show it. */
export const venueDisplayName = (venue: string) => LABELS[venue] ?? venue;
/** The exchange as a sentence names it. */
export const venueName = (venue: string) => NAMES[venue] ?? venueDisplayName(venue);
