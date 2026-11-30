# Checking trading state

Identify the exchange, mode and instance. Use read-only queries for a status request. Name the account and time range when reporting figures.

| Question | What to read |
| --- | --- |
| Is the instance running? Is there a risk restriction? | `trading.instance.get` and `trading.state.get`. Report the desired and actual states, the reason for any restriction, and the available `actions`. |
| What are the balances, positions and P&L? | `trading.market.get` returns balances, positions, P&L and the latest account reconciliation. Label realized and unrealized P&L separately. |
| Did an order go through? What is still open? | Use `trading.orders.list` for orders, `trading.fills.list` for executions and `trading.positions.list` for positions. An accepted order can still be awaiting a fill. |
| What happened to the last command or just before a stop? | Use `trading.command.get` for the command, `trading.events.list` for events and `trading.logs.get` for redacted logs. |
| Can I watch an instance? | Show the `monitor` card with the original exchange, mode and instance ID. If the user stops it in the card, read the resulting state. |

For a missing, stale or partially verified snapshot, identify which balances, positions or P&L the tool marks unknown. For orders or positions with no known owner, show the actions available on that account. [Instances and positions](trading-actions.md) · [Failure diagnosis](diagnostics.md)
