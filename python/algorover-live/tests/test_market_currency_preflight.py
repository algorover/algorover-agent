"""EP-423: strict currency constraints run through the selector and the start entry; old strategies keep deriving per venue."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from algorover_core.runtime_operations import OwnerFailure
from algorover.services.backtests import BacktestConfigurationError, BacktestService, prepare_backtest
from algorover.services.workspace import WorkspaceService
from algorover.venues.derivation import resolve_preset
from algorover.venues.preflight import (
    RuntimePreflightError, apply_manifest_market_resolution, discover_manifest_markets, resolve_logical_market,
    validate_market_currencies,
)
from test_venue_availability import FakeInstall, FakeInspection, preset


def requirements(**changes):
    """The logical reference market carries no hard execution constraint; old strategies can still derive across venues."""
    return {"family": "pair", "base": "SOL", "quote": "USDT", "settlement": "USDT",
            "instrument_kind": "perpetual", "contract_form": "linear",
            "data": {"type": "bars", "interval": "1h", "price_type": "last"}, **changes}


def currency_manifest(**changes):
    """The logical market is for locating; the execution currency declaration is a separate, inheritable package contract."""
    return {"market_requirements": requirements(),
            "execution_currency_requirements": {"quote": "USDT", "settlement": "USDT", **changes}}


def resolve_currency_market(venue, **changes):
    return apply_manifest_market_resolution(currency_manifest(**changes), venue, None)


class CurrencyResolutionTests(unittest.TestCase):
    def test_strict_usdt_accepts_other_usdt_venues(self):
        for venue in ("BINANCE", "OKX", "GATEIO", "BYBIT", "BITGET", "ASTER"):
            with self.subTest(venue=venue):
                self.assertEqual(resolve_currency_market(venue)["venue"], venue)

    def test_strict_usdt_rejects_usd_and_usdc_before_market_lookup(self):
        # EP-581: Deribit and Coinbase International derivatives are USDC linear perpetuals, so they are also rejected at admission.
        for venue in ("KALSHI", "DYDX", "LIGHTER", "HYPERLIQUID", "KRAKEN", "DERIBIT", "COINBASE_INTL"):
            with self.subTest(venue=venue):
                with self.assertRaises(RuntimePreflightError) as caught:
                    resolve_currency_market(venue)
                self.assertEqual(caught.exception.code, "market_resolution")
                self.assertEqual(caught.exception.parameters["reason"], "market_currency_mismatch")
                self.assertEqual(caught.exception.parameters["required_settlement"], "USDT")

    def test_unknown_or_missing_instruments_cannot_satisfy_a_strict_contract(self):
        for ids in ([], ["UNKNOWN.KALSHI"]):
            with self.subTest(ids=ids), self.assertRaises(RuntimePreflightError):
                validate_market_currencies(currency_manifest(), "KALSHI", ids)

    def test_symbol_alias_is_not_the_actual_quote_currency(self):
        # The logical reference currency and the native currency are separate; only strategies that declare
        # the constraint have the native currency checked.
        for venue in ("LIGHTER", "HYPERLIQUID"):
            with self.subTest(venue=venue):
                self.assertEqual(resolve_currency_market(venue, quote="USDC", settlement="USDC")["venue"], venue)
                with self.assertRaises(RuntimePreflightError):
                    resolve_currency_market(venue, quote="USD", settlement="USDC")
        self.assertEqual(resolve_currency_market("DYDX", quote="USD", settlement="USDC")["venue"], "DYDX")
        self.assertEqual(resolve_currency_market("KALSHI", quote="USD", settlement="USD")["venue"], "KALSHI")

    def test_legacy_generic_strategy_still_derives_to_every_registered_crypto_venue(self):
        for venue in ("KALSHI", "DYDX", "LIGHTER", "HYPERLIQUID", "KRAKEN", "ASTER", "OKX"):
            with self.subTest(venue=venue):
                self.assertEqual(resolve_logical_market(requirements(), venue)["venue"], venue)

    def test_discovery_filters_only_explicit_currency_constraints(self):
        manifest = currency_manifest()
        venues = ["BINANCE", "OKX", "KALSHI", "DYDX", "LIGHTER"]
        self.assertEqual(discover_manifest_markets(manifest, venues)["venues"], ["BINANCE", "OKX"])
        del manifest["execution_currency_requirements"]
        self.assertEqual(discover_manifest_markets(manifest, venues)["venues"], venues)

    def test_any_listed_currency_pair_is_accepted(self):
        # EP-581: DCA supports both USDT perpetuals and dYdX USD/USDC; with several declared pairs only venues in other currencies are closed.
        manifest = {"market_requirements": requirements(), "execution_currency_requirements": [
            {"quote": "USDT", "settlement": "USDT"}, {"quote": "USD", "settlement": "USDC"}]}
        for venue in ("BINANCE", "OKX", "BYBIT", "ASTER", "DYDX"):
            with self.subTest(venue=venue):
                self.assertEqual(apply_manifest_market_resolution(manifest, venue, None)["venue"], venue)
        for venue in ("DERIBIT", "COINBASE_INTL", "KALSHI", "HYPERLIQUID", "LIGHTER"):
            with self.subTest(venue=venue), self.assertRaises(RuntimePreflightError) as caught:
                apply_manifest_market_resolution(manifest, venue, None)
            parameters = caught.exception.parameters
            self.assertEqual(parameters["reason"], "market_currency_mismatch")
            self.assertEqual(parameters["accepted_currencies"], "USDT/USDT, USD/USDC")
            self.assertNotIn("required_quote", parameters)
        venues = ["BINANCE", "OKX", "DYDX", "DERIBIT", "KALSHI"]
        self.assertEqual(discover_manifest_markets(manifest, venues)["venues"], ["BINANCE", "OKX", "DYDX"])

    def test_invalid_or_incomplete_execution_contract_is_not_silently_ignored(self):
        valid = {"quote": "USDT", "settlement": "USDT"}
        for value in (None, {}, {"quote": "USDT"}, {"quote": "", "settlement": "USDT"},
                      {"quote": "USDT", "settlement": "usd"},
                      {"quote": "USDT", "settlement": "USDT", "unexpected": True},
                      [], [{}], [valid, "USDT"], [valid, {"quote": "USD"}],
                      [valid, {"quote": "usd", "settlement": "USDC"}]):
            with self.subTest(value=value), self.assertRaises(RuntimePreflightError):
                apply_manifest_market_resolution({**currency_manifest(), "execution_currency_requirements": value},
                                                 "BINANCE", None)


class CurrencyEntryPointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.package = self.root / "demo_strategy"
        (self.package / "configs").mkdir(parents=True)
        self.values = preset(declared=("OKX",))
        (self.package / "configs/default.json").write_text(json.dumps(self.values))
        self.manifest = currency_manifest()
        self.write_manifest()

    def write_manifest(self):
        (self.package / "marketplace.json").write_text(json.dumps(self.manifest))

    def test_availability_closes_backtest_demo_live_with_the_same_explanation(self):
        from algorover.services.venue_availability import VenueAvailabilityService

        inspection = FakeInspection({})
        service = VenueAvailabilityService(FakeInstall(self.root), inspection)
        result = service.availability({"strategy_slug": "demo-strategy", "strategy_version": "1.0.0"})
        kalshi = next(row for row in result["venues"] if row["venue"] == "KALSHI")
        for purpose in ("backtest", "run_demo", "run_live"):
            self.assertFalse(kalshi[purpose]["ok"])
            reason = kalshi[purpose]["reasons"][0]
            self.assertEqual(reason["code"], "venue_not_supported")
            self.assertEqual(reason["parameters"]["reason"], "market_currency_mismatch")
            self.assertEqual(reason["parameters"]["actual_quote"], "USD")
        self.assertFalse(any(venue == "KALSHI" for venue, _ in inspection.asked))

    def test_direct_backtest_is_rejected_before_proxy_refresh_or_job_creation(self):
        workspace, install, jobs, access = Mock(), Mock(), Mock(), Mock()
        workspace.require_execution_identity.return_value = {"resolved_configuration": {
            "preset": "default", "venue": "KALSHI", "period_days": 30}}
        install.strategies_root.return_value = self.root
        service = BacktestService(self.root, install, workspace, jobs, access, Mock())
        with patch("algorover.services.backtests.refresh_if_enabled") as refresh:
            with self.assertRaises(OwnerFailure) as caught:
                service.start_backtest({"strategy_slug": "demo-strategy", "idempotency_key": "ep423"})
        self.assertEqual(caught.exception.code, "market_resolution")
        self.assertEqual(caught.exception.parameters["actual_settlement"], "USD")
        jobs.start.assert_not_called()
        refresh.assert_not_called()

    def test_config_resolution_preserves_the_currency_evidence(self):
        install = Mock()
        install.manifest.return_value = self.manifest
        workspace = object.__new__(WorkspaceService)
        workspace.install = install
        with self.assertRaises(OwnerFailure) as caught:
            workspace.resolved_market("demo-strategy", "KALSHI", resolve_preset(self.values, "KALSHI"))
        self.assertEqual(caught.exception.parameters["actual_settlement"], "USD")

    def test_trading_prepare_uses_the_same_preflight_before_http(self):
        from algorover.trading_engine.prepare import apply_manifest_preflight

        values = resolve_preset(self.values, "KALSHI")
        record = {"venues": [{"adapter": "KALSHI"}], "markets": values["backtest"]["markets"]}
        with patch("algorover.packages.root.strategies_root", return_value=self.root), patch(
            "algorover.venues.live_instruments.confirm_resolved_market_over_http"
        ) as lookup:
            for mode in ("demo", "live"):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "market_resolution"):
                    apply_manifest_preflight(SimpleNamespace(name="demo_strategy"), copy.deepcopy(record), mode)
        lookup.assert_not_called()

    def test_supported_and_legacy_backtest_preparation_remains_available(self):
        for venue in ("BINANCE", "OKX", "ASTER"):
            with self.subTest(venue=venue):
                self.assertEqual(prepare_backtest(self.root, {
                    "strategy": "demo_strategy", "preset": "default", "venue": venue})["venue"], venue)
        with self.assertRaises(BacktestConfigurationError):
            prepare_backtest(self.root, {"strategy": "demo_strategy", "preset": "default", "venue": "KALSHI"})
        del self.manifest["execution_currency_requirements"]
        self.write_manifest()
        for venue in ("KALSHI", "DYDX", "LIGHTER", "HYPERLIQUID"):
            self.assertEqual(prepare_backtest(self.root, {
                "strategy": "demo_strategy", "preset": "default", "venue": venue})["venue"], venue)

    def test_declared_variant_cannot_bypass_exact_currencies(self):
        from algorover.services.venue_availability import VenueAvailabilityService

        values = preset(declared=("KALSHI",))
        (self.package / "configs/default.json").write_text(json.dumps(values))
        with self.assertRaises(BacktestConfigurationError):
            prepare_backtest(self.root, {"strategy": "demo_strategy", "preset": "default", "venue": "KALSHI"})
        result = VenueAvailabilityService(FakeInstall(self.root), FakeInspection({})).availability({
            "strategy_slug": "demo-strategy", "strategy_version": "1.0.0", "purposes": ["backtest"]})
        kalshi = next(item for item in result["venues"] if item["venue"] == "KALSHI")
        self.assertEqual(kalshi["source"], "declared")
        self.assertFalse(kalshi["backtest"]["ok"])


class RepositoryCurrencyContractTests(unittest.TestCase):
    def test_current_grid_and_dca_manifests_keep_the_intended_boundary(self):
        # This source-level integration test may be skipped in a standalone install without the sibling; it
        # does not depend on the user's install directory or credentials.
        from algorover.services.venue_availability import VenueAvailabilityService
        from algorover.venues.preflight import apply_manifest_market_resolution

        root = Path(__file__).resolve().parents[4] / "strategies" / "strategies"
        if not root.is_dir():
            self.skipTest("strategy source checkout is not available")
        manifest = json.loads((root / "netting_grid_test/marketplace.json").read_text())
        inspection = FakeInspection({(venue, mode): ("fresh", [identifier])
                                    for venue, identifier in (("BINANCE", "BTCUSDT-PERP.BINANCE"),
                                                              ("OKX", "BTC-USDT-SWAP.OKX"))
                                    for mode in ("demo", "live")})
        result = VenueAvailabilityService(FakeInstall(root), inspection).availability({
            "strategy_slug": "netting-grid-test", "strategy_version": manifest["version"], "purposes": ["backtest"]})
        venues = {item["venue"]: item for item in result["venues"]}
        self.assertFalse(venues["KALSHI"]["backtest"]["ok"])
        for venue in ("BINANCE", "OKX"):
            self.assertTrue(venues[venue]["backtest"]["ok"])
        dca = json.loads((root / "netting_dca_test/marketplace.json").read_text())
        values = json.loads((root / "netting_dca_test/configs/default.json").read_text())
        resolved = resolve_preset(values, "DYDX")
        market = apply_manifest_market_resolution(dca, "DYDX", resolved["backtest"]["markets"])
        self.assertEqual(market["venue"], "DYDX")


class CurrencySaveAndCliTests(unittest.TestCase):
    def test_saved_custom_market_keeps_execution_constraints_after_logical_requirements_are_removed(self):
        from test_custom_strategies import StoreTests, NAME, PRESET
        from algorover.custom_strategies import markets

        # The real store/revision path uses an isolated account; the package inspector reuses the existing
        # test stub and does not touch user state.
        fixture = StoreTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        path = fixture.strategies / NAME / "marketplace.json"
        manifest = json.loads(path.read_text())
        manifest["market_requirements"] = requirements(base="BTC")
        manifest["execution_currency_requirements"] = {"quote": "USDT", "settlement": "USDT"}
        path.write_text(json.dumps(manifest))
        custom_id = fixture.create()
        self.assertTrue(fixture.commit(custom_id)["committed"])
        changed, _ = markets.retarget(PRESET, "ETH", "1-HOUR")
        fixture.store.draft_write(custom_id, "configs/default.json", json.dumps(changed))
        saved = fixture.commit(custom_id)
        self.assertTrue(saved["committed"])
        self.assertEqual([item["kind"] for item in saved["notices"]], ["market_requirements_removed"])
        name = f"custom_{custom_id}_r2"
        result = json.loads((fixture.strategies / name / "marketplace.json").read_text())
        self.assertNotIn("market_requirements", result)
        self.assertEqual(result["execution_currency_requirements"], {"quote": "USDT", "settlement": "USDT"})
        with self.assertRaises(BacktestConfigurationError):
            prepare_backtest(fixture.strategies, {"strategy": name, "preset": "default", "venue": "KALSHI"})
        self.assertEqual(prepare_backtest(fixture.strategies, {
            "strategy": name, "preset": "default", "venue": "OKX"})["venue"], "OKX")
        from algorover.services.venue_availability import VenueAvailabilityService

        availability = VenueAvailabilityService(FakeInstall(fixture.strategies), FakeInspection({})).availability({
            "strategy_slug": name.replace("_", "-"), "strategy_version": result["version"],
            "purposes": ["backtest"]})
        kalshi = next(item for item in availability["venues"] if item["venue"] == "KALSHI")
        self.assertFalse(kalshi["backtest"]["ok"])
        workspace = object.__new__(WorkspaceService)
        workspace.install = Mock()
        workspace.install.manifest.return_value = result
        with self.assertRaises(OwnerFailure):
            workspace.resolved_market(name, "KALSHI", resolve_preset(changed, "KALSHI"))
        # Without a logical locator it can still run on a compatible venue; the copy must not be misjudged
        # as having an incomplete manifest.
        self.assertIsNone(apply_manifest_market_resolution(
            result, "OKX", resolve_preset(changed, "OKX")["backtest"]["markets"]))

    def test_cli_blocks_currency_mismatch_before_engine_or_download(self):
        from algorover.application import cli

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "demo_strategy"
            package.mkdir()
            (package / "marketplace.json").write_text(json.dumps({
                "execution_currency_requirements": {"quote": "USDT", "settlement": "USDT"}}))
            args = cli.build_parser().parse_args([
                "backtest", "demo_strategy", "--venue", "KALSHI", "--preset", "default",
                "--start", "2026-11-01T00:00:00Z", "--end", "2026-11-02T00:00:00Z", "--skip-chart"])
            with patch.object(cli, "resolve_strategy", return_value=SimpleNamespace(name="demo_strategy")), patch.object(
                cli, "_run_package_digest", return_value=None
            ), patch.object(cli, "load_preset", return_value=("default", preset())), patch(
                "algorover.platform.paths.strategies_state_root", return_value=root
            ), patch.object(cli, "execute_backtest") as execute:
                with self.assertRaises(RuntimePreflightError) as caught:
                    cli.run_backtest(args)
            self.assertEqual(caught.exception.parameters["actual_settlement"], "USD")
            execute.assert_not_called()

    def test_cli_keeps_supported_and_generic_derived_venues_available(self):
        from algorover.application import cli

        # Cut the engine off at the boundary where the real CLI builds the request, and verify the happy
        # path for both a constrained manifest and a default one.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "demo_strategy"
            package.mkdir()
            cases = [(venue, True) for venue in ("BINANCE", "OKX", "ASTER")]
            cases += [(venue, False) for venue in ("KALSHI", "DYDX", "LIGHTER", "HYPERLIQUID")]
            for venue, strict in cases:
                with self.subTest(venue=venue, strict=strict):
                    manifest = currency_manifest()
                    if not strict:
                        manifest.pop("execution_currency_requirements")
                    (package / "marketplace.json").write_text(json.dumps(manifest))
                    args = cli.build_parser().parse_args([
                        "backtest", "demo_strategy", "--venue", venue, "--preset", "default",
                        "--start", "2026-11-01T00:00:00Z", "--end", "2026-11-02T00:00:00Z", "--skip-chart"])
                    with patch.object(cli, "resolve_strategy", return_value=SimpleNamespace(name="demo_strategy")), patch.object(
                        cli, "_run_package_digest", return_value=None
                    ), patch.object(cli, "load_preset", return_value=("default", preset())), patch(
                        "algorover.platform.paths.strategies_state_root", return_value=root
                    ), patch.object(cli, "execute_backtest", side_effect=RuntimeError("offline engine boundary")) as execute:
                        with self.assertRaisesRegex(RuntimeError, "BACKTEST_EXECUTION_FAILED"):
                            cli.run_backtest(args)
                    self.assertEqual(execute.call_args.args[0].markets[0].venue, venue)
