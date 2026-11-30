"""Exchange instrument listings: parsing, the inspect subcommand (PRD 4.7, AC-09)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from algorover_core.trading.protocol import ProtocolError

from algorover.inspect import __main__ as inspect_main
from algorover.venues import environment as venue_environment, listing, listing_fetch
from algorover.venues import listing_cache as cache
from algorover.venues.dydx import listing as dydx_listing

VENUES = sorted(path.parent.name.upper() for path in Path(listing.__file__).parent.glob("*/__init__.py"))


class ParseTests(unittest.TestCase):
    def test_dydx_active_markets_and_mode_endpoints(self) -> None:
        payload = {"markets": {
            "BTC-USD": {"ticker": "BTC-USD", "status": "ACTIVE"},
            "OLD-USD": {"ticker": "OLD-USD", "status": "PAUSED"},
            "LIMIT-USD": {"ticker": "LIMIT-USD", "status": "CANCEL_ONLY"},
        }}
        self.assertEqual(listing.parse_listing("DYDX", payload), ["BTC-USD-PERP.DYDX"])
        self.assertEqual(listing.checkable_instruments("DYDX", ["BTC-USD-PERP.DYDX"]), ["BTC-USD-PERP.DYDX"])
        self.assertEqual(dydx_listing.LISTING_HOSTS, {
            "demo": "https://indexer.v4testnet.dydx.exchange", "live": "https://indexer.dydx.trade"})
        self.assertEqual(dydx_listing.LISTING_PATH, "/v4/perpetualMarkets")
        for malformed in ({}, {"markets": []}, {"markets": {"BTC-USD": {"ticker": "ETH-USD", "status": "ACTIVE"}}}):
            with self.assertRaises(listing.ListingError):
                listing.parse_listing("DYDX", malformed)

    def test_a_venue_is_listed_when_its_listing_module_names_a_source(self) -> None:
        listed = {venue for venue in VENUES if listing.has_listing_source(venue)}
        self.assertEqual(listed, {"ASTER", "COINBASE_INTL", "DERIBIT", "BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "DYDX",
                                  "HYPERLIQUID", "KALSHI", "KRAKEN", "LIGHTER", "BITHUMB", "UPBIT"})


    def test_binance_keeps_trading_perpetuals_and_stock_perpetuals(self) -> None:
        payload = {"symbols": [
            {"symbol": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING"},
            {"symbol": "SPYUSDT", "contractType": "TRADIFI_PERPETUAL", "status": "TRADING"},
            {"symbol": "OLDUSDT", "contractType": "PERPETUAL", "status": "SETTLING"},
            {"symbol": "BTCUSDT_261225", "contractType": "CURRENT_QUARTER", "status": "TRADING"},
        ]}
        self.assertEqual(listing.parse_listing("BINANCE", payload), ["BTCUSDT-PERP.BINANCE", "SPYUSDT-PERP.BINANCE"])

    def test_okx_keeps_live_linear_swaps(self) -> None:
        payload = {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "state": "live", "ctType": "linear"},
            {"instId": "BTC-USD-SWAP", "state": "live", "ctType": "inverse"},
            {"instId": "OLD-USDT-SWAP", "state": "suspend", "ctType": "linear"},
        ]}
        self.assertEqual(listing.parse_listing("OKX", payload), ["BTC-USDT-SWAP.OKX"])
        with self.assertRaises(listing.ListingError):
            listing.parse_listing("OKX", {"code": "50011", "data": []})

    def test_gateio_skips_contracts_being_delisted(self) -> None:
        payload = [{"name": "BTC_USDT", "in_delisting": False, "status": "trading"},
                   {"name": "OLD_USDT", "in_delisting": True, "status": "trading"}]
        self.assertEqual(listing.parse_listing("GATEIO", payload), ["BTC_USDT-PERP.GATEIO"])

    def test_bybit_keeps_trading_linear_perpetuals_in_the_adapters_naming(self) -> None:
        payload = {"retCode": 0, "result": {"nextPageCursor": "", "list": [
            {"symbol": "BTCUSDT", "contractType": "LinearPerpetual", "status": "Trading"},
            {"symbol": "BTCPERP", "contractType": "LinearPerpetual", "status": "Trading"},
            {"symbol": "BTCUSDT-26DEC", "contractType": "LinearFutures", "status": "Trading"},
            {"symbol": "OLDUSDT", "contractType": "LinearPerpetual", "status": "Closed"},
        ]}}
        self.assertEqual(listing.parse_listing("BYBIT", payload), ["BTCPERP-LINEAR.BYBIT", "BTCUSDT-LINEAR.BYBIT"])

    def test_kraken_keeps_tradeable_usd_margined_perpetuals(self) -> None:
        payload = {"result": "success", "instruments": [
            {"symbol": "PF_XBTUSD", "type": "flexible_futures", "tradeable": True},
            {"symbol": "PF_SOLUSD", "type": "flexible_futures", "tradeable": True},
            {"symbol": "PF_OLDUSD", "type": "flexible_futures", "tradeable": False},
            {"symbol": "PI_XBTUSD", "type": "futures_inverse", "tradeable": True},
            {"symbol": "FF_XBTUSD_261225", "type": "futures_inverse", "tradeable": True},
        ]}
        self.assertEqual(listing.parse_listing("KRAKEN", payload), ["PF_SOLUSD.KRAKEN", "PF_XBTUSD.KRAKEN"])
        with self.assertRaises(listing.ListingError):
            listing.parse_listing("KRAKEN", {"result": "error", "error": "apiLimitExceeded"})

    def test_bybit_refuses_a_second_page_rather_than_report_a_partial_list(self) -> None:
        payload = {"retCode": 0, "result": {"nextPageCursor": "abc", "list": [
            {"symbol": "BTCUSDT", "contractType": "LinearPerpetual", "status": "Trading"}]}}
        with self.assertRaises(listing.ListingError):
            listing.parse_listing("BYBIT", payload)

    def test_bitget_keeps_online_perpetuals_of_every_symbol_type(self) -> None:
        payload = {"code": "00000", "data": [
            {"symbol": "BTCUSDT", "type": "perpetual", "status": "online", "symbolType": "crypto"},
            {"symbol": "AAPLUSDT", "type": "perpetual", "status": "online", "symbolType": "stock"},
            {"symbol": "OLDUSDT", "type": "perpetual", "status": "limit_close", "symbolType": "crypto"},
        ]}
        self.assertEqual(listing.parse_listing("BITGET", payload),
                         ["AAPLUSDT-USDT-FUTURES.BITGET", "BTCUSDT-USDT-FUTURES.BITGET"])

    def test_hyperliquid_skips_delisted_markets(self) -> None:
        payload = {"universe": [{"name": "BTC"}, {"name": "kPEPE"}, {"name": "MATIC", "isDelisted": True}]}
        self.assertEqual(listing.parse_listing("HYPERLIQUID", payload),
                         ["BTC-USD-PERP.HYPERLIQUID", "kPEPE-USD-PERP.HYPERLIQUID"])

    def test_an_answer_of_the_wrong_shape_or_without_instruments_is_an_error(self) -> None:
        for venue, payload in (("BINANCE", {}), ("GATEIO", {"label": "x"}), ("HYPERLIQUID", {"universe": [{}]}),
                               ("BINANCE", {"symbols": []})):
            with self.assertRaises(listing.ListingError, msg=venue):
                listing.parse_listing(venue, payload)

    def test_every_listed_id_is_one_the_catalog_can_split(self) -> None:
        from algorover_core.venue_catalog import CATALOG

        samples = {"BINANCE": "BTCUSDT-PERP.BINANCE", "OKX": "BTC-USDT-SWAP.OKX", "GATEIO": "BTC_USDT-PERP.GATEIO",
                   "BYBIT": "BTCUSDT-LINEAR.BYBIT", "BITGET": "BTCUSDT-USDT-FUTURES.BITGET",
                   "HYPERLIQUID": "BTC-USD-PERP.HYPERLIQUID",
                   "UPBIT": "BTC-KRW.UPBIT"}
        payloads = {"BINANCE": {"symbols": [{"symbol": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING"}]},
                    "OKX": {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "state": "live", "ctType": "linear"}]},
                    "GATEIO": [{"name": "BTC_USDT"}],
                    "BYBIT": {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "contractType": "LinearPerpetual", "status": "Trading"}]}},
                    "BITGET": {"code": "00000", "data": [{"symbol": "BTCUSDT", "type": "perpetual", "status": "online"}]},
                    "HYPERLIQUID": {"universe": [{"name": "BTC"}]}}
        upbit = [{"market": "KRW-BTC"}, {"market": "USDT-BTC"}, {"market": "BTC-ETH"}]
        self.assertEqual(listing.parse_listing("UPBIT", upbit), ["BTC-KRW.UPBIT", "BTC-USDT.UPBIT"])
        self.assertEqual(CATALOG["UPBIT"].split("BTC-USDT.UPBIT"), ("BTC", "USDT"))
        for venue, sample in samples.items():
            if venue in payloads:
                self.assertEqual(listing.parse_listing(venue, payloads[venue]), [sample])
            self.assertIsNotNone(CATALOG[venue].split(sample), venue)


class FetchDeadlineTests(unittest.TestCase):
    """The Python deadline is a safety net behind the native client's own timeouts (2026-11-09 exit abort)."""

    def test_the_python_deadline_leaves_the_native_timeouts_room(self) -> None:
        self.assertGreaterEqual(listing_fetch.TOTAL_TIMEOUT_SECONDS, 2 * listing_fetch.REQUEST_TIMEOUT_SECONDS)

    def test_nautilus_is_imported_and_the_proxy_resolved_before_the_clock_starts(self) -> None:
        order: list[str] = []

        async def request(native, venue, mode, proxy_url):
            order.append(("run", venue, mode, proxy_url))
            return {}

        with mock.patch.dict("sys.modules", {"nautilus_trader": mock.MagicMock(),
                                             "nautilus_trader.core": mock.MagicMock()}), \
                mock.patch.object(venue_environment, "resolve_proxy_url",
                                  side_effect=lambda: order.append("proxy") or "http://proxy:1"), \
                mock.patch.object(listing_fetch, "_request", request), \
                mock.patch.object(listing_fetch, "parse_listing", return_value=["A.OKX"]):
            self.assertEqual(listing_fetch.fetch_listing("OKX", "live"), ["A.OKX"])
        self.assertEqual(order, ["proxy", ("run", "OKX", "live", "http://proxy:1")])

    def test_a_cancelled_native_request_gets_a_grace_before_the_interpreter_exits(self) -> None:
        async def request(native, venue, mode, proxy_url):
            raise TimeoutError()

        with mock.patch.dict("sys.modules", {"nautilus_trader": mock.MagicMock(),
                                             "nautilus_trader.core": mock.MagicMock()}), \
                mock.patch.object(venue_environment, "resolve_proxy_url", return_value=None), \
                mock.patch.object(listing_fetch, "_request", request), \
                mock.patch.object(listing_fetch.time, "sleep") as sleep:
            with self.assertRaises(TimeoutError):
                listing_fetch.fetch_listing("OKX", "live")
        sleep.assert_called_once_with(listing_fetch.CANCEL_GRACE_SECONDS)

    def test_a_failed_request_that_was_not_cancelled_exits_without_waiting(self) -> None:
        async def request(native, venue, mode, proxy_url):
            raise listing.ListingError("HTTP 500")

        with mock.patch.dict("sys.modules", {"nautilus_trader": mock.MagicMock(),
                                             "nautilus_trader.core": mock.MagicMock()}), \
                mock.patch.object(venue_environment, "resolve_proxy_url", return_value=None), \
                mock.patch.object(listing_fetch, "_request", request), \
                mock.patch.object(listing_fetch.time, "sleep") as sleep:
            with self.assertRaises(listing.ListingError):
                listing_fetch.fetch_listing("OKX", "live")
        sleep.assert_not_called()


class InspectCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.output = Path(tempfile.mkdtemp()) / "venue-listings" / "OKX-demo.json"
        patch = mock.patch("algorover.venues.account_environment.load_venue_environment")
        patch.start()
        self.addCleanup(patch.stop)

    def run_command(self, *, fetch) -> int:
        with mock.patch.object(listing_fetch, "fetch_listing", fetch):
            return inspect_main.main(["venue-listing", "--venue", "okx", "--mode", "demo", "--runtime-id", "r",
                                      "--output", str(self.output)])

    def test_success_writes_the_listing_and_removes_an_old_failure(self) -> None:
        cache.error_path(self.output).parent.mkdir(parents=True)
        cache.error_path(self.output).write_text("{}")
        self.assertEqual(self.run_command(fetch=lambda venue, mode: ["B-USDT-SWAP.OKX", "A-USDT-SWAP.OKX"]), 0)
        found = cache.read_listing(self.output, "OKX", "demo")
        self.assertEqual(found.instrument_ids, frozenset({"A-USDT-SWAP.OKX", "B-USDT-SWAP.OKX"}))
        self.assertFalse(cache.error_path(self.output).exists())
        self.assertTrue(found.fresh(datetime.now(timezone.utc)))

    def test_failure_is_classified_and_leaves_the_last_good_listing(self) -> None:
        self.run_command(fetch=lambda venue, mode: ["A-USDT-SWAP.OKX"])

        def refused(venue: str, mode: str) -> list[str]:
            raise TimeoutError("timed out")

        self.assertEqual(self.run_command(fetch=refused), 0)
        failure = cache.read_failure(self.output, "OKX", "demo")
        self.assertEqual(failure.code, "network_unreachable")
        self.assertEqual(cache.read_listing(self.output, "OKX", "demo").instrument_ids, frozenset({"A-USDT-SWAP.OKX"}))

    def test_a_restricted_location_is_reported_for_any_venue(self) -> None:
        def restricted(venue: str, mode: str) -> list[str]:
            raise listing.ListingError("HTTP 451")

        self.run_command(fetch=restricted)
        self.assertEqual(cache.read_failure(self.output, "OKX", "demo").code, "region_restricted")
        self.assertIsNone(cache.read_listing(self.output, "OKX", "demo"))

    def test_an_unknown_venue_is_a_recorded_failure_not_a_crash(self) -> None:
        self.assertEqual(inspect_main.main(["venue-listing", "--venue", "nowhere", "--mode", "demo", "--runtime-id", "r",
                                            "--output", str(self.output)]), 0)
        self.assertIsNotNone(cache.read_failure(self.output, "NOWHERE", "demo"))


