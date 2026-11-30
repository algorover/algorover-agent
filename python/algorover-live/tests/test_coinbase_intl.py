"""Coinbase data stage: fixed responses, a temporary catalog and the error/recovery paths."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
from urllib.error import HTTPError

from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.coinbase_intl import history as cb
from algorover.backtesting import download as catalog
from algorover.venues.adapters import resolve_adapter
from algorover.strategies import workspace
from algorover.venues.listing import parse_listing
from algorover.venues.bar_synthesis import history_source_bar_type, aggregate_ohlc
from algorover.venues.capabilities import venue_gaps
from algorover_core.venue_catalog import CATALOG, derive_variant
from algorover.venues.market_data_availability import NoBarsReturnedError, InstrumentNotListedError
from algorover.venues.bar_history import public_http as bar_history_public_http
from algorover.strategies import workspace_settings as strategies_workspace_settings

META = json.loads((Path(__file__).parent / "fixtures/coinbase_intl/btc.json").read_text())
ID = "BTC_USDC-PERPETUAL.COINBASE_INTL"
BAR = ID + "-1-HOUR-LAST-EXTERNAL"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def chart(ticks):
    return {"status": "ok", "ticks": ticks, **{key: [value]*len(ticks) for key, value in
            {"open": 60000, "high": 61000, "low": 59000, "close": 60500, "volume": .01, "cost": 605}.items()}}


class CoinbaseHistoryTests(unittest.TestCase):
    def fetch(self, method, params):
        if method == "get_instrument":
            return META
        self.pages.append(params)
        return chart(list(range(params["start_timestamp"], params["end_timestamp"]+1, 3600000)))

    def test_pagination_close_timestamps_cache_and_frozen_metadata(self):
        self.pages = []
        with TemporaryDirectory() as tmp, patch.object(cb, "public_request", side_effect=self.fetch) as request:
            path = Path(tmp)
            cb.pull_bars(catalog_path=path, instrument_id=ID, bar_type=BAR, start=START, end=START+timedelta(hours=2000))
            bars = ParquetDataCatalog(tmp).bars(bar_types=[BAR])
            self.assertEqual(len(bars), 2001)
            self.assertEqual(bars[0].ts_event, int(START.timestamp()*1e9))
            self.assertEqual(bars[-1].ts_event, int((START+timedelta(hours=2000)).timestamp()*1e9))
            self.assertEqual(len(self.pages), 3)
            self.assertTrue(all((p['end_timestamp']-p['start_timestamp'])//3600000+1 <= 1000 for p in self.pages))
            self.assertTrue(all(b.ts_event == b.ts_init for b in bars))
            request.reset_mock()
            cb.pull_bars(catalog_path=path, instrument_id=ID, bar_type=BAR, start=START, end=START+timedelta(hours=2000))
            request.assert_not_called()

    def test_failure_keeps_completed_pages_and_retry_only_fetches_gap(self):
        self.pages = []
        count = 0
        def failing(method, params):
            nonlocal count
            if method != "get_instrument":
                count += 1
                if count == 2:
                    raise TimeoutError("temporary")
            return self.fetch(method, params)
        with TemporaryDirectory() as tmp:
            args = dict(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START+timedelta(hours=1001))
            with patch.object(cb, "public_request", side_effect=failing), self.assertRaises(TimeoutError):
                cb.pull_bars(**args)
            self.assertEqual(len(ParquetDataCatalog(tmp).bars(bar_types=[BAR])), 1000)
            self.pages = []
            with patch.object(cb, "public_request", side_effect=self.fetch):
                cb.pull_bars(**args)
            self.assertEqual(len(self.pages), 1)
            self.assertEqual(len(ParquetDataCatalog(tmp).bars(bar_types=[BAR])), 1002)

    def test_synthesis_and_missing_source_never_filled(self):
        self.assertEqual(history_source_bar_type("COINBASE_INTL", ID+"-4-HOUR-LAST-EXTERNAL"), BAR)
        self.assertEqual(history_source_bar_type("COINBASE_INTL", ID+"-1-DAY-LAST-EXTERNAL"), BAR)
        self.pages = []
        with TemporaryDirectory() as tmp, patch.object(cb, "public_request", side_effect=self.fetch):
            catalog.pull_data(catalog_path=Path(tmp), adapter=resolve_adapter("COINBASE_INTL"), instrument_id=ID,
                              data_type="bars", start=START, end=START+timedelta(days=2),
                              bar_type=ID+"-1-DAY-LAST-EXTERNAL", adapter_options={})
            bars = ParquetDataCatalog(tmp).bars(bar_types=[ID+"-1-DAY-LAST-EXTERNAL"])
            self.assertEqual(len(bars), 3)
            self.assertTrue(all(bar.ts_event % 86400000000000 == 0 for bar in bars))
        rows = [(i, Decimal(10), Decimal(12), Decimal(9), Decimal(11), Decimal(1)) for i in (1, 2, 4)]
        self.assertEqual(aggregate_ohlc(rows, 1, 4), [])

    def test_empty_response_missing_instrument_and_cancellation(self):
        with TemporaryDirectory() as tmp:
            args = dict(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)
            with patch.object(cb, "public_request", side_effect=[META, {"status": "no_data"}]), self.assertRaises(NoBarsReturnedError):
                cb.pull_bars(**args)
            with patch.object(cb, "public_request", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                cb.pull_bars(**args)
        with TemporaryDirectory() as tmp, patch.object(cb, "public_request", side_effect=cb.PublicRpcError(11050)), self.assertRaises(InstrumentNotListedError):
            cb.pull_bars(catalog_path=Path(tmp), instrument_id=ID, bar_type=BAR, start=START, end=START)

    def test_synthetic_gap_can_be_filled_without_overlapping_catalog_files(self):
        self.pages = []
        missing_open = int(START.timestamp()*1000)
        def incomplete(method, params):
            result = self.fetch(method, params)
            if method == "get_tradingview_chart_data":
                result = chart([tick for tick in result["ticks"] if tick != missing_open])
            return result
        with TemporaryDirectory() as tmp:
            target = ID+"-4-HOUR-LAST-EXTERNAL"
            args = dict(catalog_path=Path(tmp), adapter=resolve_adapter("COINBASE_INTL"), instrument_id=ID,
                        data_type="bars", start=START, end=START+timedelta(hours=12),
                        bar_type=target, adapter_options={})
            with patch.object(cb, "public_request", side_effect=incomplete):
                catalog.pull_data(**args)
            self.assertEqual(len(ParquetDataCatalog(tmp).bars(bar_types=[target])), 3)
            with patch.object(cb, "public_request", side_effect=self.fetch):
                catalog.pull_data(**args)
            bars = ParquetDataCatalog(tmp).bars(bar_types=[target])
            self.assertEqual(len(bars), 4)
            self.assertEqual(len({bar.ts_event for bar in bars}), 4)

    def test_rpc_retries_bounded_and_permission_errors_not_retried(self):
        with patch.object(bar_history_public_http, "_read_public_json", return_value={"jsonrpc":"2.0", "result":META}) as request:
            self.assertEqual(cb.public_request("get_instrument", {}, proxy_url="http://127.0.0.1:1234"), META)
            self.assertEqual(request.call_args.kwargs, {"proxy_url":"http://127.0.0.1:1234", "attempts":1})
        with patch.object(bar_history_public_http, "_read_public_json", side_effect=[HTTPError("https://public",429,"rate",{},None)]*3) as request, patch.object(cb.time, "sleep"), self.assertRaises(HTTPError):
            cb.public_request("get_instrument", {})
        self.assertEqual(request.call_count, 3)
        with patch.object(bar_history_public_http, "_read_public_json", side_effect=HTTPError("https://public",403,"forbidden",{},None)) as request, self.assertRaises(HTTPError):
            cb.public_request("get_instrument", {})
        self.assertEqual(request.call_count, 1)
        with patch.object(bar_history_public_http, "_read_public_json", return_value={"jsonrpc":"2.0","error":{"code":11050}}), self.assertRaises(cb.PublicRpcError):
            cb.public_request("get_instrument", {})


class CoinbaseProductTests(unittest.TestCase):
    def test_run_venues_fixed_defaults_and_explicit_zero_without_mutating_preset(self):
        from algorover.strategies.run_record import run_venues
        # CLI, Dashboard and MCP share the same path and do not depend on the instrument's native fee rates.
        for supplied, expected in [({}, (1.5, 3.5)),
                                   ({"maker_fee_bps": None, "taker_fee_bps": None}, (1.5, 3.5)),
                                   ({"maker_fee_bps": 0}, (0, 3.5)),
                                   ({"maker_fee_bps": 2, "taker_fee_bps": 6}, (2, 6))]:
            with self.subTest(supplied=supplied):
                preset = {"backtest": {"venues": {"COINBASE_INTL": supplied}}}
                before = json.dumps(preset)
                venue = run_venues(preset)[0]
                self.assertEqual((venue.maker_fee_bps, venue.taker_fee_bps), expected)
                self.assertEqual(json.dumps(preset), before)
        venue = run_venues({"backtest": {"venues": {"BINANCE": {}}}})[0]
        self.assertEqual((venue.maker_fee_bps, venue.taker_fee_bps), (None, None))


    def test_discovery_finds_execution_and_keeps_historical_listing(self):
        adapter = resolve_adapter("COINBASE_INTL")
        self.assertTrue(adapter.exec_factory_path.endswith(":CoinbaseIntlLiveExecClientFactory"))
        listed = parse_listing("COINBASE_INTL", {"jsonrpc":"2.0", "result":[META, {**META, "underlying_type":"equity"}]})
        self.assertEqual(listed, [ID])
        self.assertEqual(strategies_workspace_settings._fee_or_default({}, "maker_fee_bps", 7, "COINBASE_INTL"), 1.5)
        self.assertEqual(strategies_workspace_settings._fee_or_default({"maker_fee_bps":2}, "maker_fee_bps", 7, "COINBASE_INTL"), 2)

    def test_demo_and_live_have_separate_capabilities(self):
        record = {"venues":[{"account_type":"MARGIN"}], "markets":[{"instrument_id":ID, "bar_type":BAR}]}
        self.assertIn("demo_environment", [g.capability for g in venue_gaps("COINBASE_INTL", "demo", record)])
        self.assertLessEqual({g.capability for g in venue_gaps("COINBASE_INTL", "live", record)},
                             {"coinbase_sdk_intel_mac", "coinbase_sdk_missing"})

    def test_multimarket_order_counts_and_settlement_preserved(self):
        ids = ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"]
        bars = [symbol+f"-{step}-HOUR-LAST-EXTERNAL" for symbol,step in zip(ids,[1,4,4])]
        preset = {"strategy":{"instrument_ids":ids, "bar_types":bars}, "backtest":{
            "markets":[{"instrument_id":i,"bar_type":b,"venue":"BINANCE"} for i,b in zip(ids,bars)],
            "venues":{"BINANCE":{"starting_balance":1234,"default_leverage":3,"maker_fee_bps":7,"taker_fee_bps":7}}}}
        variant = derive_variant(preset, "COINBASE_INTL")
        self.assertEqual(len(variant["markets"]),3)
        self.assertEqual([m["instrument_id"].split('_')[0] for m in variant["markets"]], ["BTC","ETH","BTC"])
        settings = variant["venues"]["COINBASE_INTL"]
        self.assertEqual((settings["base_currency"],settings["account_type"],settings["starting_balance"],settings["default_leverage"]), ("USDC","MARGIN",1234,3))
        self.assertEqual((settings["maker_fee_bps"], settings["taker_fee_bps"]), (1.5, 3.5))
        self.assertEqual(CATALOG["COINBASE_INTL"].split(ID), ("BTC","USDC"))
