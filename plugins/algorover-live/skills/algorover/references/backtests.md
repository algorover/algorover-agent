# Backtests

## Running a backtest

Installations and backtests both return a `job_ref` for tracking progress. A completed backtest also has a `run_ref` for reading its report.

1. Check that the chosen strategy version is installed. For a modified custom strategy, save the revision the user wants to test. Check current access if the strategy requires a code. [Strategy library](strategy-library.md) · [Custom strategies](custom-strategies.md)
2. Read the preset, parameters and digests with `strategy.configuration.resolve`. Call `backtest.run.start` with the exact strategy ID, version, `package_digest`, `config_schema_digest`, preset and requested overrides. Use the idempotency key for this request.
3. Keep the returned `job_ref`. Show the `backtest` card when useful and track the same job with `job.status.get`. If the user started the run in a card, use the job it created.
4. On completion, fetch the report with `backtest.result.get` and the `run_ref`. On failure, take the job reference to diagnosis. If the outcome is unknown, check the original job before considering another run. [Failure diagnosis](diagnostics.md)

Runs never override strategy parameters: `overrides` take only `venue`, `period_days` and
`workspace`. A parameter change is a [custom strategy](custom-strategies.md).

## Cancelling a job

Identify the job and check whether its current state allows cancellation. Call `job.cancel`, then read `job.status.get` again. While the state is `cancelling`, the request is still in progress. Report cancellation once the state is `cancelled`. A deployed trading strategy has its own stop operation. [Instances and positions](trading-actions.md)

## Explaining a backtest result

When the user asks what a number or field of a backtest means, or why two numbers differ, execute
`backtest.result.get` with the run's `run_ref` (from the finished job, the backtest card or
`backtest.result.list`) and answer from what it returns. Do not look for result files on disk: the
Runtime may be on another machine. `run.metrics` holds the headline metrics the card and the
Dashboard show. `run.trade_report` holds closed-trade statistics shaped like a TradingView strategy
report: `overview` (money amounts) and `trade_stats` (counts and averages), each for `all`, `long`
and `short`, plus `buy_and_hold` per instrument. Runs saved by an older Runtime have no
`trade_report`: say that this run only has the headline metrics, and do not derive the missing
statistics yourself. The trade-by-trade list is not returned; single orders are in the fills list
of the Dashboard result page.

Read `trade_report` this way, and state the unit when you quote a value:

- A trade is one position from open to flat. A fill that closes one side and opens the other
  counts as two trades. Trades still open at the end are valued at the last close; they appear in
  `open_trades` and `open_pnl` and are left out of every closed-trade statistic. `open_pnl` is the
  net result so far of those trades, including what their partial closes already realized, so it
  is not the same as unrealized P&L.
- Money amounts are in the run's account currency and already net of commission. `gross_loss`,
  `avg_losing` and `largest_losing` are zero or negative. `net_profit + open_pnl = equity_pnl`,
  which is ending equity minus `starting_balance`.
- `win_rate` is a ratio from 0 to 1: winning trades divided by closed trades. Break-even trades
  are counted in `even`, neither as wins nor as losses. Every `*_pct` field is already in percent.
- `largest_winning_pct` and `largest_losing_pct` are percent of that trade's entry notional
  (price × quantity × contract multiplier), not of account equity.
- `profit_factor` is `gross_profit / |gross_loss|`. `expected_payoff` is net profit per closed
  trade. `avg_win_loss_ratio` is `|avg_winning / avg_losing|`. `return_drawdown_ratio` is the
  return in percent divided by `max_drawdown_pct`.
- `max_drawdown`, `max_drawdown_pct`, `max_equity_run_up` and `max_equity_run_up_pct` are measured
  on the equity curve at bar closes (peak to later trough, trough to later peak). Moves inside a
  bar are not included.
- `avg_bars`, `avg_bars_winning` and `avg_bars_losing` are holding times counted in bars of the
  run's finest bar interval.
- `max_quantity_held` is the largest position of any single trade in instrument units, not a sum
  across instruments. `max_open_positions` is the most positions open at the same moment.
- `buy_and_hold_return_pct` is the close-to-close price change over the window. It is null when
  the run has more than one instrument; the per-instrument values are in `buy_and_hold`.
- A null value means the number is not defined for this run (no closed trade, no losing trade,
  several instruments), not zero.
- `metrics.win_rate` and `metrics.profit_factor` (the card's numbers) come from the engine's own
  analyzer: break-even trades count as losses, and the profit factor is computed from the return
  series. They can differ from `trade_stats.all.win_rate` and `overview.all.profit_factor`. When
  the user compares them, say which one you quote and why they differ; neither is an error.
  Sharpe and Sortino exist only in `metrics`.
- The report has no margin-call count and no monthly Sharpe; do not present them as zero.

A backtest is a historical simulation, not a forecast.

Which data a run used is in its result (`markets`, `venues`, `period`,
`market_data_evidence`); see [Market data](market-data.md).
