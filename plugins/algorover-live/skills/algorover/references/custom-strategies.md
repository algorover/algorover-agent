# Custom strategies

A custom strategy is the user's own copy of an installed strategy, saved as revisions r1, r2…
It stays on this computer. Its revisions are installed packages with slug `custom-<id>-r<N>`
and version `0.0.<N>`; backtest and deploy them like any other installed strategy.

## Where a change goes

- Panel settings (target exchange, starting balance, fees, leverage, max equivalent leverage)
  of any strategy: `workspace.configuration.get`, then `workspace.configuration.save` on that
  strategy's directory name. No custom strategy, no question. Order fraction and max total
  exposure are locked to the strategy version: changing them is a custom strategy.
- Anything else on an original Marketplace strategy (strategy parameters, even "just backtest
  it with length 20", instruments, bars, indicators, entries, exits, sizing, code): ask first,
  in the user's language: "This change goes beyond the panel settings, so it is saved as a
  custom strategy『<strategy name> · <label>』; the original stays unchanged. Create it?"
  Suggest the label yourself (2–4 words naming the change, at most 8 CJK characters or 16
  letters) and say the user can reply with another one. Create only after a yes. On a no,
  change nothing; mention a panel setting when one achieves something similar.
- A change to an existing custom strategy: no question; save its next revision.
- "Make another version" or "keep both": ask for a label, then create a new custom strategy
  whose source is that custom revision's slug and version.
- Deleting a custom strategy happens only in the Dashboard; point the user there.
- Runs never override parameters: `overrides` take only `venue`, `period_days` and `workspace`.

## Steps

1. The source must be installed (`strategy.installed.list`); `custom_strategy.create` refuses
   others with `custom_source_not_installed`. When it is not, tell the user and, with their
   consent, install that exact version first (`strategy.install`, wait for the job). A custom
   strategy is a full copy: uninstalling the original later does not affect it.
   Then call `custom_strategy.create` with the source `slug` and `version` and the label. When
   `label_adjusted` is true a number was added to keep it unique; use the returned
   `display_name`. A refused label (`custom_label_invalid`) breaks a rule: 2–16 display width,
   letters, digits, spaces and `· - + % . / ( )`, not only words like "custom", not the
   strategy name itself.
2. Existing strategy parameters: pass them as `parameters` to the commit. Code, markets or new
   parameters: `custom_strategy.draft.read` (without `path` lists the files), then
   `custom_strategy.draft.write` with the whole file and the `sha256` you read as
   `expected_sha256`. To trade another symbol or timeframe, call `custom_strategy.draft.market`
   with `symbol` (e.g. `SOL`) and `timeframe` (e.g. `4-HOUR`) first without `apply`: it changes
   the strategy fields, `backtest.markets` and every venue variant together, in the named preset
   and in every other preset of the package that trades the same symbol (`presets` in the plan:
   `update` follows, `keep` stays on its own market). Tell the user the plan, especially
   `remove_venues` (exchanges that do not list the symbol) and any preset that stays, and call it again
   with `apply: true`, the plan's `preset_sha256` as `expected_sha256` and `remove_venues` only
   after they agree. A strategy on several markets of one exchange (`market.kind` is `basket`
   in `custom_strategy.get`, with one `slots` entry per symbol) takes `replacements` instead of
   `symbol` and `timeframe`, e.g. `[{"from": "ETH", "to": "SOL"}]`: that symbol is replaced
   everywhere, timeframes and the number of markets stay, and two slots cannot get one symbol;
   plan, confirm and apply the same way. `custom_market_unsupported` means the preset cannot be
   changed this way (markets on several exchanges, an unsupported exchange, a symbol that is
   not offered): then edit the `strategy` instrument and bar fields and
   `backtest.markets` (and `venue_variants`) of `configs/default.json` together; a bar type is
   `<instrument_id>-<step>-<aggregation>-<price type>-<source>`, e.g.
   `BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL`, and every preset trades exactly one venue.
3. `custom_strategy.revision.commit` with a one-line `change_summary` in the user's language.
   `committed` gives the new revision: report "已保存为『<display name>』r<N>（<change>）".
   `unchanged` means nothing differed. `problems` name the file and line, or the preset,
   venue and parameter: fix them in the draft and commit again; show them to the user only when
   you cannot fix them.
4. When the user asks to backtest while `draft.state` is `modified`, commit first and say which
   revision runs. A deployed instance stays on its revision. One trading account runs one
   instance, so moving to a new revision means stopping the old instance (the user confirms)
   and deploying the new one.
5. After saving a custom strategy's first revision, and whenever the user asks to see it, call
   `algorover_dashboard_open` with target `{"kind": "custom_strategy", "custom_id": <id>,
   "revision": <N>}` and show the link labelled with its display name, for example
   `[在 AlgoRover 中查看『自适应 ADX 策略 · 周期20』r1](<url>)`. Never open a custom revision with a
   `{"kind": "strategy"}` target: that one is for Marketplace versions.

Name custom strategies『<strategy name> · <label>』r<N>, never by slug or id. When "this
strategy" or a name could mean several targets (the original, several custom strategies,
revisions or instances), list numbered candidates with display name, revision and running
state (add "based on <source version>" when originals share a name) and ask. When the user
does not choose and goes on:

- reading, comparing, explaining: answer for every candidate;
- changing: never change an existing custom strategy. Create a new one from the original the
  user last named explicitly, without a label (it is named "自定义 N" / "Custom N"), and say
  so: "因为没有确认目标，已另建『… · 自定义 2』，原有的自定义策略没有变动". When even the
  original is unclear, keep asking;
- backtesting: keep asking;
- deploying, stopping, flattening: never guess; require an explicit target.

## Other operations

- `custom_strategy.list` and `custom_strategy.get` identify the original, the existing copies,
  their revisions and running instances.
- `custom_strategy.update` renames a custom strategy. `custom_strategy.draft.reset` discards
  unsaved draft edits; use it only at the user's explicit request.
- On Dashboards that support submissions, the user can submit a saved revision for manual
  review there.
- A copy follows the access of the strategy it was made from ([Redeem codes](redeem-codes.md)).
  Panel settings are in [Strategy settings](strategy-configuration.md); stopping and deploying
  in [Trading actions](trading-actions.md) and [Trading deployment](trading-deployment.md).
