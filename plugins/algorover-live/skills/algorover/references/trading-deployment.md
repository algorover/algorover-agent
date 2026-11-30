# Deploying a strategy to a demo or live account

Trading runs as strategy instances in the local trading service. Demo and live are separate
trading accounts selected by `mode` and `venue`; demo can place orders in an exchange test
account and never implies live.

Deploying is always two-stage. `trading.instance.prepare` validates and freezes the strategy,
configuration and venue for ten minutes. `trading.instance.start` requires the attended
confirmation bound to that exact `prepared_ref`. Never turn a generic “yes” into
authorization and never place credentials in model arguments or prose.

Trading accounts (one per exchange and mode, each with its own API key) run side by side: a
deployment to one never waits for, stops or changes another, and each account still runs one
instance. Every account that trades holds its own process, so before a deployment read
`trading.service.status`: when `memory.low` is true, tell the user how much memory is free and
that the system may end a strategy process if it runs out, then deploy if they still want to
(nothing is refused).

## Steps

Identify the exchange, mode, installed strategy version and configuration. A `demo` account can place orders in the exchange’s test environment. A `live` account uses separate credentials. The user’s choice applies only to the selected account and mode.

1. Read `trading.service.status` and the target account’s state. Each exchange and mode has its own account and can run one strategy instance at a time. Other accounts run independently. If `memory.low` is set, report the free memory and explain that the system may terminate the strategy process if memory runs out. Let the user decide whether to proceed.
2. Check the installed version, configured exchange, instruments, adapter support for the mode, credentials and strategy entitlement. Resolve any blockers reported by the account preflight. Take the parameters and package identity from the current strategy configuration. [Accounts and connections](accounts.md) · [Strategy settings](strategy-configuration.md)
3. Call `trading.instance.prepare` to freeze this deployment’s target and settings. Keep the returned `prepared_ref`, which is valid for ten minutes. Prepare again if it expires or the user changes the account, version or configuration.
4. Pass that `prepared_ref` to `trading.instance.start` and present the confirmation card from this execution. When the user confirms, the card submits the operation. Read the instance state and events afterward.

An accepted start command can leave the instance pending. Report its actual state from `trading.state.get` or `trading.instance.get`. Show the `monitor` card if useful. To establish whether an order was placed or filled, read the corresponding account records. [Trading state](trading-monitoring.md)
