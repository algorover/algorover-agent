# Installing and managing strategies

When the user asks to install a Marketplace strategy, carry forward the ID, version and package information from the listing they chose. Questions about how it trades can be answered from the catalog. [Strategy discovery](strategy-discovery.md)

1. Check `strategy.installed.list` for the installed version. If the user just wants to browse their strategies, show the `installed` card.
2. If installation is needed, fetch the current `strategy.install` definition and submit the selected version. Keep the returned `job_ref` and follow it with `job.status.get` until the job finishes.
3. Verify which version was installed. If sign-in is required, give the user the Dashboard link. For a missing code or expired access, follow the redemption flow. [Accounts and connections](accounts.md) · [Redeem codes](redeem-codes.md)

The Dashboard’s installed-strategies page handles removal. The account’s installation history can be viewed or cleared separately. Use the installed list to answer what the user has now.

For an install-only request, finish when installation is verified. Continue to settings, customization, backtesting or deployment when the user asks for that work. [Backtest jobs](backtests.md) · [Trading deployment](trading-deployment.md)
