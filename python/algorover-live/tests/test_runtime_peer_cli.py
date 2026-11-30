from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
import os
import unittest
from unittest.mock import patch
from pathlib import Path
import json
import tempfile

from algorover import runtime_peer_cli


class FakePeer:
    def __init__(self) -> None:
        self.calls = []

    def operation(self, operation_id, *, include_output_schema):
        return {"schema_revision": f"sha256:{'1' * 64}"}

    def execute(self, operation_id, revision, arguments):
        self.calls.append((operation_id, revision, arguments))
        if operation_id == "dashboard.open":
            output = {"profile": "live", "running": True, "url": "http://127.0.0.1:9797/", "reused": True}
            return {"outcomes": [{"status": "completed", "output": output, "failure": None}]}
        if operation_id == "strategy.configuration.resolve":
            return {"outcomes": [{"status": "completed", "output": {"package_digest": f"sha256:{'2' * 64}", "config_schema_digest": f"sha256:{'3' * 64}"}, "failure": None}]}
        if operation_id in {"backtest.run.start", "data.prepare.start"}:
            return {"outcomes": [{"status": "accepted", "output": None, "job_ref": "job_abcdefghijklmnopqrst", "failure": None}]}
        return {"outcomes": [{"status": "completed", "output": {"ok": True}, "failure": None}]}


class RuntimePeerCliTests(unittest.TestCase):
    def test_runtime_owned_child_never_recurses_back_into_the_host_peer(self) -> None:
        with patch.dict(os.environ, {"ALGOROVER_RUNTIME_OWNER_PROCESS": "1"}, clear=False):
            self.assertIsNone(runtime_peer_cli.dispatch(SimpleNamespace(command="marketplace")))

    def test_repeated_explicit_install_does_not_reuse_a_completed_same_version_job(self) -> None:
        peer = FakePeer()
        args = SimpleNamespace(command="marketplace", action="install", query="sample", version="1.0.0")
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            runtime_peer_cli.dispatch(args)
            runtime_peer_cli.dispatch(args)
        calls = [row for row in peer.calls if row[0] == "strategy.install"]
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0][2]["idempotency_key"], calls[1][2]["idempotency_key"])
        self.assertEqual(calls[0][2]["strategy_version"], calls[1][2]["strategy_version"])

    def test_ui_asks_the_host_for_the_dashboard_link(self) -> None:
        peer = FakePeer()
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            self.assertEqual(runtime_peer_cli.dispatch(SimpleNamespace(command="ui")), 0)
        self.assertEqual(peer.calls[0][0], "dashboard.open")

    def test_ui_opens_the_dashboard_link_in_the_requested_language(self) -> None:
        for language, expected in ((None, "http://127.0.0.1:9797/"),
                                   ("zh-Hant-HK", "http://127.0.0.1:9797/?lang=zh-TW"),
                                   ("ja-JP", "http://127.0.0.1:9797/")):
            with self.subTest(language=language), patch.object(runtime_peer_cli, "_client", return_value=FakePeer()), \
                    redirect_stdout(StringIO()) as output:
                runtime_peer_cli.dispatch(SimpleNamespace(command="ui", language=language))
            self.assertEqual(output.getvalue().strip(), f"AlgoRover dashboard: {expected}")

    def test_marketplace_search_uses_peer_without_empty_optional_filters(self) -> None:
        peer = FakePeer()
        args = SimpleNamespace(
            command="marketplace", action="search", query="trend", asset="", venue="BINANCE",
            category="", data_type="", risk_profile=None, min_capacity_usd=None,
            sort="published", version=None, locale="en",
        )
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            self.assertEqual(runtime_peer_cli.dispatch(args), 0)
        operation, _, arguments = peer.calls[0]
        self.assertEqual(operation, "catalog.strategy.search")
        self.assertEqual(arguments["venue"], "BINANCE")
        self.assertEqual(arguments["locale"], "en")
        self.assertNotIn("risk_profile", arguments)

    def test_marketplace_search_omits_empty_query_and_respects_contract_limit(self) -> None:
        peer = FakePeer()
        args = SimpleNamespace(
            command="marketplace", action="search", query="", asset="", venue="",
            category="", data_type="", risk_profile=None, min_capacity_usd=None,
            sort="published", version=None, locale="en",
        )
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            self.assertEqual(runtime_peer_cli.dispatch(args), 0)
        arguments = peer.calls[0][2]
        self.assertNotIn("query", arguments)
        self.assertEqual(arguments["locale"], "en")
        self.assertEqual(arguments["limit"], 25)

    def test_marketplace_auto_sort_is_omitted_instead_of_null(self) -> None:
        peer = FakePeer()
        args = SimpleNamespace(
            command="marketplace", action="search", query="", asset="", venue="",
            category="", data_type="", risk_profile=None, min_capacity_usd=None,
            sort=None, version=None, locale="en",
        )
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            self.assertEqual(runtime_peer_cli.dispatch(args), 0)
        arguments = peer.calls[0][2]
        self.assertNotIn("sort", arguments)
        self.assertEqual(arguments["limit"], 25)

    def test_expert_data_pull_uses_product_durable_job_owner(self) -> None:
        peer = FakePeer()
        args = SimpleNamespace(
            command="data", action="pull", venue="BINANCE", instrument="BTCUSDT-PERP.BINANCE",
            data_type="bars", bar_type="1-HOUR-LAST-EXTERNAL", adapter_set=[],
            start=None, end=None, days=30,
        )
        with patch.object(runtime_peer_cli, "_client", return_value=peer), redirect_stdout(StringIO()):
            self.assertEqual(runtime_peer_cli.dispatch(args), 0)
        self.assertEqual(peer.calls[0][0], "data.prepare.start")
        self.assertEqual(peer.calls[0][2]["request"]["days"], 30)

    def test_simple_backtest_uses_configuration_then_durable_start(self) -> None:
        peer = FakePeer()
        with tempfile.TemporaryDirectory() as temporary:
            strategy = Path(temporary) / "alpha"
            strategy.mkdir()
            (strategy / ".marketplace.json").write_text(json.dumps({"slug": "alpha", "version": "1.2.3"}))
            args = SimpleNamespace(
                command="backtest", strategy="alpha", preset="default", venue="BINANCE",
                days=90, set=[], start=None, end=None, config_path=None, skip_chart=False,
                workspace_configuration=None, workspace_revision=None, workspace_digest=None,
                starting_balance=None, leverage=None, maker_fee_bps=None, taker_fee_bps=None,
            )
            with patch.object(runtime_peer_cli, "_client", return_value=peer), \
                    patch("algorover.platform.paths.strategies_state_root", return_value=Path(temporary)), \
                    patch("algorover.platform.paths.active_account_key", return_value="a" * 64), \
                    redirect_stdout(StringIO()):
                self.assertEqual(runtime_peer_cli.dispatch(args), 0)
        self.assertEqual([call[0] for call in peer.calls], ["strategy.configuration.resolve", "backtest.run.start"])
        self.assertEqual(peer.calls[1][2]["package_digest"], f"sha256:{'2' * 64}")


if __name__ == "__main__":
    unittest.main()
