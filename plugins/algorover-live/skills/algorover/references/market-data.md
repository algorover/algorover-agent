# Historical market data

| Question | Where to look |
| --- | --- |
| How much data is stored? | `data.catalog.status` returns dataset count, file count and total bytes for the selected Runtime. When it runs on a VPS, these figures describe the VPS catalog. |
| Which data did a backtest use? | Call `backtest.result.get` with the run’s `run_ref`. Read the returned `markets`, `venues`, `period`, `market_data_evidence` and assumptions. |
| Is a symbol’s history complete for these dates? | Check the instrument, date range and source. File counts measure catalog size. If a backtest reports missing data, use that job’s failure details to identify the gap. |
| How can I download or import history? | The Live CLI’s `data pull` command starts a job through the application-only `data.prepare.start` operation. Chat can inspect catalog status. |

For current funding rates, query the funding tool. For balances, orders and positions, query the trading account. [Funding rates](funding-rates.md) · [Backtest reports](backtests.md) · [Trading state](trading-monitoring.md)
