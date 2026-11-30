"""Alpaca adapter config helpers and AlgoRover compatibility tests."""

from __future__ import annotations

import asyncio
from datetime import datetime
from datetime import timezone
from pathlib import Path
import unittest

from algorover.venues.adapters import instantiate_config
from algorover.venues.adapters import resolve_adapter
from algorover.venues.environment import credential_requirements
from nautilus_trader.adapters.alpaca.data import alpaca_interval_from_bar_type
from nautilus_trader.adapters.alpaca.enums import resolve_alpaca_api_credentials
from nautilus_trader.adapters.alpaca.providers import instrument_from_asset
from nautilus_trader.adapters.alpaca.symbol import alpaca_instrument_id
from nautilus_trader.adapters.alpaca.symbol import is_crypto_symbol
from nautilus_trader.adapters.alpaca.symbol import listing_from_alpaca_payload
from nautilus_trader.adapters.alpaca.symbol import parse_alpaca_instrument_id
from nautilus_trader.adapters.alpaca.symbol import parse_alpaca_symbol
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import CurrencyPair
from nautilus_trader.model.instruments import Equity


class AlpacaConfigTests(unittest.TestCase):
    def test_alpaca_adapter_is_discovered(self) -> None:
        descriptor = resolve_adapter("ALPACA")
        self.assertIn("AlpacaDataClientConfig", descriptor.data_config_path)
        self.assertIn("AlpacaLiveDataClientFactory", descriptor.data_factory_path)
        self.assertIn("AlpacaExecClientConfig", descriptor.exec_config_path or "")
        self.assertIn("AlpacaLiveExecClientFactory", descriptor.exec_factory_path or "")

    def test_instantiate_accepts_environment_demo_like_algorover(self) -> None:
        descriptor = resolve_adapter("ALPACA")
        config = instantiate_config(
            descriptor.data_config_path,
            {
                "environment": "DEMO",
                "instrument_provider": {
                    "load_all": False,
                    "load_ids": ["AAPL:NASDAQ.ALPACA"],
                },
            },
        )
        self.assertEqual(str(config.environment), "AlpacaEnvironment.DEMO")
        self.assertEqual(config.environment.value, "DEMO")
        self.assertTrue(config.resolved_environment().is_demo)

    def test_demo_credential_requirements(self) -> None:
        descriptor = resolve_adapter("ALPACA")
        names = {
            item["environment_variable"]
            for item in credential_requirements(descriptor, "demo")
        }
        self.assertEqual(
            names,
            {
                "ALPACA_DEMO_API_KEY",
                "ALPACA_DEMO_API_SECRET",
            },
        )

    def test_demo_credentials_fall_back_to_environment(self) -> None:
        import os

        previous_key = os.environ.get("ALPACA_DEMO_API_KEY")
        previous_secret = os.environ.get("ALPACA_DEMO_API_SECRET")
        os.environ["ALPACA_DEMO_API_KEY"] = "demo-key"
        os.environ["ALPACA_DEMO_API_SECRET"] = "demo-secret"
        try:
            api_key, api_secret = resolve_alpaca_api_credentials(None, None, demo=True)
            self.assertEqual(api_key, "demo-key")
            self.assertEqual(api_secret, "demo-secret")
        finally:
            if previous_key is None:
                os.environ.pop("ALPACA_DEMO_API_KEY", None)
            else:
                os.environ["ALPACA_DEMO_API_KEY"] = previous_key
            if previous_secret is None:
                os.environ.pop("ALPACA_DEMO_API_SECRET", None)
            else:
                os.environ["ALPACA_DEMO_API_SECRET"] = previous_secret

    def test_live_credential_requirements(self) -> None:
        descriptor = resolve_adapter("ALPACA")
        names = {
            item["environment_variable"]
            for item in credential_requirements(descriptor, "live")
        }
        self.assertEqual(
            names,
            {
                "ALPACA_LIVE_API_KEY",
                "ALPACA_LIVE_API_SECRET",
            },
        )

    def test_hour_bar_interval_maps_to_alpaca_1hour(self) -> None:
        bar_type = BarType.from_str("AAPL:NASDAQ.ALPACA-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(alpaca_interval_from_bar_type(bar_type), "1Hour")

    def test_four_hour_bar_interval_maps_to_alpaca_4hour(self) -> None:
        bar_type = BarType.from_str("BTC/USD:CRYPTO.ALPACA-4-HOUR-LAST-EXTERNAL")
        self.assertEqual(alpaca_interval_from_bar_type(bar_type), "4Hour")

    def test_bar_to_dict_is_classmethod_for_catalog_normalize(self) -> None:
        with self.assertRaises(TypeError):
            Bar.to_dict()  # type: ignore[call-arg]


class AlpacaSymbolTests(unittest.TestCase):
    def test_equity_id_round_trip(self) -> None:
        instrument_id = alpaca_instrument_id("AAPL", "NASDAQ")
        self.assertEqual(str(instrument_id), "AAPL:NASDAQ.ALPACA")
        native, listing = parse_alpaca_instrument_id(instrument_id)
        self.assertEqual(native, "AAPL")
        self.assertEqual(listing, "NASDAQ")
        self.assertFalse(is_crypto_symbol(native))

    def test_class_share_keeps_dot_in_native_symbol(self) -> None:
        native, listing = parse_alpaca_symbol("BRK.B:NYSE")
        self.assertEqual(native, "BRK.B")
        self.assertEqual(listing, "NYSE")

    def test_crypto_id_round_trip(self) -> None:
        instrument_id = alpaca_instrument_id("BTC/USD", "CRYPTO")
        self.assertEqual(str(instrument_id), "BTC/USD:CRYPTO.ALPACA")
        native, listing = parse_alpaca_instrument_id(InstrumentId.from_str("BTC/USD:CRYPTO.ALPACA"))
        self.assertEqual(native, "BTC/USD")
        self.assertEqual(listing, "CRYPTO")
        self.assertTrue(is_crypto_symbol(native))

    def test_symbol_without_listing_separator_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_alpaca_symbol("AAPL")

    def test_listing_uses_assets_exchange_and_falls_back_by_asset_class(self) -> None:
        self.assertEqual(listing_from_alpaca_payload({"exchange": "CRYPTO"}, "BTC/USD"), "CRYPTO")
        self.assertEqual(listing_from_alpaca_payload({"exchange": "NYSE"}, "BRK.B"), "NYSE")
        self.assertEqual(listing_from_alpaca_payload({}, "BTC/USD"), "CRYPTO")
        self.assertEqual(listing_from_alpaca_payload({}, "AAPL"), "NASDAQ")


class AlpacaInstrumentTests(unittest.TestCase):
    def test_equity_keeps_whole_share_size(self) -> None:
        instrument = instrument_from_asset(
            {"symbol": "AAPL", "exchange": "NASDAQ", "class": "us_equity", "tradable": True},
            0,
        )
        self.assertIsInstance(instrument, Equity)
        self.assertEqual(str(instrument.id), "AAPL:NASDAQ.ALPACA")
        self.assertEqual(str(instrument.min_quantity), "1")

    def test_crypto_writes_assets_exchange_into_id(self) -> None:
        instrument = instrument_from_asset(
            {
                "symbol": "BTC/USD",
                "exchange": "CRYPTO",
                "class": "crypto",
                "price_increment": "0.01",
                "min_trade_increment": "0.0001",
                "min_order_size": "0.0001",
                "tradable": True,
            },
            0,
        )
        self.assertIsInstance(instrument, CurrencyPair)
        self.assertEqual(str(instrument.id), "BTC/USD:CRYPTO.ALPACA")
        self.assertEqual(instrument.size_precision, 4)


class AlpacaCatalogTests(unittest.TestCase):
    def test_alpaca_catalog_branch_normalizes_with_bar_to_dict_classmethod(self) -> None:
        source = Path(__file__).resolve().parents[1] / "src" / "algorover" / "venues" / "alpaca" / "history.py"
        text = source.read_text(encoding="utf-8")
        self.assertIn("async def _pull_alpaca_bars", text)
        alpaca_branch = text.split("async def _pull_alpaca_bars", 1)[1].split("\ndef pull_history", 1)[0]
        self.assertIn("values = Bar.to_dict(bar)", alpaca_branch)
        self.assertNotIn("values = bar.to_dict()", alpaca_branch)


class _RecordingAlpacaHttp:
    """Return one Alpaca asset payload per requested symbol. No network."""

    async def request(self, method: str, path: str, params: dict | None = None):
        native = path.rstrip("/").rsplit("/", 1)[-1]
        return {"symbol": native, "exchange": "ARCA", "asset_class": "us_equity", "tradable": True}


class AlpacaDataClientTests(unittest.TestCase):
    def test_connect_publishes_loaded_instruments_into_the_cache(self) -> None:
        from nautilus_trader.adapters.alpaca.config import AlpacaDataClientConfig
        from nautilus_trader.adapters.alpaca.data import AlpacaDataClient
        from nautilus_trader.adapters.alpaca.providers import AlpacaInstrumentProvider
        from nautilus_trader.cache.cache import Cache
        from nautilus_trader.common.component import LiveClock
        from nautilus_trader.common.component import MessageBus
        from nautilus_trader.config import InstrumentProviderConfig
        from nautilus_trader.data.engine import DataEngine
        from nautilus_trader.model.identifiers import InstrumentId
        from nautilus_trader.model.identifiers import TraderId

        instrument_ids = [
            InstrumentId.from_str(value)
            for value in ("SPY:ARCA.ALPACA", "IWM:ARCA.ALPACA", "IYR:ARCA.ALPACA")
        ]
        loop = asyncio.new_event_loop()
        clock = LiveClock()
        msgbus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
        cache = Cache()
        DataEngine(msgbus=msgbus, cache=cache, clock=clock)
        provider = AlpacaInstrumentProvider(
            _RecordingAlpacaHttp(),
            InstrumentProviderConfig(load_ids=[str(item) for item in instrument_ids]),
        )
        client = AlpacaDataClient(
            loop=loop,
            client=_RecordingAlpacaHttp(),
            msgbus=msgbus,
            cache=cache,
            clock=clock,
            instrument_provider=provider,
            config=AlpacaDataClientConfig(),
        )
        try:
            for instrument_id in instrument_ids:
                self.assertIsNone(cache.instrument(instrument_id))
            loop.run_until_complete(client._connect())
            for instrument_id in instrument_ids:
                self.assertIsNotNone(cache.instrument(instrument_id))
        finally:
            loop.close()


class AlpacaSessionTests(unittest.TestCase):
    def test_regular_hours_keep_ny_session_bar(self) -> None:
        from nautilus_trader.adapters.alpaca.data import bar_is_regular_hours

        ts = datetime(2026, 8, 14, 14, 30, tzinfo=timezone.utc)  # 10:30 ET
        self.assertTrue(bar_is_regular_hours(ts, is_daily=False))

    def test_regular_hours_drop_premarket_bar(self) -> None:
        from nautilus_trader.adapters.alpaca.data import bar_is_regular_hours

        ts = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)  # 08:00 ET
        self.assertFalse(bar_is_regular_hours(ts, is_daily=False))


if __name__ == "__main__":
    unittest.main()
