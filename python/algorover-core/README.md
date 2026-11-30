# AlgoRover core Python

Shared-safe Python used by the Host and Live: the subprocess job executor, owner result and
failure types, the Host ↔ trading service protocol, and the venue catalog. It has no Live
identity, credentials, account state or trading authorization. Backtesting lives in
`algorover-backtest-core`.

It ships only inside the Runtime. Tests: `./scripts/dev/check.sh core`. Boundaries and
invariants: [MODULE.md](MODULE.md).
