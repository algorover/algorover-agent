# Strategy settings

Use the settings panel to change an installed strategy’s exchange, starting balance, fees, leverage or maximum equivalent leverage. Changes to a moving-average period, instrument, entry or exit rule, order fraction or maximum total exposure require a custom revision. [Custom strategies](custom-strategies.md)

1. Identify the installed version, strategy directory and configuration. Read the settings and revision with `workspace.configuration.get`. To let the user inspect or edit them, open the `configuration` card with the exact `strategy_slug`, `strategy_version` and selected configuration.
2. Change only the fields the user requested. Call `workspace.configuration.save` with the revision just read. On a write conflict, read the latest settings and account for any intervening edits before saving.
3. Verify the saved values from the response or a fresh read. Before a backtest, use `strategy.configuration.resolve` to obtain the package digest, configuration schema digest and effective settings for that version. Pass those values as required by the next operation. [Backtest jobs](backtests.md)

If the card returns `strategy_not_installed`, tell the user which version is missing. On a version mismatch, use the installed version the card identifies. If the user already saved settings or started a backtest in the card, continue from its result.
