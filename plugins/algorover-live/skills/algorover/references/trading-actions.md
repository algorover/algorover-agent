# Managing instances and positions

Trading commands (`start`, `stop`, `resume`, `halt`, `exposure.flatten`, `exposure.adopt`)
return when the trading service recorded them; what happened at the exchange is read from
`trading.state.get` (engine, instances, exposure ownership, risk) or `trading.events.list`.
Every state object lists its `actions`; offer only those. Stopping keeps the position by
default (`stop_policy: keep`); flattening closes it and needs the user's explicit choice.
A stopped instance with reason `close_pending` has stopped trading, but its positions are still
open: the exchange accepted the close orders and fills them when the market opens (a stock
market that is closed). Say so instead of "closed"; other strategies can be deployed on that
account for other markets meanwhile. Its `resume` is blocked until the user cancels the close
(`cancel_close`, a stop with `stop_policy: keep`).
When the outcome of a command is unknown, read the state or repeat with the same
idempotency key; never repeat it with a new key. Orders or positions the platform cannot
attribute block the instance until the user adopts or flattens them from the actions.

## Operations

Read `trading.state.get` before changing an instance. Check the exchange, demo or live mode, instance, position ownership and current `actions`. When an operation requires confirmation, present the card returned by that execution. After submission, verify the effect in the state, command result or events.

| Request | Action and effect |
| --- | --- |
| Stop a strategy | `trading.instance.stop` defaults to `stop_policy=keep`, which stops the strategy and keeps its position. Get an explicit choice from the user before closing the position. |
| Resume | Use `trading.instance.resume` when the current state allows it and present its confirmation. If blocked, explain the reason. |
| Halt new orders | `trading.instance.halt` requires confirmation. It blocks new orders and cancels open orders without the reduce-only flag. To lift the halt, use `trading.instance.release_halt` when available. |
| Adopt an unassigned position | `trading.exposure.adopt` assigns the instrument’s position and associated orders to an eligible instance. Confirm the account, instrument and instance with the user. |
| Flatten an instrument | `trading.exposure.flatten` requires confirmation. It cancels the instrument’s open orders and submits a reduce-only market order to close the position. Verify execution in the trading state or fills. |
| Delete an instance, rebind an account or restart a service | Delete only a stopped instance with no positions or open orders. Rebinding after an account change archives the old record and ends tracking of the old account’s positions. Account engine and service restarts require their respective confirmations. |

For an unknown command outcome, read the original command and account state. If a retry is necessary, reuse the same idempotency key. Use `trading.settings.get` to check sleep prevention and `trading.settings.set` when the user requests a change. [Trading state](trading-monitoring.md) · [Trading deployment](trading-deployment.md)

A stop the user makes in the `monitor` card is the same attended confirmation: never also call
`trading.instance.stop` for that request ([In-chat cards](chat-cards.md)).
