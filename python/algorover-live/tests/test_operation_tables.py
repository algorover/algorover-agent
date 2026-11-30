"""One operation, one definition: the Host registry is the source, the other tables must agree with it.

An operation is named in three places: the Host registry (``contracts/operation.py``), Live's dispatch
table (``runtime_operations.OPERATIONS``) and, for the few the plugin calls itself, ``resolver.mjs``.
"""

from __future__ import annotations

from pathlib import Path
import re
import unittest

from algorover.runtime_operations import OPERATIONS
from algorover_runtime_host.contracts.operation import first_operation_registry

REPO = Path(__file__).resolve().parents[3]
REGISTRY = {operation.id: operation for operation in first_operation_registry().payload.operations}

# Operations whose binding carries a second name, because that name is an identifier elsewhere: a job
# kind kept in job records on disk, or the trading protocol's own request name. A new operation uses
# its id as its binding.
SECOND_NAMES = {
    "backtest.run.start": "backtest.start", "catalog.strategy.discover": "catalog.discover",
    "catalog.strategy.inspect": "catalog.inspect", "catalog.strategy.recommend": "catalog.recommend",
    "catalog.strategy.search": "catalog.search", "identity.status.get": "identity.status",
    "job.status.get": "job.status", "runtime.status.get": "runtime.status",
    "trading.logs.get": "trading.logs.tail", "trading.market.get": "trading.market.view",
    "trading.state.get": "trading.state.snapshot",
}


class OperationTableTests(unittest.TestCase):
    def test_live_dispatches_only_registered_operations(self) -> None:
        self.assertEqual(sorted(set(OPERATIONS) - set(REGISTRY)), [], "register the operation in the Host first")

    def test_every_registered_operation_has_one_owner(self) -> None:
        # What Live does not dispatch, the Host serves itself: trading goes to the trading service,
        # the dashboard operation is the Host's own page.
        served_by_host = sorted(set(REGISTRY) - set(OPERATIONS))
        strays = [name for name in served_by_host if not name.startswith(("trading.", "dashboard."))]
        self.assertEqual(strays, [], "a registered Live operation needs an entry in runtime_operations.OPERATIONS")

    def test_no_new_second_names(self) -> None:
        differing = {operation.id: operation.binding for operation in REGISTRY.values() if operation.binding != operation.id}
        self.assertEqual(differing, SECOND_NAMES)

    def test_the_plugin_names_only_registered_operations(self) -> None:
        source = (REPO / "plugins" / "algorover-live" / "resolver.mjs").read_text(encoding="utf-8")
        toolkits = {name.split(".")[0] for name in REGISTRY}
        known = set(REGISTRY) | set(SECOND_NAMES.values())
        named = {text for text in re.findall(r"""["']([a-z_]+(?:\.[a-z_]+){1,3})["']""", source) if text.split(".")[0] in toolkits}
        self.assertEqual(sorted(named - known), [])

    def test_the_funding_exchanges_are_the_contract_s_everywhere(self) -> None:
        # The exchanges funding data covers are listed in the operation's input schema; the service
        # that answers and the plugin tool that asks must list the same ones.
        from algorover.services.funding import EXCHANGES

        contract = REGISTRY["market.funding.opportunities"].input_schema["properties"]["exchange"]["enum"]
        self.assertEqual(list(EXCHANGES), contract)
        resolver = (REPO / "plugins/algorover-live/resolver.mjs").read_text(encoding="utf-8")
        table = re.search(r"const FUNDING_EXCHANGES = Object\.freeze\(\{([^}]*)\}\)", resolver)
        self.assertIsNotNone(table)
        self.assertEqual(re.findall(r"(\w+):", table.group(1)), contract)


if __name__ == "__main__":
    unittest.main()
