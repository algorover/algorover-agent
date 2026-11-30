"""catalog.strategy.inspect (MCP) and catalog.strategy.detail (browser) against the Host's own contracts.

The server's detail route answers ``{requested_locale, resolved_locale, strategy}`` with
``strategy.content_locale`` (algorover-server routes.ts / localization.ts). The MCP inspect
contract is ``{slug, version}`` in and ``{strategy}`` out with no other fields; the browser
needs the display text in its language. Validated with the Host registry, as the Host does.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.schema_validation import validate_instance

from algorover.runtime_operations import LiveRuntimeOperations

RUNTIME_ID = "sha256:" + "7" * 64
OPERATIONS = {item.id: item for item in first_operation_registry().payload.operations}
INSPECT, DETAIL = OPERATIONS["catalog.strategy.inspect"], OPERATIONS["catalog.strategy.detail"]
IDENTITY = {"slug": "volume-based-dynamic-dca-strategy", "version": "1.1.0"}


def sample(schema: dict):
    """A value that fits ``schema`` (the subset the strategy contract uses): required fields only."""
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return sample(schema["anyOf"][0])
    kind = schema.get("type")
    if kind == "object":
        return {key: sample(schema["properties"][key]) for key in schema.get("required", [])}
    if kind == "array":
        return []
    if kind == "string":
        return "0" * 64 if "pattern" in schema else "https://example.test/x" if schema.get("format") == "uri" else "x"
    if kind in ("number", "integer"):
        return 1
    return True


def server_detail(locale: str) -> dict:
    """What /api/live/strategies/:slug/:version answers: the contract's strategy, plus the locale wrapping."""
    strategy = sample(INSPECT.output_schema["properties"]["strategy"])
    strategy.update(IDENTITY, name="基于成交量的动态定投策略" if locale == "zh-CN" else "Volume DCA", content_locale=locale or "en")
    return {"requested_locale": locale, "resolved_locale": locale or "en", "strategy": strategy}


class StrategyDetailContractTests(unittest.TestCase):
    def test_the_dashboard_detail_request_fits_detail_and_not_inspect(self) -> None:
        request = {**IDENTITY, "locale": "zh-CN"}
        validate_instance(request, DETAIL.input_schema)
        with self.assertRaises(ContractError):  # what the Dashboard sent before: schema_validation
            validate_instance(request, INSPECT.input_schema)
        self.assertFalse(DETAIL.model_visible)
        self.assertTrue(INSPECT.model_visible)

    def check_product(self, execute, asked: list) -> None:
        inspected = execute("catalog.strategy.inspect", dict(IDENTITY))
        validate_instance(inspected, INSPECT.output_schema)  # the MCP answer fits its contract exactly
        self.assertNotIn("content_locale", inspected["strategy"])
        detailed = execute("catalog.strategy.detail", {**IDENTITY, "locale": "zh-CN"})
        validate_instance(detailed, DETAIL.output_schema)
        self.assertEqual(detailed["strategy"]["name"], "基于成交量的动态定投策略")
        self.assertEqual(asked[-1], "zh-CN")

    def test_live_product(self) -> None:
        asked: list = []

        def owner(arguments):
            asked.append(arguments.get("locale", ""))
            return server_detail(arguments.get("locale", ""))

        with tempfile.TemporaryDirectory() as temporary:
            operations = LiveRuntimeOperations(Path(temporary), runtime_id=RUNTIME_ID, inspect_owner=owner)
            self.check_product(lambda name, arguments: operations.execute(name, arguments).output, asked)


if __name__ == "__main__":
    unittest.main()
