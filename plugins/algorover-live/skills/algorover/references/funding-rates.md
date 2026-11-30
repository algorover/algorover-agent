# Funding rates

For any question about funding rates or spot/perpetual funding arbitrage (资金费率, 资金费率套利,
期现套利, "which coins pay the most funding", "BTC funding on OKX"), call
`algorover_funding_opportunities`. It reads AlgoRover's public funding data for Binance, OKX,
Gate, Bitget and Bybit; it needs no sign-in and no exchange credentials, and it never trades.

- Pass only what the user asked for: `asset` to compare one coin across exchanges, `exchange`
  for one exchange, `direction` (`forward` = long spot + short perpetual, `reverse` = borrow and
  sell spot + long perpetual), `min_open_interest_usd` to leave out illiquid contracts, `limit`
  for how many rows. With no arguments it returns the ten highest predicted annualized rates.
- The tool always answers. When `available` is false, tell the user in their language that the
  funding rate data cannot be retrieved right now (and when it may work again if the tool says
  so). Never fill in numbers from memory, and never present another source's numbers as
  AlgoRover data. An empty list means nothing matched; say that instead.
- Ratios are decimals: `0.0001` is 0.01%. Show percentages, state the calculation time, and name
  the exchange and contract symbol of every row.
- The annualized values are gross funding only. Whenever you discuss a return, say that fees,
  slippage and borrow cost are not deducted, that the predicted rate can change before
  settlement, and that a reverse pair needs the asset to be borrowable (not checked). Do not
  call a listed rate a guaranteed, expected or net return.
- Only single-exchange spot/perpetual pairs exist. For cross-exchange perpetual pairs, say
  AlgoRover does not provide them yet; you may compare the same asset's rows across exchanges
  when the user asks, labelled as your own comparison.
- This is research data. Deploying a strategy still goes through the usual strategy,
  configuration and confirmation flow; the funding tool starts nothing.
- `sort` chooses the annualized figure to rank by (`currentAnnualized`, the predicted rate, by
  default, or `sevenDayAnnualized`, which uses settled funding of the last seven days) and
  `order` its direction. Name which of the two figures you quote. The result's `notes` explain
  spreads and open interest; a `null` field is unknown, not zero.
