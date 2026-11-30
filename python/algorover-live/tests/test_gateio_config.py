"""Gate.io adapter config helpers and AlgoRover compatibility tests."""

from __future__ import annotations

from pathlib import Path
import unittest

from algorover.venues.adapters import instantiate_config
from algorover.venues.adapters import resolve_adapter
from algorover.venues.environment import credential_requirements
from nautilus_trader.adapters.gateio.data import gateio_interval_from_bar_type
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType


class GateioConfigTests(unittest.TestCase):
    def test_gateio_adapter_is_discovered(self) -> None:
        descriptor = resolve_adapter("GATEIO")
        self.assertIn("GateioDataClientConfig", descriptor.data_config_path)
        self.assertIn("GateioLiveDataClientFactory", descriptor.data_factory_path)
        self.assertIn("GateioExecClientConfig", descriptor.exec_config_path or "")
        self.assertIn("GateioLiveExecClientFactory", descriptor.exec_factory_path or "")

    def test_instantiate_accepts_environment_demo_like_algorover(self) -> None:
        descriptor = resolve_adapter("GATEIO")
        config = instantiate_config(
            descriptor.data_config_path,
            {
                "environment": "DEMO",
                "instrument_provider": {
                    "load_all": False,
                    "load_ids": ["BTC_USDT-PERP.GATEIO"],
                },
            },
        )
        self.assertEqual(str(config.environment), "GateioEnvironment.DEMO")
        self.assertEqual(config.environment.value, "DEMO")
        self.assertTrue(config.resolved_environment().is_demo)

    def test_demo_credential_requirements(self) -> None:
        descriptor = resolve_adapter("GATEIO")
        names = {
            item["environment_variable"]
            for item in credential_requirements(descriptor, "demo")
        }
        self.assertEqual(
            names,
            {
                "GATEIO_DEMO_API_KEY",
                "GATEIO_DEMO_API_SECRET",
            },
        )

    def test_live_credential_requirements(self) -> None:
        descriptor = resolve_adapter("GATEIO")
        names = {
            item["environment_variable"]
            for item in credential_requirements(descriptor, "live")
        }
        self.assertEqual(
            names,
            {
                "GATEIO_LIVE_API_KEY",
                "GATEIO_LIVE_API_SECRET",
            },
        )

    def test_gateio_hour_bar_interval_maps_to_official_1h(self) -> None:
        bar_type = BarType.from_str("BTC_USDT-PERP.GATEIO-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(gateio_interval_from_bar_type(bar_type), "1h")

    def test_bar_to_dict_is_classmethod_for_catalog_normalize(self) -> None:
        with self.assertRaises(TypeError):
            Bar.to_dict()  # type: ignore[call-arg]


class GateioCatalogTests(unittest.TestCase):
    def test_gateio_catalog_branch_normalizes_with_bar_to_dict_classmethod(self) -> None:
        source = Path(__file__).resolve().parents[1] / "src" / "algorover" / "venues" / "gateio" / "history.py"
        text = source.read_text(encoding="utf-8")
        gateio_branch = text.split("async def _pull_gateio_bars", 1)[1].split("\ndef pull_history", 1)[0]
        self.assertIn("values = Bar.to_dict(bar)", gateio_branch)
        self.assertNotIn("values = bar.to_dict()", gateio_branch)
        self.assertIn("instruments_from_pyo3", gateio_branch)
        self.assertIn('settle=settle', gateio_branch)
        self.assertIn("contract=raw_symbol", gateio_branch)
        self.assertIn("gateio_candle_windows", gateio_branch)
        self.assertIn("_pull_gateio_archive", gateio_branch)


if __name__ == "__main__":
    unittest.main()
