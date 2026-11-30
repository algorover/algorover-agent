from __future__ import annotations

import importlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from algorover_core.runtime_operations import OwnerFailure

from support.stub_tasks import StubJobs
from entitlement_fixtures import open_access
from algorover_core.trading.protocol import ProtocolError

from algorover.venues.live_instruments import (
    confirm_live_instrument,
    confirm_live_instrument_from_provider,
    confirm_resolved_market_over_http,
    initialize_and_confirm_live_instrument,
    live_instrument_protocol_error,
    live_instrument_provider_ref,
    open_public_live_instrument_provider,
)
from algorover.venues.preflight import (
    RuntimePreflightError,
    discover_manifest_markets,
    discover_venues_for_requirements,
    evaluate_exception_preflight,
    pinned_market_cli_args,
    provided_exception_capabilities,
    require_pinned_market,
    resolve_logical_market,
    v2_live_exception_requirements,
)


def _btc_usdt_perp_hour() -> dict[str, object]:
    return {
        "family": "pair",
        "base": "BTC",
        "quote": "USDT",
        "instrument_kind": "perpetual",
        "settlement": "USDT",
        "contract_form": "linear",
        "data": {"type": "bars", "interval": "1h", "price_type": "last"},
    }


class V2RuntimePreflightTests(unittest.TestCase):
    def test_live_start_rejects_missing_exception_capability_versions(self) -> None:
        required = v2_live_exception_requirements()
        self.assertIn("order_reject", required)
        self.assertIn("partial_fill", required)
        self.assertIn("unknown_fill", required)
        self.assertIn("disconnect", required)
        self.assertIn("restart_guard", required)
        with self.assertRaisesRegex(RuntimePreflightError, "exception_capability_unavailable"):
            evaluate_exception_preflight({}, required, mode="live")

    def test_runtime_declares_the_five_exception_capability_versions(self) -> None:
        provided = provided_exception_capabilities()
        for name in v2_live_exception_requirements():
            self.assertEqual(provided[name], "1.0.0")

    def test_backtest_may_start_when_exception_capabilities_are_missing(self) -> None:
        required = v2_live_exception_requirements()
        provided = provided_exception_capabilities()
        evaluate_exception_preflight(provided, required, mode="backtest")

    def test_live_start_accepts_exception_capabilities_only_when_all_required_versions_exist(self) -> None:
        required = v2_live_exception_requirements()
        provided = {name: "1.0.0" for name in required}
        evaluate_exception_preflight(provided, required, mode="live")

    def test_resolver_returns_one_binance_linear_perpetual_market(self) -> None:
        resolved = resolve_logical_market(_btc_usdt_perp_hour(), "BINANCE")
        self.assertEqual(resolved["venue"], "BINANCE")
        self.assertEqual(resolved["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(resolved["bar_type"], "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(resolved["data_type"], "bars")
        self.assertEqual(resolved["resolver"], "algorover.market_resolution/v1")

    def test_bar_interval_market_discovery_matches_both_venue_presets(self) -> None:
        for interval, bar_interval in (
            ("1m", "1-MINUTE"), ("1-minute", "1-MINUTE"),
            ("3m", "3-MINUTE"), ("3-minute", "3-MINUTE"),
            ("5m", "5-MINUTE"), ("5-minute", "5-MINUTE"),
            ("15m", "15-MINUTE"), ("15-minute", "15-MINUTE"),
            ("30m", "30-MINUTE"), ("30-minute", "30-MINUTE"),
            ("1h", "1-HOUR"), ("1-hour", "1-HOUR"),
            ("2h", "2-HOUR"), ("2-hour", "2-HOUR"),
            ("4h", "4-HOUR"), ("4-hour", "4-HOUR"),
            ("1d", "1-DAY"), ("1-day", "1-DAY"),
            ("12h", "12-HOUR"), ("3d", "3-DAY"), ("3-day", "3-DAY"),
            ("3-MINUTE", "3-MINUTE"), ("3-Minute", "3-MINUTE"),
            ("2-HOUR", "2-HOUR"), ("1-DAY", "1-DAY"),
            ("3M", "3-MINUTE"), ("2H", "2-HOUR"), ("1D", "1-DAY"),
        ):
            with self.subTest(interval=interval):
                expected = {
                    "BINANCE": ("BTCUSDT-PERP.BINANCE", f"BTCUSDT-PERP.BINANCE-{bar_interval}-LAST-EXTERNAL"),
                    "OKX": ("BTC-USDT-SWAP.OKX", f"BTC-USDT-SWAP.OKX-{bar_interval}-LAST-EXTERNAL"),
                }
                requirements = _btc_usdt_perp_hour()
                requirements["data"] = {"type": "bars", "interval": interval, "price_type": "last"}
                discovered = discover_manifest_markets(
                    {"market_requirements": requirements}, ["BINANCE", "OKX"],
                )
                self.assertEqual(
                    {market["venue"]: (market["instrument_id"], market["bar_type"])
                     for market in discovered["resolved_markets"]},
                    expected,
                )
                for venue, (instrument_id, bar_type) in expected.items():
                    self.assertEqual(
                        resolve_logical_market(requirements, venue, preset_markets=[{
                            "venue": venue,
                            "instrument_id": instrument_id,
                            "bar_type": bar_type,
                        }])["bar_type"],
                        bar_type,
                    )

    def test_resolver_rejects_malformed_bar_intervals(self) -> None:
        for interval in ("", "0m", "01h", "30", "30x", "-2h", "2hours", " 2h",
                         "0-MINUTE", "03-MINUTE", "3-MINUTES", "1-MONTH", "3-MINUTE "):
            with self.subTest(interval=interval):
                requirements = _btc_usdt_perp_hour()
                requirements["data"] = {"type": "bars", "interval": interval, "price_type": "last"}
                with self.assertRaisesRegex(RuntimePreflightError, "market_resolution: data interval is unsupported"):
                    resolve_logical_market(requirements, "BINANCE")

    def test_resolver_rejects_unsupported_venue_or_ambiguous_preset_markets(self) -> None:
        with self.assertRaisesRegex(RuntimePreflightError, "market_resolution"):
            resolve_logical_market(_btc_usdt_perp_hour(), "UNKNOWN")
        with self.assertRaisesRegex(RuntimePreflightError, "market_resolution"):
            resolve_logical_market(
                _btc_usdt_perp_hour(),
                "BINANCE",
                preset_markets=[
                    {
                        "instrument_id": "BTCUSDT-PERP.BINANCE",
                        "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                        "venue": "BINANCE",
                    },
                    {
                        "instrument_id": "ETHUSDT-PERP.BINANCE",
                        "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                        "venue": "BINANCE",
                    },
                ],
            )

    def test_resolver_accepts_multiple_bars_for_the_same_instrument(self) -> None:
        resolved = resolve_logical_market(
            _btc_usdt_perp_hour(),
            "BINANCE",
            preset_markets=[
                {
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                },
                {
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                },
            ],
        )
        self.assertEqual(resolved["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(resolved["bar_type"], "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")

    def test_resolver_rejects_preset_instrument_that_disagrees_with_requirements(self) -> None:
        with self.assertRaisesRegex(RuntimePreflightError, "market_resolution"):
            resolve_logical_market(
                _btc_usdt_perp_hour(),
                "BINANCE",
                preset_markets=[
                    {
                        "instrument_id": "ETHUSDT-PERP.BINANCE",
                        "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                        "venue": "BINANCE",
                    },
                ],
            )

    def test_resolver_accepts_matching_preset_market_and_lists_known_venues(self) -> None:
        resolved = resolve_logical_market(
            _btc_usdt_perp_hour(),
            "BINANCE",
            preset_markets=[
                {
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                },
            ],
        )
        self.assertEqual(resolved["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(
            discover_venues_for_requirements(_btc_usdt_perp_hour(), ["BINANCE", "OKX", "ALPACA"]),
            ["BINANCE", "OKX"],
        )

    def test_discover_manifest_markets_lists_one_resolved_market_per_supported_venue(self) -> None:
        discovered = discover_manifest_markets(
            {"market_requirements": _btc_usdt_perp_hour()},
            ["BINANCE", "OKX", "ALPACA"],
        )
        self.assertEqual(discovered["venues"], ["BINANCE", "OKX"])
        self.assertEqual(
            [item["instrument_id"] for item in discovered["resolved_markets"]],
            ["BTCUSDT-PERP.BINANCE", "BTC-USDT-SWAP.OKX"],
        )
        self.assertEqual(
            discover_manifest_markets({"slug": "legacy"}, ["BINANCE"]),
            {"market_requirements": None, "venues": [], "resolved_markets": []},
        )

    def test_confirm_live_instrument_accepts_only_the_resolved_id_from_live_set(self) -> None:
        resolved = resolve_logical_market(_btc_usdt_perp_hour(), "BINANCE")
        confirmed = confirm_live_instrument(
            resolved,
            ["ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"],
        )
        self.assertEqual(confirmed["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertTrue(confirmed["live_confirmed"])
        self.assertEqual(confirmed["live_source"], "algorover.live_instrument_lookup/v1")
        with self.assertRaisesRegex(RuntimePreflightError, "live_instrument_unavailable"):
            confirm_live_instrument(resolved, ["ETHUSDT-PERP.BINANCE"])

    def test_confirm_live_instrument_from_provider_uses_adapter_find(self) -> None:
        resolved = resolve_logical_market(_btc_usdt_perp_hour(), "BINANCE")

        class _Provider:
            def find(self, instrument_id: object) -> object | None:
                if str(instrument_id) == "BTCUSDT-PERP.BINANCE":
                    return instrument_id
                return None

        confirmed = confirm_live_instrument_from_provider(resolved, _Provider())
        self.assertTrue(confirmed["live_confirmed"])
        self.assertEqual(confirmed["live_source"], "algorover.live_instrument_lookup/v1")
        with self.assertRaisesRegex(RuntimePreflightError, "live_instrument_unavailable"):
            confirm_live_instrument_from_provider(
                resolved,
                type("Missing", (), {"find": lambda self, instrument_id: None})(),
            )

    def test_live_instrument_provider_ref_maps_deployable_crypto_venues(self) -> None:
        expected = {
            "ASTER": "nautilus_trader.adapters.aster.providers:AsterInstrumentProvider",
            "BINANCE": "nautilus_trader.adapters.binance.futures.providers:BinanceFuturesInstrumentProvider",
            "OKX": "nautilus_trader.adapters.okx.providers:OKXInstrumentProvider",
            "BYBIT": "nautilus_trader.adapters.bybit.providers:BybitInstrumentProvider",
            "BITGET": "nautilus_trader.adapters.bitget.providers:BitgetInstrumentProvider",
            "GATEIO": "nautilus_trader.adapters.gateio.providers:GateioInstrumentProvider",
            "HYPERLIQUID": "nautilus_trader.adapters.hyperliquid.providers:HyperliquidInstrumentProvider",
            "KRAKEN": "nautilus_trader.adapters.kraken.providers:KrakenInstrumentProvider",
            "ALPACA": "nautilus_trader.adapters.alpaca.providers:AlpacaInstrumentProvider",
            "BITHUMB": "nautilus_trader.adapters.bithumb.providers:BithumbInstrumentProvider",
            "UPBIT": "nautilus_trader.adapters.upbit.providers:UpbitInstrumentProvider",
        }
        for venue, ref in expected.items():
            with self.subTest(venue=venue):
                self.assertEqual(live_instrument_provider_ref(venue), ref)
        with self.assertRaisesRegex(RuntimePreflightError, "live_instrument_unavailable"):
            live_instrument_provider_ref("UNKNOWN")

    def test_aster_live_lookup_confirms_only_the_requested_trading_instrument(self) -> None:
        from nautilus_trader.adapters.aster.http import AsterError, AsterHttpClient
        from test_aster_history import BTC_MARKET

        resolved = resolve_logical_market({**_btc_usdt_perp_hour(), "base": "SOL"}, "ASTER")
        market = {**BTC_MARKET, "symbol": "SOLUSDT", "pair": "SOLUSDT", "baseAsset": "SOL"}
        with patch("algorover.venues.live_instruments._proxy_url", return_value="http://localhost:9999"):
            first = open_public_live_instrument_provider("ASTER", instrument_id=resolved["instrument_id"])
            second = open_public_live_instrument_provider("ASTER", instrument_id=resolved["instrument_id"])
        self.assertIsNot(first._http, second._http)
        self.assertIsNone(first._http.account_address)
        self.assertIsNone(first._http.signer)

        request = AsyncMock(return_value={"symbols": [BTC_MARKET, market]})
        with patch.object(AsterHttpClient, "request", request):
            confirmed = confirm_resolved_market_over_http(resolved)
        request.assert_awaited_once_with("GET", "/fapi/v3/exchangeInfo")
        self.assertEqual(confirmed["instrument_id"], "SOLUSDT-PERP.ASTER")
        self.assertTrue(confirmed["live_confirmed"])

        # Parse simulated responses with the real querier, telling "definitely not tradable" apart from "cannot be verified".
        cases = (
            ({"symbols": [BTC_MARKET]}, None, "instrument_not_listed"),
            ({"symbols": [{**market, "status": "HALT"}]}, None, "instrument_not_listed"),
            ({"symbols": [{**market, "filters": []}]}, None, "venue_listing_unavailable"),
            ({"unexpected": []}, None, "venue_listing_unavailable"),
            ({"symbols": {}}, None, "venue_listing_unavailable"),
            ({"symbols": [{key: value for key, value in market.items() if key != "status"}]},
             None, "venue_listing_unavailable"),
            (None, TimeoutError("timed out"), "venue_listing_unavailable"),
            (None, AsterError("HTTP 429"), "venue_listing_unavailable"),
        )
        for payload, failure, expected_code in cases:
            with self.subTest(payload=payload, failure=failure), patch.object(
                AsterHttpClient, "request", AsyncMock(return_value=payload, side_effect=failure),
            ):
                with self.assertRaises(RuntimePreflightError) as caught:
                    confirm_resolved_market_over_http(resolved)
                error = live_instrument_protocol_error(caught.exception, resolved)
                self.assertEqual(error.code, expected_code)
                self.assertEqual(error.parameters["instrument_ids"], ["SOLUSDT-PERP.ASTER"])

    def test_every_public_opener_has_a_provider_ref(self) -> None:
        """EP-500: an opener without a ref is refused before it is reached."""
        from algorover.venues import live_instruments

        from algorover.venues.registry import venue_hook

        venues = [path.parent.name.upper() for path in Path(live_instruments.__file__).parent.glob("*/instruments.py")]
        opened = {venue for venue in venues if venue_hook(venue, "instruments", "open_public_provider") is not None}
        refs = {venue: venue_hook(venue, "instruments", "PROVIDER_REF") for venue in venues}
        self.assertEqual(opened, {venue for venue, ref in refs.items() if ref is not None})
        for venue, ref in refs.items():
            module, _, name = ref.partition(":")
            with self.subTest(venue=venue):
                self.assertEqual(getattr(importlib.import_module(module), name).__name__, name)

    def test_upbit_live_confirmation_reaches_the_upbit_opener(self) -> None:
        from algorover.venues import live_instruments

        class Provider:
            def initialize(self):
                return None

            def find(self, instrument_id):
                return "BTC-USDT.UPBIT" if str(instrument_id) == "BTC-USDT.UPBIT" else None

        opened = []

        def opener(instrument_id):
            opened.append(instrument_id)
            return Provider()

        resolved = {"venue": "UPBIT", "instrument_id": "BTC-USDT.UPBIT"}
        with patch("algorover.venues.upbit.instruments.open_public_provider", opener):
            confirmed = confirm_resolved_market_over_http(resolved)
        self.assertEqual(opened, ["BTC-USDT.UPBIT"])
        self.assertTrue(confirmed["live_confirmed"])

    def test_public_providers_ignore_unmapped_okx_credentials(self) -> None:
        samples = {
            "BINANCE": ("BTCUSDT-PERP.BINANCE", "BinanceFuturesInstrumentProvider"),
            "OKX": ("SOL-USDT-SWAP.OKX", "OKXInstrumentProvider"),
            "BYBIT": ("BTCUSDT-LINEAR.BYBIT", "BybitInstrumentProvider"),
            "BITGET": ("BTCUSDT-USDT-FUTURES.BITGET", "BitgetInstrumentProvider"),
            "GATEIO": ("BTC_USDT-PERP.GATEIO", "GateioInstrumentProvider"),
            "HYPERLIQUID": ("BTC-USD-PERP.HYPERLIQUID", "HyperliquidInstrumentProvider"),
            "KRAKEN": ("PF_XBTUSD.KRAKEN", "KrakenInstrumentProvider"),
        }
        removed = ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE")
        with patch.dict(os.environ, {"OKX_LIVE_API_KEY": "live-key", "OKX_LIVE_API_SECRET": "live-secret",
                                     "OKX_LIVE_API_PASSPHRASE": "live-pass"}, clear=False):
            for name in removed:
                os.environ.pop(name, None)
            try:
                from nautilus_trader.adapters.okx.factories import get_cached_okx_http_client
                cached = get_cached_okx_http_client.cache_info().currsize
            except ImportError:
                cached = None
            for venue, (instrument_id, class_name) in samples.items():
                with self.subTest(venue=venue):
                    try:
                        provider = open_public_live_instrument_provider(venue, instrument_id=instrument_id)
                    except RuntimePreflightError as error:
                        self.assertIn("nautilus_trader unavailable", str(error))
                        return
                    self.assertEqual(type(provider).__name__, class_name)
                    self.assertNotIn("OKX_API_KEY", str(getattr(provider, "_client", "")))
            if cached is not None:
                from nautilus_trader.adapters.okx.factories import get_cached_okx_http_client
                self.assertEqual(get_cached_okx_http_client.cache_info().currsize, cached)
                provider = open_public_live_instrument_provider("OKX", instrument_id="SOL-USDT-SWAP.OKX")
                self.assertEqual(provider._client.api_key, "PUBLIC_DATA_ONLY")

    def test_alpaca_provider_uses_the_account_live_credentials(self) -> None:
        instrument_id = "SPY:ARCA.ALPACA"
        market = {"venue": "ALPACA", "instrument_id": instrument_id}
        removed = ("ALPACA_LIVE_API_KEY", "ALPACA_LIVE_API_SECRET")
        with patch.dict(os.environ, {"ALPACA_DEMO_API_KEY": "paper-key", "ALPACA_DEMO_API_SECRET": "paper-secret"},
                        clear=False):
            for name in removed:
                os.environ.pop(name, None)
            with self.assertRaises(RuntimePreflightError) as missing_provider:
                open_public_live_instrument_provider("ALPACA", instrument_id=instrument_id)
            refused = live_instrument_protocol_error(missing_provider.exception, market)
            self.assertEqual(refused.code, "credentials_missing")
            self.assertEqual(refused.parameters["missing"], ["ALPACA_LIVE_API_KEY", "ALPACA_LIVE_API_SECRET"])
            try:
                from nautilus_trader.adapters.alpaca.factories import _cached_alpaca_http_client
                cached = _cached_alpaca_http_client.cache_info().currsize
            except ImportError:
                return
            with patch.dict(os.environ, {"ALPACA_LIVE_API_KEY": "live-key", "ALPACA_LIVE_API_SECRET": "live-secret"}):
                provider = open_public_live_instrument_provider("ALPACA", instrument_id=instrument_id)
            self.assertEqual(type(provider).__name__, "AlpacaInstrumentProvider")
            self.assertEqual((provider._client.api_key, provider._client.api_secret, provider._client.demo),
                             ("live-key", "live-secret", False))
            self.assertEqual(provider._client.base_url, "https://api.alpaca.markets")
            self.assertEqual(_cached_alpaca_http_client.cache_info().currsize, cached)

    def test_live_instrument_failures_keep_their_own_codes(self) -> None:
        market = {"venue": "OKX", "instrument_id": "SOL-USDT-SWAP.OKX"}
        missing = live_instrument_protocol_error(
            RuntimePreflightError("live_instrument_unavailable", "SOL-USDT-SWAP.OKX"),
            market,
        )
        self.assertEqual(missing.code, "instrument_not_listed")
        self.assertEqual(missing.parameters["instrument_ids"], ["SOL-USDT-SWAP.OKX"])
        credential = live_instrument_protocol_error(
            RuntimePreflightError(
                "live_instrument_unavailable",
                "environment variable 'OKX_API_KEY' must be set",
            ),
            market,
        )
        self.assertEqual(credential.code, "credentials_missing")
        self.assertEqual(credential.parameters["missing"], ["OKX_API_KEY"])
        offline = live_instrument_protocol_error(
            RuntimePreflightError("live_instrument_unavailable", "Network error: HTTP error occurred"),
            market,
        )
        self.assertEqual(offline.code, "venue_listing_unavailable")
        self.assertEqual(offline.parameters["reason"], "market_data_network_unreachable")
        unsupported = live_instrument_protocol_error(
            RuntimePreflightError("live_instrument_unavailable", "venue UNKNOWN has no live instrument provider"),
            {"venue": "UNKNOWN", "instrument_id": "AAPL:ARCA.ALPACA"},
        )
        self.assertEqual(unsupported.code, "venue_capability_insufficient")

    def test_initialize_and_confirm_live_instrument_initializes_before_find(self) -> None:
        resolved = resolve_logical_market(_btc_usdt_perp_hour(), "BINANCE")
        order: list[str] = []

        class _Provider:
            async def initialize(self, reload: bool = False) -> None:
                order.append("initialize")

            def find(self, instrument_id: object) -> object | None:
                order.append("find")
                if str(instrument_id) == "BTCUSDT-PERP.BINANCE":
                    return instrument_id
                return None

        confirmed = initialize_and_confirm_live_instrument(resolved, _Provider())
        self.assertEqual(order, ["initialize", "find"])
        self.assertTrue(confirmed["live_confirmed"])
        with self.assertRaisesRegex(RuntimePreflightError, "live_instrument_unavailable"):
            initialize_and_confirm_live_instrument(
                resolved,
                type("Broken", (), {"initialize": lambda self: (_ for _ in ()).throw(RuntimeError("http"))})(),
            )

    def test_open_public_live_instrument_provider_uses_binance_futures_provider(self) -> None:
        try:
            from nautilus_trader.adapters.binance.futures.providers import (
                BinanceFuturesInstrumentProvider,
            )
        except ImportError:
            with self.assertRaisesRegex(RuntimePreflightError, "live_instrument_unavailable"):
                open_public_live_instrument_provider(
                    "BINANCE",
                    instrument_id="BTCUSDT-PERP.BINANCE",
                )
            return
        provider = open_public_live_instrument_provider(
            "BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
        )
        self.assertIsInstance(provider, BinanceFuturesInstrumentProvider)

    def test_demo_and_backtest_commands_pin_the_same_computed_instrument(self) -> None:
        computed = resolve_logical_market(_btc_usdt_perp_hour(), "BINANCE")
        configuration = {
            "preset": "default",
            "venue": "BINANCE",
            "resolved_market": computed,
        }
        self.assertEqual(
            pinned_market_cli_args(configuration),
            [
                "--instrument-id",
                "BTCUSDT-PERP.BINANCE",
                "--bar-type",
                "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            ],
        )
        require_pinned_market(
            [{
                "instrument_id": "BTCUSDT-PERP.BINANCE",
                "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                "venue": "BINANCE",
            }],
            instrument_id=computed["instrument_id"],
            bar_type=computed["bar_type"],
        )
        with self.assertRaisesRegex(RuntimePreflightError, "market_resolution"):
            require_pinned_market(
                [{
                    "instrument_id": "ETHUSDT-PERP.BINANCE",
                    "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                }],
                instrument_id=computed["instrument_id"],
                bar_type=computed["bar_type"],
            )
        self.assertEqual(pinned_market_cli_args({"preset": "default", "venue": "BINANCE"}), [])

    def test_trading_prepare_confirms_resolved_market_over_http_for_live_only(self) -> None:
        from types import SimpleNamespace

        from algorover.trading_engine.prepare import apply_manifest_preflight

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            strategy_dir = root / "alpha"
            strategy_dir.mkdir()
            (strategy_dir / "marketplace.json").write_text(
                json.dumps(
                    {
                        "market_requirements": _btc_usdt_perp_hour(),
                        "v2_admission": {"consumption_status": "research_only"},
                    }
                ),
                encoding="utf-8",
            )
            record = {
                "venues": [{"adapter": "BINANCE"}],
                "markets": [{
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                }],
            }
            strategy = SimpleNamespace(name="alpha")
            with patch("algorover.packages.root.strategies_root", return_value=root), patch(
                "algorover.venues.live_instruments.confirm_resolved_market_over_http",
                side_effect=RuntimePreflightError("live_instrument_unavailable", "BTCUSDT-PERP.BINANCE"),
            ):
                with self.assertRaises(ProtocolError) as refused:
                    apply_manifest_preflight(strategy, record, "live")
                self.assertEqual(refused.exception.code, "instrument_not_listed")
                demo = {
                    "venues": list(record["venues"]),
                    "markets": list(record["markets"]),
                }
                apply_manifest_preflight(strategy, demo, "demo")
            self.assertEqual(demo["resolved_market"]["instrument_id"], "BTCUSDT-PERP.BINANCE")
            self.assertNotIn("live_confirmed", demo["resolved_market"])


class V2RuntimeResolveWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        # Runs ask the Marketplace about strategies installed without an access mode; these are open.
        patcher = patch("algorover.marketplace_client.account.strategy_access", side_effect=open_access)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _install_v2(self, root: Path) -> None:
        strategy = root / "accounts" / ("a" * 64) / "strategies" / "alpha"
        (strategy / "configs").mkdir(parents=True)
        (strategy / ".marketplace.json").write_text(
            json.dumps({
                "source": "algorover-marketplace",
                "slug": "alpha",
                "version": "1.2.3",
                "package_sha256": "b" * 64,
            }),
        )
        (strategy / "marketplace.json").write_text(
            json.dumps({
                "manifest_version": 2,
                "slug": "alpha",
                "version": "1.2.3",
                "market_requirements": _btc_usdt_perp_hour(),
                "v2_admission": {"consumption_status": "research_only"},
            }),
        )
        (strategy / "configs" / "default.json").write_text("{}")

    def _adapter(self, root: Path, markets: list[dict[str, str]], **owners):
        from algorover.runtime_operations import LiveRuntimeOperations

        return LiveRuntimeOperations(
            root,
            runtime_id=f"sha256:{'9' * 64}",
            account_owner=lambda: "a" * 64,
            search_owner=lambda arguments: {"strategies": []},
            inspect_owner=lambda arguments: {"strategy": {}},
            recommend_owner=lambda arguments: {"cards": []},
            jobs=StubJobs(root / "runtime-jobs"),
            detail_owner=lambda arguments: {"config_schema": {"type": "object", "additionalProperties": True}},
            config_owner=owners.get(
                "config_owner",
                lambda arguments: {
                    "venue": arguments.get("venue") or "BINANCE",
                    "config": {"strategy": {}, "backtest": {"markets": markets}},
                },
            ),
        )

    def test_configuration_resolve_attaches_resolved_market(self) -> None:
        matching = [{
            "instrument_id": "BTCUSDT-PERP.BINANCE",
            "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "venue": "BINANCE",
        }]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            adapter = self._adapter(root, matching)
            request = {
                "strategy_slug": "alpha",
                "strategy_version": "1.2.3",
                "preset": "default",
                "overrides": {"venue": "BINANCE"},
                "account_ref": "a" * 64,
            }
            resolved = adapter.execute("strategy.configuration.resolve", request).output
            self.assertEqual(
                resolved["resolved_configuration"]["resolved_market"]["instrument_id"],
                "BTCUSDT-PERP.BINANCE",
            )

    def test_lark_uppercase_interval_discovers_and_resolves_dydx_market(self) -> None:
        # EP-366: reuse the published Lark/Plover ETH, 3-MINUTE, LAST declaration and go through the real product operation entry.
        market = {
            "instrument_id": "ETH-USD-PERP.DYDX",
            "bar_type": "ETH-USD-PERP.DYDX-3-MINUTE-LAST-EXTERNAL",
            "venue": "DYDX",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            manifest_path = root / "accounts" / ("a" * 64) / "strategies" / "alpha" / "marketplace.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["market_requirements"]["base"] = "ETH"
            manifest["market_requirements"]["data"] = {
                "type": "bars", "interval": "3-MINUTE", "price_type": "LAST",
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            adapter = self._adapter(root, [market])
            identity = {"strategy_slug": "alpha", "strategy_version": "1.2.3"}
            discovered = adapter.execute("strategy.market.discover", {
                **identity, "available_venues": ["DYDX"],
            }).output
            self.assertEqual(discovered["resolved_markets"][0]["bar_type"], market["bar_type"])
            resolved = adapter.execute("strategy.configuration.resolve", {
                **identity, "preset": "default", "overrides": {"venue": "DYDX"},
                "account_ref": "a" * 64,
            }).output["resolved_configuration"]["resolved_market"]
            self.assertEqual(resolved["instrument_id"], market["instrument_id"])
            self.assertEqual(resolved["bar_type"], market["bar_type"])
            self.assertEqual(resolved["requirements"]["data"]["interval"], "3-MINUTE")
            self.assertEqual(json.loads(manifest_path.read_text(encoding="utf-8")), manifest)

    def test_configuration_resolve_rejects_preset_that_disagrees_with_requirements(self) -> None:
        disagreeing = [{
            "instrument_id": "ETHUSDT-PERP.BINANCE",
            "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "venue": "BINANCE",
        }]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            adapter = self._adapter(root, disagreeing)
            with self.assertRaises(OwnerFailure) as failure:
                adapter.execute(
                    "strategy.configuration.resolve",
                    {
                        "strategy_slug": "alpha",
                        "strategy_version": "1.2.3",
                        "preset": "default",
                        "overrides": {"venue": "BINANCE"},
                        "account_ref": "a" * 64,
                    },
                )
            self.assertEqual(failure.exception.code, "market_resolution")

    def test_market_discover_lists_supported_venues_without_selecting_one(self) -> None:
        matching = [{
            "instrument_id": "BTCUSDT-PERP.BINANCE",
            "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "venue": "BINANCE",
        }]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            adapter = self._adapter(root, matching)
            discovered = adapter.execute(
                "strategy.market.discover",
                {
                    "strategy_slug": "alpha",
                    "strategy_version": "1.2.3",
                    "available_venues": ["BINANCE", "OKX", "ALPACA"],
                },
            ).output
            self.assertEqual(discovered["venues"], ["BINANCE", "OKX"])
            self.assertEqual(
                [item["instrument_id"] for item in discovered["resolved_markets"]],
                ["BTCUSDT-PERP.BINANCE", "BTC-USDT-SWAP.OKX"],
            )

    def test_trading_and_backtest_use_the_same_computed_instrument(self) -> None:
        matching = [{
            "instrument_id": "BTCUSDT-PERP.BINANCE",
            "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "venue": "BINANCE",
        }]
        captured: dict[str, dict[str, object]] = {}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            adapter = self._adapter(root, matching)
            request = {
                "strategy_slug": "alpha",
                "strategy_version": "1.2.3",
                "preset": "default",
                "overrides": {"venue": "BINANCE"},
                "account_ref": "a" * 64,
            }
            resolved = adapter.execute("strategy.configuration.resolve", request).output
            execution = {
                **request,
                "package_digest": resolved["package_digest"],
                "config_schema_digest": resolved["config_schema_digest"],
                "idempotency_key": "demo-market-key-0001",
            }
            from algorover.trading_engine.prepare import trading_arguments

            demo = trading_arguments("demo", "BINANCE", "alpha", resolved["resolved_configuration"])
            with patch("algorover_backtest_core.preset_schema.resolve_preset", return_value={}):
                started = adapter.execute("backtest.run.start", {**execution, "idempotency_key": "backtest-market-key-01"})
            deadline = time.monotonic() + 20
            while "backtest" not in captured and time.monotonic() < deadline:
                status = adapter.jobs.status(started.job_ref, owner_scope="a" * 64)
                if status["state"] == "completed":
                    captured["backtest"] = status["result"]["arguments"]["resolved_market"]
                time.sleep(0.02)
            self.assertEqual(demo.instrument_id, "BTCUSDT-PERP.BINANCE")
            self.assertEqual(demo.instrument_id, captured["backtest"]["instrument_id"])
            self.assertEqual(demo.bar_type, captured["backtest"]["bar_type"])

    def test_resolve_rejects_preset_values_outside_parameter_definitions(self) -> None:
        matching = [{
            "instrument_id": "BTCUSDT-PERP.BINANCE",
            "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
            "venue": "BINANCE",
        }]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._install_v2(root)
            manifest_path = root / "accounts" / ("a" * 64) / "strategies" / "alpha" / "marketplace.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["parameter_definitions"] = [{
                "name": "stop_loss_pct",
                "path": "strategy.stop_loss_pct",
                "role": "strategy_private",
                "value_source": "configs/default.json",
                "editable": True,
                "value_type": "number",
                "constraints": {"exclusive_minimum": 0},
            }]
            manifest_path.write_text(json.dumps(manifest))
            stop_loss = {"value": 0}
            adapter = self._adapter(
                root,
                matching,
                config_owner=lambda arguments: {
                    "venue": "BINANCE",
                    "config": {
                        "strategy": {"stop_loss_pct": stop_loss["value"]},
                        "backtest": {"markets": matching},
                    },
                },
            )
            request = {
                "strategy_slug": "alpha",
                "strategy_version": "1.2.3",
                "preset": "default",
                "overrides": {"venue": "BINANCE"},
                "account_ref": "a" * 64,
            }
            with self.assertRaises(OwnerFailure) as failure:
                adapter.execute("strategy.configuration.resolve", request)
            self.assertEqual(failure.exception.code, "parameter_constraint")
            stop_loss["value"] = 8.0
            accepted = adapter.execute("strategy.configuration.resolve", request).output
            self.assertEqual(
                accepted["resolved_configuration"]["parameter_definitions"][0]["path"],
                "strategy.stop_loss_pct",
            )


class ParameterDefinitionConstraintTests(unittest.TestCase):
    def test_exclusive_minimum_rejects_zero_and_keeps_positive_stop(self) -> None:
        from algorover.venues.parameter_definitions import apply_parameter_definition_constraints

        definitions = [{
            "name": "stop_loss_pct",
            "path": "strategy.stop_loss_pct",
            "constraints": {"exclusive_minimum": 0},
        }]
        apply_parameter_definition_constraints({"stop_loss_pct": 8.0}, definitions)
        with self.assertRaisesRegex(RuntimePreflightError, "parameter_constraint"):
            apply_parameter_definition_constraints({"stop_loss_pct": 0}, definitions)
        with self.assertRaisesRegex(RuntimePreflightError, "parameter_constraint"):
            apply_parameter_definition_constraints({"stop_loss_pct": -1}, definitions)

    def test_missing_definitions_leave_legacy_values_unchanged(self) -> None:
        from algorover.venues.parameter_definitions import apply_parameter_definition_constraints

        apply_parameter_definition_constraints({"stop_loss_pct": 0}, None)
        apply_parameter_definition_constraints({"stop_loss_pct": 0}, [])

    def test_positive_exclusive_minimum_rejects_near_zero_stop(self) -> None:
        from algorover.venues.parameter_definitions import apply_parameter_definition_constraints

        definitions = [{
            "name": "stop_loss_pct",
            "path": "strategy.stop_loss_pct",
            "constraints": {"exclusive_minimum": 0.1},
        }]
        apply_parameter_definition_constraints({"stop_loss_pct": 0.4}, definitions)
        with self.assertRaisesRegex(RuntimePreflightError, "parameter_constraint"):
            apply_parameter_definition_constraints({"stop_loss_pct": 0.05}, definitions)
        with self.assertRaisesRegex(RuntimePreflightError, "parameter_constraint"):
            apply_parameter_definition_constraints({"stop_loss_pct": 1e-12}, definitions)


if __name__ == "__main__":
    unittest.main()