class ConfirmListedTests(unittest.TestCase):
    """The deploy-time check: a fresh cached listing passes at once, anything else fetches once (PRD 4.7)."""

    NOW = datetime(2026, 10, 24, 12, 0, 30, tzinfo=timezone.utc)

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.path = cache.listing_path(self.root, "OKX", "live")
        self.fetches: list[tuple[str, str]] = []

    def store(self, ids, fetched=None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        inspect_main.write_atomic(self.path, cache.listing_record("OKX", "live", ids, fetched or self.NOW))

    def refresher(self, *, ids=None, code=None):
        def refresh(venue: str, mode: str, path: Path) -> None:
            self.fetches.append((venue, mode))
            if ids is not None:
                inspect_main.write_atomic(path, cache.listing_record(venue, mode, ids, self.NOW))
            if code is not None:
                inspect_main.write_atomic(cache.error_path(path), cache.failure_record(venue, mode, code, "detail", self.NOW))
        return refresh

    def confirm(self, ids, refresh, venue="OKX", mode="live") -> None:
        listing.confirm_instruments_listed(venue, mode, ids, root=self.root, refresh=refresh, now=self.NOW)

    def test_a_fresh_cache_that_lists_everything_passes_without_a_request(self) -> None:
        self.store(["BTC-USDT-SWAP.OKX", "ETH-USDT-SWAP.OKX"])
        self.confirm(["BTC-USDT-SWAP.OKX"], self.refresher())
        self.assertEqual(self.fetches, [])

    def test_a_missing_instrument_triggers_one_fetch_and_is_accepted_when_it_is_listed_now(self) -> None:
        self.store(["BTC-USDT-SWAP.OKX"])
        self.confirm(["HYPE-USDT-SWAP.OKX"], self.refresher(ids=["BTC-USDT-SWAP.OKX", "HYPE-USDT-SWAP.OKX"]))
        self.assertEqual(self.fetches, [("OKX", "live")])

    def test_an_instrument_still_missing_after_the_fetch_is_refused_with_the_missing_ones(self) -> None:
        self.store(["BTC-USDT-SWAP.OKX"])
        with self.assertRaises(ProtocolError) as raised:
            self.confirm(["BTC-USDT-SWAP.OKX", "HYPE-USDT-SWAP.OKX"], self.refresher(ids=["BTC-USDT-SWAP.OKX"]))
        self.assertEqual(raised.exception.code, "instrument_not_listed")
        self.assertEqual(raised.exception.parameters, {"venue": "OKX", "mode": "live",
                                                       "instrument_ids": ["HYPE-USDT-SWAP.OKX"]})
        self.assertFalse(raised.exception.retry_safe)

    def test_a_stale_cache_is_fetched_again_even_when_it_lists_everything(self) -> None:
        self.store(["BTC-USDT-SWAP.OKX"], fetched=self.NOW - timedelta(hours=25))
        self.confirm(["BTC-USDT-SWAP.OKX"], self.refresher(ids=["BTC-USDT-SWAP.OKX"]))
        self.assertEqual(len(self.fetches), 1)

    def test_a_failed_fetch_is_refused_as_retryable_with_the_reason(self) -> None:
        self.store(["BTC-USDT-SWAP.OKX"])
        with self.assertRaises(ProtocolError) as raised:
            self.confirm(["HYPE-USDT-SWAP.OKX"], self.refresher(code="network_unreachable"))
        self.assertEqual(raised.exception.code, "venue_listing_unavailable")
        self.assertEqual(raised.exception.parameters, {"venue": "OKX", "mode": "live", "reason": "network_unreachable"})
        self.assertTrue(raised.exception.retry_safe)

    def test_an_old_failure_record_does_not_explain_a_new_silent_failure(self) -> None:
        old = cache.failure_record("OKX", "live", "region_restricted", None, self.NOW - timedelta(hours=1))
        cache.error_path(self.path).parent.mkdir(parents=True, exist_ok=True)
        inspect_main.write_atomic(cache.error_path(self.path), old)
        with self.assertRaises(ProtocolError) as raised:
            self.confirm(["HYPE-USDT-SWAP.OKX"], self.refresher())
        self.assertEqual(raised.exception.parameters["reason"], "unknown_error")

    def test_venues_without_a_listing_source_and_foreign_id_shapes_are_not_checked(self) -> None:
        self.confirm(["AAPL.ALPACA"], self.refresher(), venue="ALPACA")
        self.confirm(["BTC-USDT.OKX"], self.refresher())  # not a perpetual id the catalog names: left to the adapter
        self.assertEqual(self.fetches, [])

class VenueListingsTests(unittest.TestCase):
    """``Inspection.venue_listings``: cache first, background fetch for the rest, never block past the budget."""

    def setUp(self) -> None:
        from threading import Event

        from algorover.inspection import Inspection

        self.Event = Event
        self.root = Path(tempfile.mkdtemp())
        self.inspection = Inspection(self.root, "runtime")
        self.started: list[tuple[str, str]] = []

    def store(self, venue: str, mode: str, ids, age: timedelta = timedelta(0)) -> Path:
        path = cache.listing_path(self.root, venue, mode)
        cache.write_json_atomic(path, cache.listing_record(venue, mode, ids, datetime.now(timezone.utc) - age))
        return path

    def fake_start(self, outcome: dict):
        """Stand in for the subprocess: ``outcome[(venue, mode)]`` is a listing, a failure code, or ``None`` (hangs)."""
        def start(path: Path, command: list[str]):
            pair = (command[2], command[4])
            self.started.append(pair)
            event = self.Event()
            result = outcome[pair]
            if isinstance(result, list):
                cache.write_json_atomic(path, cache.listing_record(*pair, result, datetime.now(timezone.utc)))
            elif isinstance(result, str):
                cache.write_json_atomic(cache.error_path(path), cache.failure_record(*pair, result, "x", datetime.now(timezone.utc)))
            if result is not None:
                event.set()
            return event
        return start

    def test_a_fresh_cache_answers_without_starting_anything(self) -> None:
        self.store("OKX", "live", ["A-USDT-SWAP.OKX"])
        with mock.patch.object(self.inspection, "_start", self.fake_start({})):
            states = self.inspection.venue_listings([("OKX", "live")], wait=0.1)
        self.assertEqual(self.started, [])
        self.assertEqual(states[("OKX", "live")]["status"], "fresh")
        self.assertEqual(states[("OKX", "live")]["instrument_ids"], frozenset({"A-USDT-SWAP.OKX"}))

    def test_missing_and_expired_lists_are_fetched_and_reported_fresh(self) -> None:
        self.store("OKX", "demo", ["OLD"], age=timedelta(hours=25))
        outcome = {("OKX", "demo"): ["A-USDT-SWAP.OKX"], ("OKX", "live"): ["B-USDT-SWAP.OKX"]}
        with mock.patch.object(self.inspection, "_start", self.fake_start(outcome)):
            states = self.inspection.venue_listings([("OKX", "demo"), ("OKX", "live")], wait=1)
        self.assertEqual(sorted(self.started), [("OKX", "demo"), ("OKX", "live")])
        self.assertEqual(states[("OKX", "demo")]["instrument_ids"], frozenset({"A-USDT-SWAP.OKX"}))
        self.assertEqual(states[("OKX", "live")]["status"], "fresh")

    def test_refresh_fetches_a_fresh_list_again(self) -> None:
        self.store("OKX", "live", ["OLD"])
        with mock.patch.object(self.inspection, "_start", self.fake_start({("OKX", "live"): ["NEW"]})):
            states = self.inspection.venue_listings([("OKX", "live")], refresh=[("OKX", "live")], wait=1)
        self.assertEqual(self.started, [("OKX", "live")])
        self.assertEqual(states[("OKX", "live")]["instrument_ids"], frozenset({"NEW"}))

    def test_a_slow_fetch_is_pending_and_a_failed_one_carries_its_code_beside_the_others(self) -> None:
        outcome = {("OKX", "demo"): None, ("OKX", "live"): "region_restricted", ("GATEIO", "live"): ["A_USDT-PERP.GATEIO"]}
        with mock.patch.object(self.inspection, "_start", self.fake_start(outcome)):
            states = self.inspection.venue_listings(sorted(outcome), wait=0.05)
        self.assertEqual(states[("OKX", "demo")]["status"], "pending")
        self.assertEqual((states[("OKX", "live")]["status"], states[("OKX", "live")]["error_code"]),
                         ("failed", "region_restricted"))
        self.assertEqual(states[("GATEIO", "live")]["status"], "fresh")

    def test_a_fetch_that_leaves_nothing_is_an_unknown_failure_even_over_a_stale_list(self) -> None:
        self.store("OKX", "live", ["OLD"], age=timedelta(hours=25))
        def silent(path, command):
            event = self.Event()
            event.set()
            return event
        with mock.patch.object(self.inspection, "_start", silent):
            states = self.inspection.venue_listings([("OKX", "live")], wait=0.1)
        self.assertEqual((states[("OKX", "live")]["status"], states[("OKX", "live")]["error_code"]),
                         ("failed", "unknown_error"))


class RefreshListingTests(unittest.TestCase):
    """``Inspection.refresh_listing`` always leaves an answer a caller can read."""

    def setUp(self) -> None:
        from algorover.inspection import Inspection

        self.root = Path(tempfile.mkdtemp())
        self.path = cache.listing_path(self.root, "OKX", "live")
        self.inspection = Inspection(self.root, "runtime")

    def test_a_child_that_never_answers_leaves_a_network_failure(self) -> None:
        import subprocess

        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("x", 45)):
            self.inspection.refresh_listing("OKX", "live", self.path)
        self.assertEqual(cache.read_failure(self.path, "OKX", "live").code, "network_unreachable")

    def test_a_child_that_crashes_leaves_an_unknown_failure(self) -> None:
        import subprocess

        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"boom")):
            self.inspection.refresh_listing("OKX", "live", self.path)
        failure = cache.read_failure(self.path, "OKX", "live")
        self.assertEqual((failure.code, failure.detail), ("unknown_error", "the listing process exited with 1"))

    def test_a_child_that_answered_and_then_died_keeps_its_answer(self) -> None:
        """The native client can abort during interpreter shutdown after the files are written (2026-11-09)."""
        import subprocess

        now = datetime.now(timezone.utc)
        aborted = subprocess.CompletedProcess([], -6, b"", b"panicked: The Python interpreter is not initialized")

        def child_wrote_a_failure(*args, **kwargs):
            cache.write_json_atomic(cache.error_path(self.path), cache.failure_record(
                "OKX", "live", "network_unreachable", "TimeoutError", now))
            return aborted

        with mock.patch("subprocess.run", side_effect=child_wrote_a_failure):
            self.inspection.refresh_listing("OKX", "live", self.path)
        failure = cache.read_failure(self.path, "OKX", "live")
        self.assertEqual((failure.code, failure.detail), ("network_unreachable", "TimeoutError"))

        def child_wrote_a_listing(*args, **kwargs):
            cache.error_path(self.path).unlink()
            cache.write_json_atomic(self.path, cache.listing_record("OKX", "live", ["A-USDT-SWAP.OKX"], now))
            return aborted

        with mock.patch("subprocess.run", side_effect=child_wrote_a_listing):
            self.inspection.refresh_listing("OKX", "live", self.path)
        self.assertIsNone(cache.read_failure(self.path, "OKX", "live"))
        self.assertEqual(cache.read_listing(self.path, "OKX", "live").instrument_ids, frozenset({"A-USDT-SWAP.OKX"}))

    def test_a_stale_answer_does_not_excuse_a_child_that_died_before_answering(self) -> None:
        import subprocess

        cache.write_json_atomic(cache.error_path(self.path), cache.failure_record(
            "OKX", "live", "network_unreachable", "old", datetime.now(timezone.utc) - timedelta(minutes=5)))
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"boom")):
            self.inspection.refresh_listing("OKX", "live", self.path)
        self.assertEqual(cache.read_failure(self.path, "OKX", "live").code, "unknown_error")

    def test_a_child_that_answers_leaves_nothing_of_its_own(self) -> None:
        import subprocess

        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            self.inspection.refresh_listing("OKX", "live", self.path)
        self.assertIsNone(cache.read_failure(self.path, "OKX", "live"))


if __name__ == "__main__":
    unittest.main()
