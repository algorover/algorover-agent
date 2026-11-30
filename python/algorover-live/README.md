# AlgoRover Live Python

The Live product package (`algorover`): identity, authenticated Marketplace access, account
state, credentials, strategy installation and configuration, backtesting and demo/live
trading. The product Runtime installs it; the lightweight plugin contains only routing.
Package boundaries, processes and dependency rules: [MODULE.md](MODULE.md).

## Build

- It is built into the Runtime by `./build.sh local` or `platform`, not installed on its own
  ([packaging](../../packaging/MODULE.md)). `src/algorover/VERSION` stays `0.0.0` in the
  source tree; staging writes the product version from `packaging/live/VERSION` into the copy.
- Dependencies are pinned in `pyproject.toml`, including the custom `nautilus_trader` wheel
  and `algorover-backtest-core` (the `vendor/algorover-backtest-core` submodule).
- `src/algorover/ui_assets/app/` is the Dashboard build output (`apps/live-dashboard`,
  `npm run build`); never edit it here.

## Run

Process entry points. Only the CLI is run by hand; the rest are started by their owners:

| Module | Process | Started by |
| --- | --- | --- |
| `python -m algorover.cli` (console script `algorover`) | development CLI | a developer |
| `python -m algorover.task <backtest\|data\|install> --job <dir>` | task subprocess | Host (`algorover_core.runtime_jobs.JobExecutor`) |
| `python -m algorover.inspect` | strategy inspection | Host (`algorover.inspection`) |
| `python -m algorover.tradingd` | trading service | Bootstrap / the user service manager |
| `python -m algorover.trading_engine` | one account engine | trading service |

For a full local stack use `./build.sh local` ([commands](../../docs/development-and-release-commands.md)).

## Test

```bash
python scripts/dev/setup_test_env.py   # once: CPython 3.12 .venv with the custom Nautilus wheel
./scripts/dev/check.sh live
```
