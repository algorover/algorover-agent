# AlgoRover Agent

AlgoRover is an AI tool for quantitative strategy research, reproducible backtesting and
local trade execution, used from Codex, Claude Code and Cursor. This repository holds the
source code of the AlgoRover Live product.

To install and use AlgoRover, go to the plugin marketplace:
[AlgoRover/algorover-hub](https://github.com/AlgoRover/algorover-hub). Product
documentation is at [algorover.ai](https://algorover.ai).

## What is in this repository

| Path | Contents |
| :--- | :--- |
| `apps/algorover-host/` | Runtime Host: the local server behind the MCP tools, the Dashboard and the in-chat cards |
| `apps/algorover-bootstrap/` | Installer and launcher (Node, no third-party dependencies) |
| `apps/live-dashboard/` | Dashboard (React) |
| `apps/mcp-app/`, `apps/ui-kit/` | In-chat cards and the components they share with the Dashboard |
| `python/algorover-live/` | Live product: strategies, backtesting, exchange accounts, the trading service and its engine |
| `python/algorover-core/` | Code shared by the Host and the Live product |
| `plugins/algorover-live/` | The assistant plugin: router, skills and manifests |
| `contracts/` | Schemas of the Runtime, delivery and MCP operation formats |
| `packaging/`, `build.*` | How a Runtime and the plugin are assembled and released |
| `scripts/dev/` | Development checks and exchange validation scripts |

## What is not in this repository

This repository is a published copy of the product source. It cannot be built or run on
its own, because two components it depends on are not included:

- the AlgoRover backtest core (`algorover_backtest_core`), and
- the modified build of NautilusTrader that the Runtime ships with.

Strategy packages, the Marketplace server and internal development documents are not
included either. Paths in the code that point at `vendor/` or `docs/` refer to those
omitted parts.

Development happens in a private repository; this copy is refreshed from it. Issues and
pull requests here are welcome as reports, but changes are applied upstream first.

## Security

Exchange API keys and trading credentials stay on the machine that runs the Runtime.
Report security problems privately to the AlgoRover team rather than in a public issue,
and never include credentials, tokens or account details in a report.

## Risk

Trading involves risk of loss. Backtests and demo results do not guarantee future
performance. Nothing in this repository is investment advice.

## Licence

The code in this repository is licensed under the [Apache License 2.0](LICENSE); see
[NOTICE](NOTICE). The licence does not cover the two components listed above, strategy
packages, or the AlgoRover name and logo.

NautilusTrader is a trademark of Nautech Systems Pty Ltd. This project is not affiliated
with, endorsed by, or supported by Nautech Systems Pty Ltd or the official NautilusTrader
project.
