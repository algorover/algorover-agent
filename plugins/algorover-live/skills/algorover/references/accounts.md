# Accounts and connections

An AlgoRover account grants access to the strategy Marketplace and the user’s entitlements. An exchange account places demo or live orders on one exchange. For “Am I connected?”, check the account the user means.

| Request | Where to check |
| --- | --- |
| Public catalog access or AlgoRover account status | `algorover_connection_list` reports both. Use `identity.status.get` to check the signed-in identity. |
| Sign in, enter a verification code, use Google sign-in or find the invitation program | Open the Dashboard with `algorover_dashboard_open`. The user completes account actions there. For sign-out, follow the confirmation returned by `identity.logout`. |
| Add, replace or remove an exchange API key, or set a network proxy | Open the account page in the Dashboard. Each exchange and mode has its own credentials. The user enters keys on that page. |
| Test saved exchange credentials | Call `credentials.test` with the account’s `venue` and `mode`. Read the checks performed, the result, any exchange error code and warnings. |
| Check balances or positions | Read the trading account’s current balances and positions. [Trading state](trading-monitoring.md) |

Some exchanges support only a partial credential check. For `partial`, list the permissions still unverified. For `ok` with `warnings`, explain how the warnings affect startup. A `result` of `ok` with `warnings` means the exchange answered but the account cannot start a strategy yet: do not call the credentials fine. The Dashboard handles platform passwords, verification codes and exchange keys; never ask the user to paste them into the conversation.

Deployment also depends on the installed strategy version, market, trading mode and preflight checks for the selected account. Verify each exchange separately. [Trading deployment](trading-deployment.md)
