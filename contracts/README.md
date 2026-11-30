# contracts

Cross-language contracts of AlgoRover Contract Suite V1. Ownership and invariants are in [MODULE.md](MODULE.md).

Generated (never hand-edit):

- `runtime/v1/`: Runtime Manifest V1 schema and example (envelope `{runtime_id, payload}`; not signed).
- `runtime/delivery-v1.schema.json`: plugin `delivery.json` (product, environment, plugin version, one Runtime binding per platform).
- `mcp-operation/v1/`: operation registry schema, meta tools and parity examples.
- `trading/v1/trading-protocol.json`: Host ↔ trading service protocol for front ends.
- `generated/`: byte copies of Marketplace Server exports.

Maintained by hand:

- `runtime/channel-v1.schema.json`, `delivery-config-v1.schema.json`, `upload-plan-v1.schema.json`, `platform-artifact-v1.schema.json`: packaging inputs and outputs, checked by `apps/algorover-host/tests/validate-contract-schemas.mjs`.
- `fixtures/`: shared test cases (`runtime/` receipts for the same script; `i18n/locale-cases.json` for the Live and Dashboard locale tests).

Regenerate or check (from the repository root):

```bash
PYTHONPATH=apps/algorover-host/src:python/algorover-core/src python3 -m algorover_runtime_host.contracts.generate [--check]
node apps/algorover-host/scripts/export-server-contracts.mjs --write|--check   # needs the sibling Server checkout
```
