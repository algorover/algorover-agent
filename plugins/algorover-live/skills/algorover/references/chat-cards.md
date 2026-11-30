# In-chat cards

`algorover_view_present` shows one AlgoRover card in the conversation. The Runtime keeps the
card's state, so it survives reloads and updates itself; its text result is what you tell the
user, briefly, without repeating every number the card shows. Show a card when it helps the
user follow or decide, not for every call:

- `backtest` with `{job_ref}` right after `backtest.run.start` (it follows the job to the
  result), or `{run_ref}` when the user asks about a saved run.
- `configuration` with `{strategy_slug, strategy_version}` (and `configuration` when not
  `default`) when the user wants to review or change panel settings of an installed strategy;
  the user can edit and start a backtest there. Order fraction and max total exposure are
  locked to the strategy version. A strategy that is not installed has no configuration (the
  card answers `strategy_not_installed`), and the version must be the installed one (the card
  names it otherwise). Never show it to analyze or research a strategy.
- `monitor` with `{venue, mode, instance_id}` after a start resolves, or when the user asks how
  a running strategy is doing. The user can stop it in the card; the stop is the same attended
  confirmation, so never also call `trading.instance.stop` for that request.
- `incident` with `{reference}` (a `job_`, `req_`, `diag_` reference, a run ID or an
  instance) for a failure, or `{}` to list recent ones. It is read-only like [Failure diagnosis](diagnostics.md).
- `task` with `{}` when the user asks where things stand; it shows this conversation's stages
  from needs to a running strategy and the references to continue with.
- `leaderboard` with `{sort, query?, locale}` for "top strategies by return / Sharpe /
  drawdown" (sort `return`, `drawdown`, `sharpe` or `published`); add `access: "redeem_code"`
  when the user asks which strategies need a redeem code (and `access: "open"` for the ones that
  do not; see [Redeem codes](redeem-codes.md)); `installed` with `{locale}` for "what do I have";
  `glossary` with `{metrics, locale}` when the user asks what a metric means. metrics uses
  exactly these names (`max_drawdown_pct`, not `max_drawdown`): `return_pct`, `annualized_return_pct`, `max_drawdown_pct`, `sharpe`, `sortino`, `profit_factor`, `win_rate`, `realized_pnl`, `trades_per_30d`, `median_holding_minutes`, `max_consecutive_losses`, `worst_trade_pct`, `capacity_usd`, `match_score`, `order_fraction`, `max_total_exposure_fraction`, `max_equivalent_leverage`, `leverage`, `starting_balance`, `fee_bps`. locale is `en`, `zh-CN`,
  `zh-TW` or `ko`.
- When a card call answers an error naming a field and its valid values, correct that field and
  call once more instead of answering without the card.

A card's own actions (save, start a backtest, stop, page) are the user's; when the card later
tells you what happened (it arrives with the user's next message), continue from that and do
not repeat the action.

The questionnaire card opens through `algorover_onboarding_open`
([First-use onboarding](first-use.md)). A trading confirmation is not a card of this tool: it
is presented with `algorover_result_present` and the `result_ref` that execution returned
([Trading deployment](trading-deployment.md)). What a backtest number means is in
[Backtests](backtests.md).
