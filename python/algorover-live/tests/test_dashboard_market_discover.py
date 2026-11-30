from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.services.workspace import (
    apply_discovered_markets,
    apply_discovered_preset_venues,
)


def _leg(venue: str, instrument_id: str, bar_type: str) -> dict[str, object]:
    return {
        "id": venue,
        "venue": venue,
        "markets": [{
            "instrument_id": instrument_id,
            "bar_type": bar_type,
            "venue": venue,
            "data_type": "bars",
        }],
        "base_currency": "USDT",
        "account_type": "USDT_FUTURES",
        "oms_type": "NETTING",
        "defaults": {
            "starting_balance": 100_000.0,
            "leverage": 5.0,
            "maker_fee_bps": 2.0,
            "taker_fee_bps": 5.0,
        },
        "constraints": {
            "starting_balance": {"minimum": 1.0, "maximum": 1_000_000_000_000.0},
            "leverage_options": [1.0, 5.0],
            "fee_bps": {"minimum": 0.0, "maximum": 10_000.0},
        },
    }


def _target(venue: str, instrument_id: str, bar_type: str) -> dict[str, object]:
    return {
        "id": venue,
        "label": venue,
        "venue_model": "single_venue",
        "legs": [_leg(venue, instrument_id, bar_type)],
    }


def _workspace(*, selected: str = "BINANCE") -> dict[str, object]:
    targets = [
        _target("BINANCE", "ETHUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"),
        _target("OKX", "ETH-USDT-SWAP.OKX", "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"),
        _target("BYBIT", "ETHUSDT-PERP.BYBIT", "ETHUSDT-PERP.BYBIT-1-HOUR-LAST-EXTERNAL"),
    ]
    selected_target = next(item for item in targets if item["id"] == selected)
    return {
        "schema_version": 2,
        "strategy": {
            "name": "alpha",
            "display_name": "Alpha",
            "venue_model": "single_venue",
            "venue_model_supported": True,
        },
        "configurations": [{"name": "default", "source": "package"}],
        "active_configuration": {
            "name": "default",
            "source": "package",
            "revision": 0,
            "stale": False,
            "base_preset": "default",
            "base_config_sha256": "a" * 64,
            "selected_target_id": selected,
            "targets": targets,
            "settings": {
                "starting_balances": {selected: 100_000.0},
                "leverages": {selected: 5.0},
                "maker_fee_bps": {selected: 2.0},
                "taker_fee_bps": {selected: 5.0},
            },
            "constraints": {selected: selected_target["legs"][0]["constraints"]},
            "locked": {"legs": selected_target["legs"]},
            "sizing": None,
        },
        "capabilities": {"period_days": [30, 90, 365], "multi_venue_execution": False},
    }


def _discovered() -> dict[str, object]:
    return {
        "strategy_slug": "alpha",
        "strategy_version": "1.2.3",
        "market_requirements": {"base": "BTC", "quote": "USDT"},
        "venues": ["BINANCE", "OKX"],
        "resolved_markets": [
            {
                "venue": "BINANCE",
                "instrument_id": "BTCUSDT-PERP.BINANCE",
                "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                "data_type": "bars",
                "resolver": "algorover.market_resolution/v1",
                "requirements": {"base": "BTC"},
            },
            {
                "venue": "OKX",
                "instrument_id": "BTC-USDT-SWAP.OKX",
                "bar_type": "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL",
                "data_type": "bars",
                "resolver": "algorover.market_resolution/v1",
                "requirements": {"base": "BTC"},
            },
        ],
    }


