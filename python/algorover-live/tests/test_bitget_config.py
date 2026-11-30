"""Bitget adapter config helpers and AlgoRover compatibility tests."""

from __future__ import annotations

from pathlib import Path
import unittest

from algorover.venues.adapters import instantiate_config
from algorover.venues.adapters import resolve_adapter
from algorover.venues.environment import credential_requirements
from nautilus_trader.adapters.bitget.data import bitget_interval_from_bar_type
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType


class BitgetConfigTests(unittest.TestCase):
    def test_bitget_adapter_is_discovered(self) -> None:
        descriptor = resolve_adapter("BITGET")
        self.assertIn("BitgetDataClientConfig", descriptor.data_config_path)
        self.assertIn("BitgetLiveDataClientFactory", descriptor.data_factory_path)
        self.assertIn("BitgetExecClientConfig", descriptor.exec_config_path or "")
        self.assertIn("BitgetLiveExecClientFactory", descriptor.exec_factory_path or "")

    def test_instantiate_accepts_environment_demo_like_algorover(self) -> None:
        descriptor = resolve_adapter("BITGET")
        config = instantiate_config(
            descriptor.data_config_path,
            {
                "environment": "DEMO",
                "instrument_provider": {
                    "load_all": False,
                    "load_ids": ["BTCUSDT-USDT-FUTURES.BITGET"],
                },
            },
        )
        self.assertEqual(str(config.environment), "BitgetEnvironment.DEMO")
        self.assertEqual(config.environment.value, "DEMO")

    def test_demo_credential_requirements(self) -> None:
        descriptor = resolve_adapter("BITGET")
        names = {
            item["environment_variable"]
            for item in credential_requirements(descriptor, "demo")
        }
        self.assertEqual(
            names,
            {
                "BITGET_DEMO_API_KEY",
                "BITGET_DEMO_API_SECRET",
                "BITGET_DEMO_API_PASSPHRASE",
            },
        )

    def test_bitget_hour_bar_interval_maps_to_official_1H(self) -> None:
        bar_type = BarType.from_str("BTCUSDT-USDT-FUTURES.BITGET-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(bitget_interval_from_bar_type(bar_type), "1H")

    def test_bar_to_dict_is_classmethod_for_catalog_normalize(self) -> None:
        # Cython Bar.to_dict(obj) rejects instance calls; catalog must use Bar.to_dict(bar).
        with self.assertRaises(TypeError):
            Bar.to_dict()  # type: ignore[call-arg]


class BitgetCatalogTests(unittest.TestCase):
    def test_bitget_catalog_branch_normalizes_with_bar_to_dict_classmethod(self) -> None:
        # Regression: instance bar.to_dict() raises on Cython Bar; must call Bar.to_dict(bar).
        source = Path(__file__).resolve().parents[1] / "src" / "algorover" / "venues" / "bitget" / "history.py"
        text = source.read_text(encoding="utf-8")
        bitget_branch = text.split("async def _pull_bitget_bars", 1)[1].split("\ndef pull_history", 1)[0]
        self.assertIn("values = Bar.to_dict(bar)", bitget_branch)
        self.assertNotIn("values = bar.to_dict()", bitget_branch)
        self.assertIn("instruments_from_pyo3", bitget_branch)


if __name__ == "__main__":
    unittest.main()
