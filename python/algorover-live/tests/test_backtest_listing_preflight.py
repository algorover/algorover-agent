"""EP-435: when a backtest is started directly through the API/MCP, the derived venue's instrument listing is checked the way the selector does, and unlisted instruments are rejected before the task is created."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from algorover_backtest_core.preset_schema import preset_markets
from algorover_core.runtime_operations import OwnerFailure
from algorover_core.venue_catalog import instrument_id

from algorover.services.backtests import BacktestService
from algorover.services.venue_availability import VenueAvailabilityService
from algorover.venues.derivation import resolve_preset
from test_venue_availability import SLUG, VERSION, FakeInstall, FakeInspection, preset

STRATEGY = SLUG.replace("-", "_")
SOL_DYDX = instrument_id("DYDX", "SOL", "USDT")
BTC_DYDX = instrument_id("DYDX", "BTC", "USDT")


class ListingPreflightCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.write_preset(preset())

    def write_preset(self, values: dict) -> None:
        self.values = values
        package = self.root / STRATEGY / "configs"
        package.mkdir(parents=True, exist_ok=True)
        (package / "default.json").write_text(json.dumps(values), encoding="utf-8")
        (self.root / STRATEGY / "marketplace.json").write_text("{}", encoding="utf-8")

    def availability(self, states: dict) -> tuple[VenueAvailabilityService, FakeInspection]:
        inspection = FakeInspection(states)
        return VenueAvailabilityService(FakeInstall(self.root), inspection), inspection


class UnlistedForBacktestTests(ListingPreflightCase):
    def unlisted(self, service: VenueAvailabilityService, venue: str = "DYDX", instruments=(SOL_DYDX,)) -> list[str]:
        return service.unlisted_for_backtest(STRATEGY, "default", venue, list(instruments))

    def test_a_derived_venue_without_the_market_closes_as_the_selector_does(self) -> None:
        service, inspection = self.availability({("DYDX", "live"): ("fresh", [BTC_DYDX])})
        self.assertEqual(self.unlisted(service), [SOL_DYDX])
        self.assertEqual(inspection.asked, [("DYDX", "live")])
        selector = service.availability({"strategy_slug": SLUG, "strategy_version": VERSION, "purposes": ["backtest"]})
        dydx = next(item for item in selector["venues"] if item["venue"] == "DYDX")
        self.assertIs(dydx["backtest"]["ok"], False)
        self.assertEqual(dydx["backtest"]["reasons"][0]["parameters"]["instrument_ids"], [SOL_DYDX])

    def test_a_listed_market_passes(self) -> None:
        service, _ = self.availability({("DYDX", "live"): ("fresh", [SOL_DYDX, BTC_DYDX])})
        self.assertEqual(self.unlisted(service), [])

    def test_a_list_still_fetching_or_failed_leaves_the_backtest_to_its_data_check(self) -> None:
        for state in (("pending",), ("failed", "network_unreachable")):
            with self.subTest(state=state[0]):
                service, _ = self.availability({("DYDX", "live"): state})
                self.assertEqual(self.unlisted(service), [])

    def test_a_declared_venue_never_closes_and_reads_no_list(self) -> None:
        self.write_preset(preset(declared=("DYDX",)))
        service, inspection = self.availability({("DYDX", "live"): ("fresh", [BTC_DYDX])})
        self.assertEqual(self.unlisted(service), [])
        self.assertEqual(self.unlisted(service, venue="BINANCE", instruments=[instrument_id("BINANCE", "SOL", "USDT")]), [])
        self.assertEqual(inspection.asked, [])

    def test_no_venue_means_the_preset_venue(self) -> None:
        service, inspection = self.availability({})
        self.assertEqual(self.unlisted(service, venue=""), [])
        self.assertEqual(inspection.asked, [])


class StartBacktestListingTests(ListingPreflightCase):
    def start(self, states: dict, *, resolved_market: dict | None = None):
        configuration = {"preset": "default", "venue": "DYDX", "period_days": 30,
                         "configuration": resolve_preset(self.values, "DYDX")}
        if resolved_market is not None:
            configuration["resolved_market"] = resolved_market
        workspace, install, jobs, access = Mock(), Mock(), Mock(), Mock()
        workspace.require_execution_identity.return_value = {"resolved_configuration": configuration}
        install.strategies_root.return_value = self.root
        jobs.start.return_value = SimpleNamespace(job_ref="job_ep435")
        availability, inspection = self.availability(states)
        service = BacktestService(self.root, install, workspace, jobs, access, availability)
        with patch("algorover.services.backtests.refresh_if_enabled") as refresh, patch(
                "algorover.services.backtests.task_environment", return_value={}):
            try:
                result = service.start_backtest({"strategy_slug": SLUG, "idempotency_key": "ep435"})
            except OwnerFailure as failure:
                return failure, jobs, refresh, inspection
        return result, jobs, refresh, inspection

    def test_an_unlisted_derived_market_is_refused_before_proxy_refresh_or_job_creation(self) -> None:
        outcome, jobs, refresh, _ = self.start({("DYDX", "live"): ("fresh", [BTC_DYDX])})
        self.assertIsInstance(outcome, OwnerFailure)
        self.assertEqual(outcome.code, "market_instrument_not_listed")
        self.assertEqual(outcome.parameters, {"venue": "DYDX", "instrument_id": SOL_DYDX})
        jobs.start.assert_not_called()
        refresh.assert_not_called()

    def test_a_listed_market_starts_the_job(self) -> None:
        outcome, jobs, refresh, _ = self.start({("DYDX", "live"): ("fresh", [SOL_DYDX])})
        self.assertNotIsInstance(outcome, OwnerFailure)
        jobs.start.assert_called_once()
        refresh.assert_called_once()

    def test_the_pinned_market_is_checked_instead_of_the_preset_market(self) -> None:
        market = preset_markets(resolve_preset(self.values, "DYDX"))[0]
        pinned = {"instrument_id": BTC_DYDX, "bar_type": market["bar_type"].replace(SOL_DYDX, BTC_DYDX)}
        outcome, jobs, _, inspection = self.start({("DYDX", "live"): ("fresh", [BTC_DYDX])}, resolved_market=pinned)
        self.assertNotIsInstance(outcome, OwnerFailure)
        self.assertEqual(inspection.asked, [("DYDX", "live")])
        self.assertEqual(jobs.start.call_args.args[0].arguments["resolved_market"], pinned)


if __name__ == "__main__":
    unittest.main()