class ApplyDiscoveredMarketsTests(unittest.TestCase):
    def test_keeps_only_discovered_venues_and_overwrites_computed_instruments(self) -> None:
        applied = apply_discovered_markets(_workspace(), _discovered())
        targets = applied["active_configuration"]["targets"]
        self.assertEqual([item["id"] for item in targets], ["BINANCE", "OKX"])
        self.assertEqual(
            targets[0]["legs"][0]["markets"][0]["instrument_id"],
            "BTCUSDT-PERP.BINANCE",
        )
        self.assertEqual(
            targets[1]["legs"][0]["markets"][0]["instrument_id"],
            "BTC-USDT-SWAP.OKX",
        )
        self.assertEqual(applied["active_configuration"]["selected_target_id"], "BINANCE")
        self.assertEqual(
            applied["active_configuration"]["locked"]["legs"][0]["markets"][0]["instrument_id"],
            "BTCUSDT-PERP.BINANCE",
        )

    def test_falls_back_when_saved_venue_is_not_discovered(self) -> None:
        applied = apply_discovered_markets(_workspace(selected="BYBIT"), _discovered())
        self.assertEqual(applied["active_configuration"]["selected_target_id"], "BINANCE")
        self.assertEqual(
            set(applied["active_configuration"]["settings"]["starting_balances"]),
            {"BINANCE"},
        )

    def test_leaves_package_venues_when_discover_returns_none_or_empty(self) -> None:
        workspace = _workspace()
        self.assertIs(apply_discovered_markets(workspace, None), workspace)
        self.assertIs(
            apply_discovered_markets(workspace, {"venues": [], "resolved_markets": []}),
            workspace,
        )

    def test_does_not_add_venues_that_the_package_cannot_save(self) -> None:
        discovered = _discovered()
        discovered["venues"] = ["BINANCE", "OKX", "ALPACA"]
        discovered["resolved_markets"].append({
            "venue": "ALPACA",
            "instrument_id": "BTC/USDT.ALPACA",
            "bar_type": "BTC/USDT.ALPACA-1-HOUR-LAST-EXTERNAL",
            "data_type": "bars",
            "resolver": "algorover.market_resolution/v1",
            "requirements": {},
        })
        applied = apply_discovered_markets(_workspace(), discovered)
        self.assertEqual(
            [item["id"] for item in applied["active_configuration"]["targets"]],
            ["BINANCE", "OKX"],
        )

    def test_detail_preset_venues_use_discovered_list(self) -> None:
        detail = {
            "name": "alpha",
            "presets": ["default", "conservative"],
            "preset_venues": {"default": ["BINANCE", "BYBIT"], "conservative": ["BINANCE"]},
        }
        applied = apply_discovered_preset_venues(detail, _discovered())
        self.assertEqual(applied["preset_venues"]["default"], ["BINANCE", "OKX"])
        self.assertEqual(applied["preset_venues"]["conservative"], ["BINANCE", "OKX"])


class WorkspaceServiceDiscoveryTests(unittest.TestCase):
    """The browser sees the markets a run resolves to; revision and digest stay those of
    the stored configuration."""

    def service(self, root: Path):
        from algorover.services.workspace import WorkspaceService

        install = SimpleNamespace(strategies_root=lambda: root)
        return WorkspaceService(install, None, {})

    def test_marketplace_install_projection_shows_discovered_markets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "alpha").mkdir()
            (root / "alpha" / ".marketplace.json").write_text(json.dumps({"slug": "alpha", "version": "1.2.3"}))
            service = self.service(root)
            workspace = _workspace()
            stored = {"workspace": workspace, "resolved_plan": {}, "workspace_revision": 0, "workspace_digest": "d" * 64}
            with patch("algorover.services.workspace._workspace_projection", return_value=dict(stored)), \
                    patch.object(service, "discover_markets", return_value=_discovered()) as discover:
                projected = service._projection(workspace)
            discover.assert_called_once_with({"strategy_slug": "alpha", "strategy_version": "1.2.3"})
            self.assertEqual([item["id"] for item in projected["workspace"]["active_configuration"]["targets"]],
                             ["BINANCE", "OKX"])
            self.assertEqual(projected["workspace_digest"], "d" * 64)
            self.assertEqual(workspace["active_configuration"]["targets"][0]["legs"][0]["markets"][0]["instrument_id"],
                             "ETHUSDT-PERP.BINANCE")

    def test_local_install_is_shown_as_stored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "alpha").mkdir()
            service = self.service(root)
            workspace = _workspace()
            with patch("algorover.services.workspace._workspace_projection",
                       return_value={"workspace": workspace, "workspace_digest": "d" * 64}), \
                    patch.object(service, "discover_markets") as discover:
                projected = service._projection(workspace)
            discover.assert_not_called()
            self.assertIs(projected["workspace"], workspace)
