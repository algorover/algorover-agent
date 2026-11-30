from __future__ import annotations

import unittest
import io
import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path
import os
import shutil
import tempfile
import zipfile
from unittest.mock import Mock, patch



from algorover.application import cli as application_cli
from algorover.strategies.run_record import run_markets as _run_markets
from algorover.strategies.run_record import run_venues as _run_venues
from algorover.application.cli import _marketplace
from algorover.application.cli import _backtest
from algorover.application.cli import _strategies
from algorover.application.cli import build_parser
from algorover.venues.binance.node_config import binance_futures_leverages
from algorover.trading_engine.prepare import build_trading_record, select_trading_venue, trading_arguments
from algorover.services.backtests import prepare_backtest
from algorover.inspection import Inspection
from algorover.services.workspace import WorkspaceService
from algorover.venues.adapters import resolve_adapter
from algorover.strategies.discovery import resolve_strategy
from algorover.packages.root import strategies_root
from algorover.venues.environment import credential_requirements
from algorover.application.cli import load_env
from algorover.packages.repository import install_package
from algorover.strategies.presets import load_preset
from algorover.strategies.presets import preset_backtest_values
from algorover.strategies.presets import preset_markets
from algorover.strategies.presets import preset_names
from algorover.strategies.presets import preset_strategy_values
from algorover.strategies.presets import preset_venues
from algorover.strategies.presets import resolve_strategy_parameters
from algorover.platform.values import parse_assignments
from algorover.platform.logging import cleanup_logs
from algorover.platform.logging import configure_logging
from algorover.platform.logging import redact
from algorover.platform.logging import shutdown_logging
from algorover.platform.locale import normalize_supported_locale
from algorover.services.install import strategy_content as _strategy_content
from algorover import trading_usage


CORE_STRATEGY_FIXTURES = (
    "badger", "bald_eagle", "barnacle", "beaver", "bison", "bloodhound", "bobcat",
    "bollinger_momentum", "chameleon", "condor", "coyote", "dire", "egret", "falcon",
    "gibbon", "gorilla", "grid_dca", "grizzly", "hare", "hawk", "hedgehog", "hen",
    "heron", "hornet", "hummingbird", "hyena", "iguana", "jaguar", "kingfisher",
    "kite", "koala", "kodiak", "lemon", "lemur", "lynx", "manta", "mantis",
    "marlin", "meerkat", "orangutan", "orca", "osprey", "otter", "owl", "piranha",
    "polar", "raccoon", "rebound_confirm", "roach", "rooster", "rsi2_mean_reversion",
    "sailfish", "salamander", "salmon", "scorpion", "sheep", "stag", "tortoise",
    "viper", "wolverine",
)



def _workspace_service() -> WorkspaceService:
    """Workspace service over the strategies this test module installs (no Host, no account)."""
    from types import SimpleNamespace

    from algorover.platform.paths import state_root

    install = SimpleNamespace(strategies_root=strategies_root)
    return WorkspaceService(install, Inspection(state_root(), "sha256:" + "0" * 64, wait_seconds=60), {})


def _strategy_config(payload):
    return _workspace_service().strategy_config(payload)


def _strategy_detail(payload):
    return _workspace_service().strategy_detail(payload)


def _prepare_backtest(payload):
    return prepare_backtest(strategies_root(), payload)


class CoreTests(unittest.TestCase):

    def test_locale_normalization_matches_shared_fixture(self) -> None:
        fixture = Path(__file__).resolve().parents[3] / "contracts" / "fixtures" / "i18n" / "locale-cases.json"
        for case in json.loads(fixture.read_text(encoding="utf-8")):
            with self.subTest(value=case["input"]):
                self.assertEqual(normalize_supported_locale(case["input"]), case["normalized"])

    def test_ui_language_argument_accepts_raw_candidates(self) -> None:
        parser = build_parser()
        self.assertEqual(parser.parse_args(["ui", "--language", "zh-Hant-HK"]).language, "zh-Hant-HK")
        self.assertEqual(parser.parse_args(["ui", "--lang", "ja-JP"]).language, "ja-JP")
        self.assertIsNone(parser.parse_args(["ui"]).language)

    @classmethod
    def setUpClass(cls) -> None:
        cls._state = tempfile.TemporaryDirectory()
        cls._previous_state = os.environ.get("ALGOROVER_HOME")
        os.environ["ALGOROVER_HOME"] = cls._state.name
        repository_root = Path(__file__).resolve().parents[3]
        fixture_root = Path(cls._state.name) / "strategies"
        fixture_root.mkdir()
        (fixture_root / "__init__.py").touch()
        for strategy_name in CORE_STRATEGY_FIXTURES:
            shutil.copytree(
                repository_root / "strategies" / strategy_name,
                fixture_root / strategy_name,
                ignore=shutil.ignore_patterns("__pycache__", "runs"),
            )

    @classmethod
    def tearDownClass(cls) -> None:
        shutdown_logging()
        if cls._previous_state is None:
            os.environ.pop("ALGOROVER_HOME", None)
        else:
            os.environ["ALGOROVER_HOME"] = cls._previous_state
        cls._state.cleanup()

    def test_bollinger_momentum_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("bollinger_momentum")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.bollinger_momentum.strategy:BollingerMomentum",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.bollinger_momentum.strategy:BollingerMomentumConfig",
        )

    def test_rsi2_mean_reversion_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("rsi2_mean_reversion")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.rsi2_mean_reversion.strategy:RSI2MeanReversion",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.rsi2_mean_reversion.strategy:RSI2MeanReversionConfig",
        )

    def test_grid_dca_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("grid_dca")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.grid_dca.strategy:GridDCA",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.grid_dca.strategy:GridDCAConfig",
        )

    def test_grid_dca_default_and_demo_1m_presets(self) -> None:
        descriptor = resolve_strategy("grid_dca")
        names = preset_names(descriptor)
        self.assertIn("default", names)
        self.assertIn("demo_1m", names)

        _, default_preset = load_preset(descriptor, "default")
        default_resolved = resolve_strategy_parameters(
            descriptor,
            preset_strategy_values(default_preset),
        )
        self.assertEqual(default_resolved["instrument_id"], "ETHUSDT-PERP.BINANCE")
        self.assertEqual(
            default_resolved["bar_type"],
            "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
        )
        self.assertEqual(default_resolved["cooldown_bars_after_stop_loss"], 3)
        self.assertEqual(preset_venues(default_preset)["BINANCE"]["account_type"], "USDT_FUTURES")

        _, demo_preset = load_preset(descriptor, "demo_1m")
        demo_resolved = resolve_strategy_parameters(
            descriptor,
            preset_strategy_values(demo_preset),
        )
        self.assertEqual(
            demo_resolved["bar_type"],
            "ETHUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL",
        )
        self.assertEqual(demo_resolved["initial_order_fraction"], 0.35)
        self.assertEqual(demo_resolved["price_step_pct"], 1.5)
        self.assertEqual(demo_resolved["take_profit_pct"], 1.0)
        self.assertEqual(preset_backtest_values(demo_preset)["days"], 7)

    def test_dashboard_serves_one_preset_per_venue(self) -> None:
        descriptor = resolve_strategy("grid_dca")
        _, source = load_preset(descriptor, "default")
        configs = Path(self._state.name) / "strategies" / "grid_dca" / "configs"
        original = (configs / "default.json").read_text(encoding="utf-8")
        market = preset_markets(source)[0]
        variant = {
            "venues": {"OKX": {"account_type": "MARGIN", "instrument_types": ["SWAP"]}},
            "markets": [{**market, "venue": "OKX", "instrument_id": "ETH-USDT-SWAP.OKX",
                         "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"}],
            "strategy": {"instrument_id": "ETH-USDT-SWAP.OKX",
                         "bar_type": "ETH-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"},
        }
        folded = {**source, "backtest": {**source["backtest"], "venue_variants": {"OKX": variant}}}
        (configs / "default.json").write_text(json.dumps(folded), encoding="utf-8")
        try:
            benchmark = _strategy_config({"strategy": "grid_dca", "name": "default"})
            self.assertEqual(benchmark["venues"], ["BINANCE", "OKX"])
            self.assertEqual(benchmark["venue"], "BINANCE")
            # The reduced view is what the editor renders; variants never reach it.
            self.assertNotIn("venue_variants", benchmark["config"]["backtest"])
            self.assertEqual(list(benchmark["config"]["backtest"]["venues"]), ["BINANCE"])

            okx = _strategy_config({"strategy": "grid_dca", "name": "default", "venue": "okx"})
            self.assertEqual(okx["venue"], "OKX")
            self.assertEqual(list(okx["config"]["backtest"]["venues"]), ["OKX"])
            self.assertEqual(okx["config"]["strategy"]["instrument_id"], "ETH-USDT-SWAP.OKX")

            detail = _strategy_detail({"strategy": "grid_dca"})
            self.assertIn("default", detail["presets"])
            self.assertEqual(detail["preset_venues"]["default"], ["BINANCE", "OKX"])

            prepared = _prepare_backtest({"strategy": "grid_dca", "preset": "default", "venue": "OKX"})
            self.assertEqual(prepared["venue"], "OKX")
            with self.assertRaisesRegex(ValueError, "does not support venue BYBIT"):
                _prepare_backtest({"strategy": "grid_dca", "preset": "default", "venue": "BYBIT"})

        finally:
            (configs / "default.json").write_text(original, encoding="utf-8")

    def test_dashboard_serves_a_preset_that_cannot_name_its_venue(self) -> None:
        # Configurations saved before markets were filled in must still load; losing the
        # venue label is acceptable, failing the whole request is not.
        configs = Path(self._state.name) / "strategies" / "grid_dca" / "configs"
        path = configs / "dashboard_no_markets.json"
        path.write_text(json.dumps({"strategy": {}, "backtest": {"days": 30}}), encoding="utf-8")
        try:
            served = _strategy_config({"strategy": "grid_dca", "name": "dashboard_no_markets"})
            self.assertEqual(served["venues"], [])
            self.assertIsNone(served["venue"])
            self.assertEqual(served["config"]["backtest"]["days"], 30)
            detail = _strategy_detail({"strategy": "grid_dca"})
            self.assertEqual(detail["preset_venues"]["dashboard_no_markets"], [])
        finally:
            path.unlink()

    def test_workspace_cli_applies_only_execution_assumptions_and_persists_identity(self) -> None:
        descriptor = resolve_strategy("grid_dca")
        _, source = load_preset(descriptor, "default")
        original_strategy = json.loads(json.dumps(source["strategy"]))
        args = build_parser().parse_args([
            "backtest", "grid_dca", "--preset", "default", "--venue", "BINANCE",
            "--workspace-configuration", "default", "--workspace-revision", "4",
            "--workspace-digest", "a" * 64, "--starting-balance", "125000",
            "--leverage", "3", "--maker-fee-bps", "1.5", "--taker-fee-bps", "4.5",
        ])
        resolved = application_cli.workspace_preset(application_cli.resolve_preset(source, "BINANCE"), args)
        self.assertEqual(resolved["strategy"], original_strategy)
        venue = resolved["backtest"]["venues"]["BINANCE"]
        self.assertEqual(venue["starting_balance"], 125000)
        self.assertEqual(venue["default_leverage"], 3)
        self.assertEqual(venue["maker_fee_bps"], 1.5)
        self.assertEqual(venue["taker_fee_bps"], 4.5)

        with tempfile.TemporaryDirectory() as directory:
            record_path = Path(directory) / "run.json"
            record_path.write_text(json.dumps({"run_id": "run-1"}), encoding="utf-8")
            application_cli._attach_workspace_snapshot(record_path, application_cli.workspace_snapshot(args))
            record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["configuration"], {"name": "default", "revision": 4, "sha256": "a" * 64})

    def test_native_dashboard_accepts_only_reviewed_workspace_periods(self) -> None:
        prepared = _prepare_backtest({
            "strategy": "grid_dca", "preset": "default", "venue": "BINANCE", "period_days": 365,
        })
        start = datetime.fromisoformat(prepared["start"])
        end = datetime.fromisoformat(prepared["end"])
        self.assertEqual((end - start).days, 365)
        with self.assertRaisesRegex(ValueError, "30, 90, or 365"):
            _prepare_backtest({
                "strategy": "grid_dca", "preset": "default", "venue": "BINANCE", "period_days": 60,
            })

    def test_rebound_confirm_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("rebound_confirm")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.rebound_confirm.strategy:ReboundConfirm",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.rebound_confirm.strategy:ReboundConfirmConfig",
        )

    def test_rebound_confirm_default_preset(self) -> None:
        descriptor = resolve_strategy("rebound_confirm")
        self.assertIn("default", preset_names(descriptor))
        _, preset = load_preset(descriptor, "default")
        resolved = resolve_strategy_parameters(descriptor, preset_strategy_values(preset))
        self.assertEqual(resolved["instrument_id"], "BTCUSDT-PERP.BINANCE")
        self.assertEqual(resolved["rsi_recovery"], 50.0)
        self.assertEqual(preset_backtest_values(preset)["days"], 1095)
        self.assertEqual(preset_venues(preset)["BINANCE"]["oms_type"], "NETTING")

    def test_kingfisher_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("kingfisher")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.kingfisher.strategy:Kingfisher",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.kingfisher.strategy:KingfisherConfig",
        )

    def test_kite_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("kite")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.kite.strategy:Kite",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.kite.strategy:KiteConfig",
        )

    def test_rooster_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("rooster")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.rooster.strategy:Rooster",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.rooster.strategy:RoosterConfig",
        )

    def test_iguana_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("iguana")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.iguana.strategy:Iguana",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.iguana.strategy:IguanaConfig",
        )

    def test_hare_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hare")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hare.strategy:Hare",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hare.strategy:HareConfig",
        )

    def test_tortoise_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("tortoise")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.tortoise.strategy:Tortoise",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.tortoise.strategy:TortoiseConfig",
        )

    def test_hen_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hen")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hen.strategy:Hen",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hen.strategy:HenConfig",
        )

    def test_manta_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("manta")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.manta.strategy:Manta",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.manta.strategy:MantaConfig",
        )

    def test_mantis_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("mantis")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.mantis.strategy:Mantis",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.mantis.strategy:MantisConfig",
        )

    def test_coyote_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("coyote")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.coyote.strategy:Coyote",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.coyote.strategy:CoyoteConfig",
        )

    def test_salmon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("salmon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.salmon.strategy:Salmon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.salmon.strategy:SalmonConfig",
        )

    def test_bloodhound_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("bloodhound")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.bloodhound.strategy:Bloodhound",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.bloodhound.strategy:BloodhoundConfig",
        )

    def test_hawk_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hawk")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hawk.strategy:Hawk",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hawk.strategy:HawkConfig",
        )

    def test_hedgehog_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hedgehog")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hedgehog.strategy:Hedgehog",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hedgehog.strategy:HedgehogConfig",
        )

    def test_salamander_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("salamander")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.salamander.strategy:Salamander",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.salamander.strategy:SalamanderConfig",
        )

    def test_sheep_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("sheep")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.sheep.strategy:Sheep",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.sheep.strategy:SheepConfig",
        )

    def test_lemur_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("lemur")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.lemur.strategy:Lemur",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.lemur.strategy:LemurConfig",
        )

    def test_heron_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("heron")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.heron.strategy:Heron",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.heron.strategy:HeronConfig",
        )

    def test_hummingbird_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hummingbird")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hummingbird.strategy:Hummingbird",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hummingbird.strategy:HummingbirdConfig",
        )

    def test_koala_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("koala")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.koala.strategy:Koala",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.koala.strategy:KoalaConfig",
        )

    def test_bobcat_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("bobcat")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.bobcat.strategy:Bobcat",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.bobcat.strategy:BobcatConfig",
        )

    def test_beaver_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("beaver")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.beaver.strategy:Beaver",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.beaver.strategy:BeaverConfig",
        )

    def test_raccoon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("raccoon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.raccoon.strategy:Raccoon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.raccoon.strategy:RaccoonConfig",
        )

    def test_badger_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("badger")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.badger.strategy:Badger",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.badger.strategy:BadgerConfig",
        )

    def test_bison_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("bison")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.bison.strategy:Bison",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.bison.strategy:BisonConfig",
        )

    def test_piranha_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("piranha")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.piranha.strategy:Piranha",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.piranha.strategy:PiranhaConfig",
        )

    def test_lynx_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("lynx")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.lynx.strategy:Lynx",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.lynx.strategy:LynxConfig",
        )

    def test_sailfish_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("sailfish")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.sailfish.strategy:Sailfish",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.sailfish.strategy:SailfishConfig",
        )

    def test_hornet_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hornet")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hornet.strategy:Hornet",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hornet.strategy:HornetConfig",
        )

    def test_barnacle_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("barnacle")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.barnacle.strategy:Barnacle",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.barnacle.strategy:BarnacleConfig",
        )

    def test_condor_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("condor")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.condor.strategy:Condor",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.condor.strategy:CondorConfig",
        )

    def test_meerkat_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("meerkat")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.meerkat.strategy:Meerkat",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.meerkat.strategy:MeerkatConfig",
        )

    def test_falcon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("falcon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.falcon.strategy:Falcon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.falcon.strategy:FalconConfig",
        )

    def test_orca_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("orca")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.orca.strategy:Orca",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.orca.strategy:OrcaConfig",
        )

    def test_otter_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("otter")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.otter.strategy:Otter",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.otter.strategy:OtterConfig",
        )

    def test_jaguar_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("jaguar")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.jaguar.strategy:Jaguar",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.jaguar.strategy:JaguarConfig",
        )

    def test_bald_eagle_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("bald-eagle")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.bald_eagle.strategy:BaldEagle",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.bald_eagle.strategy:BaldEagleConfig",
        )

    def test_chameleon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("chameleon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.chameleon.strategy:Chameleon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.chameleon.strategy:ChameleonConfig",
        )

    def test_dire_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("dire")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.dire.strategy:Dire",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.dire.strategy:DireConfig",
        )

    def test_grizzly_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("grizzly")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.grizzly.strategy:Grizzly",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.grizzly.strategy:GrizzlyConfig",
        )

    def test_kodiak_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("kodiak")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.kodiak.strategy:Kodiak",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.kodiak.strategy:KodiakConfig",
        )

    def test_polar_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("polar")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.polar.strategy:Polar",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.polar.strategy:PolarConfig",
        )

    def test_wolverine_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("wolverine")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.wolverine.strategy:Wolverine",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.wolverine.strategy:WolverineConfig",
        )

    def test_scorpion_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("scorpion")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.scorpion.strategy:Scorpion",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.scorpion.strategy:ScorpionConfig",
        )

    def test_stag_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("stag")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.stag.strategy:Stag",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.stag.strategy:StagConfig",
        )

    def test_viper_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("viper")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.viper.strategy:Viper",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.viper.strategy:ViperConfig",
        )

    def test_gibbon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("gibbon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.gibbon.strategy:Gibbon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.gibbon.strategy:GibbonConfig",
        )

    def test_gorilla_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("gorilla")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.gorilla.strategy:Gorilla",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.gorilla.strategy:GorillaConfig",
        )

    def test_orangutan_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("orangutan")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.orangutan.strategy:Orangutan",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.orangutan.strategy:OrangutanConfig",
        )

    def test_owl_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("owl")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.owl.strategy:Owl",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.owl.strategy:OwlConfig",
        )

    def test_roach_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("roach")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.roach.strategy:Roach",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.roach.strategy:RoachConfig",
        )

    def test_egret_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("egret")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.egret.strategy:Egret",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.egret.strategy:EgretConfig",
        )

    def test_hyena_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("hyena")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.hyena.strategy:Hyena",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.hyena.strategy:HyenaConfig",
        )

    def test_marlin_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("marlin")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.marlin.strategy:Marlin",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.marlin.strategy:MarlinConfig",
        )

    def test_osprey_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("osprey")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.osprey.strategy:Osprey",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.osprey.strategy:OspreyConfig",
        )

    def test_lemon_is_discovered_without_registry(self) -> None:
        descriptor = resolve_strategy("lemon")
        self.assertEqual(
            descriptor.strategy_path,
            "strategies.lemon.strategy:Lemon",
        )
        self.assertEqual(
            descriptor.config_path,
            "strategies.lemon.strategy:LemonConfig",
        )

    def test_rsi2_mean_reversion_default_preset(self) -> None:
        descriptor = resolve_strategy("rsi2_mean_reversion")
        self.assertIn("default", preset_names(descriptor))
        _, preset = load_preset(descriptor, "default")
        resolved = resolve_strategy_parameters(descriptor, preset_strategy_values(preset))
        self.assertEqual(resolved["rsi_period"], 2)
        self.assertEqual(resolved["slow_sma_period"], 200)
        self.assertEqual(preset_backtest_values(preset)["days"], 365)

    def test_bollinger_presets_are_discovered_and_resolved(self) -> None:
        descriptor = resolve_strategy("bollinger_momentum")
        self.assertIn("default", preset_names(descriptor))
        name, preset = load_preset(descriptor, "default")
        resolved = resolve_strategy_parameters(descriptor, preset_strategy_values(preset))
        self.assertEqual(name, "default")
        self.assertEqual(resolved["instrument_id"], "ETHUSDT-PERP.BINANCE")
        self.assertEqual(resolved["bollinger_period"], 40)
        self.assertEqual(resolved["market_exit_interval_ms"], 100)
        self.assertEqual(preset_markets(preset)[0]["venue"], "BINANCE")
        self.assertEqual(preset_venues(preset)["BINANCE"]["account_type"], "USDT_FUTURES")
        self.assertNotIn("maker_fee_bps", preset_venues(preset)["BINANCE"])
        self.assertNotIn("taker_fee_bps", preset_venues(preset)["BINANCE"])

    def test_run_model_accepts_multiple_markets_and_venues(self) -> None:
        preset = {
            "backtest": {
                "markets": [
                    {"instrument_id": "BTC-USDT-SWAP.OKX", "bar_type": "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", "venue": "OKX"},
                    {"instrument_id": "ETH-USDT-SWAP.BINANCE", "bar_type": "ETH-USDT-SWAP.BINANCE-1-HOUR-LAST-EXTERNAL", "venue": "BINANCE"},
                ],
                "venues": {
                    "OKX": {"instrument_types": ["SWAP"]},
                    "BINANCE": {"instrument_types": ["PERPETUAL"]},
                },
            },
        }
        self.assertEqual(len(_run_markets(preset)), 2)
        self.assertEqual([venue.adapter.name for venue in _run_venues(preset)], ["OKX", "BINANCE"])

    def test_venue_margin_settings_enable_liquidation_by_default(self) -> None:
        preset = {
            "backtest": {
                "markets": [{"instrument_id": "BTC-USDT-SWAP.OKX", "bar_type": "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", "venue": "OKX"}],
                "venues": {"OKX": {"instrument_types": ["SWAP"]}},
            },
        }
        venue = _run_venues(preset)[0]
        self.assertEqual(venue.default_leverage, 1.0)
        self.assertFalse(venue.allow_cash_borrowing)
        self.assertTrue(venue.liquidation_enabled)

    def test_venue_margin_settings_can_be_overridden(self) -> None:
        preset = {
            "backtest": {
                "markets": [{"instrument_id": "BTC-USDT-SWAP.OKX", "bar_type": "BTC-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL", "venue": "OKX"}],
                "venues": {"OKX": {"default_leverage": 2.0, "allow_cash_borrowing": True, "liquidation_enabled": True, "liquidation_trigger_ratio": 0.8}},
            },
        }
        venue = _run_venues(preset)[0]
        self.assertEqual(venue.default_leverage, 2.0)
        self.assertTrue(venue.allow_cash_borrowing)
        self.assertTrue(venue.liquidation_enabled)
        self.assertEqual(venue.liquidation_trigger_ratio, 0.8)

    def test_venue_adapter_options_are_flattened_from_the_preset(self) -> None:
        preset = {
            "backtest": {
                "markets": [{
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                }],
                "venues": {
                    "BINANCE": {
                        "instrument_types": ["PERPETUAL"],
                        "adapter_options": {"account_type": "USDT_FUTURES"},
                    },
                },
            },
        }

        venue = _run_venues(preset)[0]

        self.assertEqual(venue.adapter_options, {
            "instrument_types": ["PERPETUAL"],
            "account_type": "USDT_FUTURES",
        })

    def test_venue_adapter_options_must_be_an_object(self) -> None:
        preset = {
            "backtest": {
                "markets": [{
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                }],
                "venues": {"BINANCE": {"adapter_options": ["USDT_FUTURES"]}},
            },
        }

        with self.assertRaisesRegex(TypeError, "adapter_options for BINANCE must be an object"):
            _run_venues(preset)

    def test_okx_native_adapter_is_discovered(self) -> None:
        descriptor = resolve_adapter("OKX")
        self.assertIn("OKXDataClientConfig", descriptor.data_config_path)
        self.assertIn("OKXLiveDataClientFactory", descriptor.data_factory_path)

    def test_assignment_values_are_typed(self) -> None:
        self.assertEqual(
            parse_assignments(["period=60", "enabled=true", 'types=["SWAP"]']),
            {"period": 60, "enabled": True, "types": ["SWAP"]},
        )

    def test_backtest_uses_preset_fees_by_default(self) -> None:
        parser = build_parser()
        parsed = parser.parse_args(["backtest", "bollinger_momentum", "--preset", "default"])
        self.assertEqual(parsed.strategy, "bollinger_momentum")
        self.assertFalse(hasattr(parsed, "instrument"))

    def test_backtest_ignores_legacy_download_false(self) -> None:
        args = build_parser().parse_args(["backtest", "bollinger_momentum", "--preset", "default"])
        with patch.object(application_cli, "preset_backtest_values", return_value={"days": 1, "download": False}), \
                patch.object(application_cli, "execute_backtest", return_value=("run-1", {})) as execute, \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(_backtest(args), 0)
        self.assertTrue(execute.call_args.args[0].download)

    def test_backtest_explicit_no_download_is_offline(self) -> None:
        args = build_parser().parse_args([
            "backtest", "bollinger_momentum", "--preset", "default", "--no-download",
        ])
        with patch.object(application_cli, "preset_backtest_values", return_value={"days": 1}), \
                patch.object(application_cli, "execute_backtest", return_value=("run-1", {})) as execute, \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(_backtest(args), 0)
        self.assertFalse(execute.call_args.args[0].download)

    def test_backtest_skip_chart_retains_artifact_export(self) -> None:
        args = build_parser().parse_args([
            "backtest", "bollinger_momentum", "--preset", "default", "--skip-chart",
        ])
        output = io.StringIO()
        with patch.object(application_cli, "preset_backtest_values", return_value={"days": 1, "export_artifacts": True}), \
                patch.object(application_cli, "execute_backtest", return_value=("run-1", {})) as execute, \
                patch("sys.stdout", new=output):
            self.assertEqual(_backtest(args), 0)
        request = execute.call_args.args[0]
        self.assertTrue(request.export_artifacts)
        self.assertFalse(request.export_chart)
        self.assertNotIn("Chart:", output.getvalue())

    def test_marketplace_commands_are_explicit_about_versions(self) -> None:
        parser = build_parser()
        parsed = parser.parse_args(["marketplace", "search", "mean reversion", "--venue", "BINANCE", "--sort", "sharpe", "--locale", "zh-Hant-HK"])
        self.assertEqual(parsed.command, "marketplace")
        self.assertEqual(parsed.query, "mean reversion")
        self.assertEqual(parsed.venue, "BINANCE")
        self.assertEqual(parsed.sort, "sharpe")
        self.assertEqual(parsed.locale, "zh-Hant-HK")

    def test_marketplace_cli_passes_locale_to_search_and_inspect(self) -> None:
        parser = build_parser()
        search_args = parser.parse_args(["marketplace", "search", "rebound", "--locale", "zh-CN"])
        self.assertIsNone(search_args.sort)
        with patch.object(application_cli.marketplace, "search", return_value={"strategies": []}) as search_request, \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(_marketplace(search_args), 0)
        self.assertEqual(search_request.call_args.kwargs["locale"], "zh-CN")
        self.assertIsNone(search_request.call_args.kwargs["sort"])

        inspect_args = parser.parse_args(["marketplace", "inspect", "rebound-confirm", "--version", "1.0.0", "--locale", "ko-KR"])
        with patch.object(application_cli.marketplace, "inspect", return_value={"strategy": {}}) as inspect_request, \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(_marketplace(inspect_args), 0)
        inspect_request.assert_called_once_with("rebound-confirm", "1.0.0", locale="ko-KR")

    def test_marketplace_package_installs_one_native_package(self) -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("sample/__init__.py", "")
            package.writestr("sample/strategy.py", "strategy = True\n")
        builtin_zip = zip

        def python_39_zip(*iterables):  # type: ignore[no-untyped-def]
            return builtin_zip(*iterables)

        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("ALGOROVER_HOME")
            os.environ["ALGOROVER_HOME"] = directory
            try:
                with patch("builtins.zip", side_effect=python_39_zip):
                    result = install_package("sample", "1.0.0", archive.getvalue(), require_unused=trading_usage.require_strategy_unused)
                self.assertEqual(result, {"installed": "sample", "version": "1.0.0", "action": "installed"})
                marker = json.loads((Path(directory) / "strategies" / "sample" / ".marketplace.json").read_text())
                self.assertEqual(marker, {
                    "source": "algorover-marketplace",
                    "slug": "sample",
                    "version": "1.0.0",
                    "package_sha256": hashlib.sha256(archive.getvalue()).hexdigest(),
                })
            finally:
                if previous is None:
                    os.environ.pop("ALGOROVER_HOME", None)
                else:
                    os.environ["ALGOROVER_HOME"] = previous

    def test_marketplace_install_and_live_preset_read_are_compatible_with_dataset_metadata(self) -> None:
        dataset_id = "12345678-1234-4234-9234-123456789abc"
        dataset_sha = "d" * 64
        provenance = {
            "input_dataset": {"id": dataset_id, "sha256": dataset_sha},
            "strategy_source_sha256": "a" * 64,
            "preset_sha256": "b" * 64,
            "algorover_version": "1.0.0",
            "nautilus_trader_version": "1.228.0",
        }
        preset = {
            "strategy": {"lookback": 20},
            "backtest": {
                "markets": [{
                    "instrument_id": "BTCUSDT-PERP.BINANCE",
                    "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                    "venue": "BINANCE",
                }],
                "venues": {"BINANCE": {"default_leverage": 1}},
            },
        }
        expected_runtime_inputs = None
        for label, benchmark, run in (
            ("legacy", {"preset": "default", "run_id": "benchmark"}, {"run_id": "benchmark"}),
            (
                "dataset-v2",
                {
                    "preset": "default",
                    "run_id": "benchmark",
                    "dataset": {"id": dataset_id, "sha256": dataset_sha},
                },
                {"run_id": "benchmark", "provenance": provenance},
            ),
        ):
            with self.subTest(package=label), tempfile.TemporaryDirectory() as directory:
                archive = io.BytesIO()
                manifest = {
                    "slug": "sample",
                    "version": "1.0.0",
                    "name": "Sample",
                    "summary": "Sample strategy",
                    "risk_profile": "balanced",
                    "capacity": {"usd": 125000},
                    "markets": {"assets": ["BTC"]},
                    "benchmark": benchmark,
                }
                with zipfile.ZipFile(archive, "w") as package:
                    package.writestr("sample/__init__.py", "")
                    package.writestr("sample/strategy.py", "strategy = True\n")
                    package.writestr("sample/marketplace.json", json.dumps(manifest))
                    package.writestr("sample/configs/default.json", json.dumps(preset))
                    package.writestr("sample/runs/benchmark/run.json", json.dumps(run))
                previous = os.environ.get("ALGOROVER_HOME")
                os.environ["ALGOROVER_HOME"] = directory
                try:
                    install_package("sample", "1.0.0", archive.getvalue(), require_unused=trading_usage.require_strategy_unused)
                    root = Path(directory) / "strategies" / "sample"
                    descriptor = Mock()
                    descriptor.name = "sample"
                    selected, loaded = load_preset(descriptor, None)
                    runtime_inputs = (
                        selected,
                        preset_strategy_values(loaded),
                        preset_backtest_values(loaded),
                        preset_markets(loaded),
                        preset_venues(loaded),
                    )
                    if expected_runtime_inputs is None:
                        expected_runtime_inputs = runtime_inputs
                    else:
                        self.assertEqual(runtime_inputs, expected_runtime_inputs)

                    # Local user-facing summaries continue to expose only
                    # ordinary strategy fields, while the installed package retains
                    # the immutable evidence needed for offline audit.
                    content = _strategy_content(root, "sample", "en")
                    self.assertEqual(content["display_name"], "Sample")
                    self.assertEqual(content["assets"], ["BTC"])
                    self.assertNotIn("dataset", content)
                    self.assertNotIn("provenance", content)
                    self.assertEqual(
                        json.loads((root / "marketplace.json").read_text(encoding="utf-8"))["benchmark"],
                        benchmark,
                    )
                    self.assertEqual(
                        json.loads((root / "runs" / "benchmark" / "run.json").read_text(encoding="utf-8")),
                        run,
                    )
                finally:
                    if previous is None:
                        os.environ.pop("ALGOROVER_HOME", None)
                    else:
                        os.environ["ALGOROVER_HOME"] = previous

    def test_marketplace_update_replaces_default_and_preserves_user_state(self) -> None:
        initial = io.BytesIO()
        with zipfile.ZipFile(initial, "w") as package:
            package.writestr("sample/__init__.py", "")
            package.writestr("sample/strategy.py", "version = 1\n")
            package.writestr("sample/configs/default.json", '{"version": 1}\n')
            package.writestr("sample/runs/published/metrics.json", "{}\n")
        updated = io.BytesIO()
        with zipfile.ZipFile(updated, "w") as package:
            package.writestr("sample/__init__.py", "")
            package.writestr("sample/strategy.py", "version = 2\n")
            package.writestr("sample/configs/default.json", '{"version": 2}\n')
            package.writestr("sample/runs/new-benchmark/metrics.json", "{}\n")
        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("ALGOROVER_HOME")
            os.environ["ALGOROVER_HOME"] = directory
            try:
                install_package("sample", "1.0.0", initial.getvalue(), require_unused=trading_usage.require_strategy_unused)
                root = Path(directory) / "strategies" / "sample"
                (root / "configs" / "my-config.json").write_text('{"custom": true}\n', encoding="utf-8")
                (root / "runs" / "local-run").mkdir()
                (root / "runs" / "local-run" / "metrics.json").write_text("{}\n", encoding="utf-8")

                result = install_package("sample", "2.0.0", updated.getvalue(), require_unused=trading_usage.require_strategy_unused)

                self.assertEqual(result["action"], "updated")
                self.assertEqual((root / "strategy.py").read_text(encoding="utf-8"), "version = 2\n")
                self.assertEqual((root / "configs" / "default.json").read_text(encoding="utf-8"), '{"version": 2}\n')
                self.assertEqual((root / "configs" / "my-config.json").read_text(encoding="utf-8"), '{"custom": true}\n')
                self.assertTrue((root / "runs" / "local-run" / "metrics.json").is_file())
                self.assertTrue((root / "runs" / "new-benchmark" / "metrics.json").is_file())
            finally:
                if previous is None:
                    os.environ.pop("ALGOROVER_HOME", None)
                else:
                    os.environ["ALGOROVER_HOME"] = previous

    def test_strategy_remove_requires_confirmation_and_removes_local_package(self) -> None:
        package = Path(os.environ["ALGOROVER_HOME"]) / "strategies" / "removable"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        parser = build_parser()
        without_confirmation = parser.parse_args(["strategies", "remove", "removable"])
        with self.assertRaisesRegex(ValueError, "requires --confirm"):
            _strategies(without_confirmation)
        confirmed = parser.parse_args(["strategies", "remove", "removable", "--confirm"])
        self.assertEqual(_strategies(confirmed), 0)
        self.assertFalse(package.exists())

    def test_trading_record_is_reduced_to_the_selected_venue(self) -> None:
        def record(venue: str) -> dict:
            arguments = trading_arguments("demo", venue, "grid_dca",
                                          {"preset": "default", "venue": venue, "workspace_plan": None})
            return build_trading_record(arguments, "demo")[1]

        binance = record("BINANCE")
        self.assertEqual([venue["adapter"] for venue in binance["venues"]], ["BINANCE"])
        self.assertTrue(binance["markets"])
        self.assertEqual({market["venue"] for market in binance["markets"]}, {"BINANCE"})
        okx = record("OKX")
        self.assertEqual([venue["adapter"] for venue in okx["venues"]], ["OKX"])
        self.assertEqual({market["venue"] for market in okx["markets"]}, {"OKX"})
        with self.assertRaisesRegex(ValueError, r"does not support venue BYBIT.*BINANCE.*OKX"):
            record("BYBIT")

    def test_trading_venue_selection_rejects_mismatched_strategy_instruments(self) -> None:
        record = {
            "strategy": {"parameters": {"instrument_id": "BTCUSDT-PERP.BINANCE"}},
            "markets": [{"instrument_id": "BTC-USDT-SWAP.OKX", "venue": "OKX"}],
            "venues": [{"adapter": "OKX"}],
        }
        with self.assertRaisesRegex(ValueError, "does not contain strategy instruments"):
            select_trading_venue(record, "OKX")

    def test_trading_venue_selection_filters_a_multi_venue_record(self) -> None:
        record = {
            "strategy": {"parameters": {"rsi_length": 14}},
            "markets": [
                {"instrument_id": "BTCUSDT-PERP.BINANCE", "venue": "BINANCE"},
                {"instrument_id": "BTC-USDT-SWAP.OKX", "venue": "OKX"},
            ],
            "venues": [{"adapter": "BINANCE"}, {"adapter": "OKX"}],
        }
        select_trading_venue(record, "okx")
        self.assertEqual(record["markets"], [{"instrument_id": "BTC-USDT-SWAP.OKX", "venue": "OKX"}])
        self.assertEqual(record["venues"], [{"adapter": "OKX"}])

    def test_okx_credentials_are_discovered_from_native_config(self) -> None:
        keys = {
            item["environment_variable"]
            for item in credential_requirements(resolve_adapter("OKX"), "live")
        }
        self.assertEqual(
            keys,
            {"OKX_LIVE_API_KEY", "OKX_LIVE_API_SECRET", "OKX_LIVE_API_PASSPHRASE"},
        )

    def test_okx_demo_credentials_are_separate(self) -> None:
        keys = {
            item["environment_variable"]
            for item in credential_requirements(resolve_adapter("OKX"), "demo")
        }
        self.assertEqual(
            keys,
            {"OKX_DEMO_API_KEY", "OKX_DEMO_API_SECRET", "OKX_DEMO_API_PASSPHRASE"},
        )

    def test_project_env_is_loaded_without_overwriting_process(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("CODEX_TEST_ONE='value one'\nCODEX_TEST_TWO=file-value\n")
            os.environ["CODEX_TEST_TWO"] = "process-value"
            try:
                load_env(path)
                self.assertEqual(os.environ["CODEX_TEST_ONE"], "value one")
                self.assertEqual(os.environ["CODEX_TEST_TWO"], "process-value")
            finally:
                os.environ.pop("CODEX_TEST_ONE", None)
                os.environ.pop("CODEX_TEST_TWO", None)

    def test_application_log_is_json_and_redacts_secrets(self) -> None:
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                logger = configure_logging(directory=root, level="INFO")
                logger.info(
                    "safe event",
                    extra={"event": "test.completed", "params": {"api_key": "sentinel", "value": 3}},
                )
                for handler in logger.handlers:
                    handler.flush()
                files = list(root.glob("algorover-*-p*.log"))
                self.assertEqual(len(files), 1)
                row = json.loads(files[0].read_text(encoding="utf-8"))
                self.assertEqual(row["event"], "test.completed")
                self.assertEqual(row["params"]["api_key"], "[REDACTED]")
                self.assertRegex(row["timestamp"], r"[+-]\d\d:\d\d$")
                shutdown_logging()
                files[0].unlink()
        finally:
            configure_logging(directory=Path(self._state.name) / "logs", level="INFO")

    def test_application_log_falls_back_to_stderr_when_directory_is_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "not-a-directory"
            invalid.write_text("occupied", encoding="utf-8")
            logger = configure_logging(directory=invalid, level="INFO")
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                logger.info("fallback event", extra={"event": "test.fallback"})
            row = json.loads(stderr.getvalue())
            self.assertEqual(row["event"], "test.fallback")
        configure_logging(directory=Path(self._state.name) / "logs", level="INFO")

    def test_log_cleanup_preserves_non_log_artifacts(self) -> None:
        from datetime import date

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = root / "algorover-2026-01-01-p1.log"
            recent = root / "algorover-2026-02-10-p1.log"
            unrelated = root / "report.json"
            for path in (old, recent, unrelated):
                path.write_text("x", encoding="utf-8")
            cleanup_logs(root, today=date(2026, 2, 10))
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(unrelated.exists())

    def test_log_cleanup_tolerates_unreadable_run_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with patch("algorover.platform.logging.iter_run_directories", side_effect=PermissionError("denied")):
                cleanup_logs(Path(directory))

    def test_reconfigure_updates_level_for_same_directory(self) -> None:
        directory = Path(self._state.name) / "logs"
        logger = configure_logging(directory=directory, level="INFO")
        self.assertEqual(logger.level, logging.INFO)
        logger = configure_logging(directory=directory, level="ERROR")
        self.assertEqual(logger.level, logging.ERROR)
        configure_logging(directory=directory, level="INFO")

    def test_log_cleanup_removes_only_inactive_expired_nautilus_log(self) -> None:
        from datetime import date, datetime

        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("ALGOROVER_HOME")
            os.environ["ALGOROVER_HOME"] = directory
            try:
                run = Path(directory) / "strategies" / "sample" / "runs" / "run-old"
                run.mkdir(parents=True)
                (run / "run.json").write_text("{}", encoding="utf-8")
                report = run / "metrics.json"
                report.write_text("{}", encoding="utf-8")
                native_log = run / "nautilus.log"
                native_log.write_text("old", encoding="utf-8")
                old_timestamp = datetime(2026, 1, 1).timestamp()
                os.utime(native_log, (old_timestamp, old_timestamp))
                cleanup_logs(Path(directory) / "logs", today=date(2026, 2, 10))
                self.assertFalse(native_log.exists())
                self.assertTrue(report.exists())
                self.assertTrue((run / "run.json").exists())
            finally:
                if previous is None:
                    os.environ.pop("ALGOROVER_HOME", None)
                else:
                    os.environ["ALGOROVER_HOME"] = previous

    def test_redact_handles_nested_values(self) -> None:
        self.assertEqual(
            redact({"password": "one", "nested": {"OKX_LIVE_API_SECRET": "two", "safe": "token=three"}}),
            {"password": "[REDACTED]", "nested": {"OKX_LIVE_API_SECRET": "[REDACTED]", "safe": "token=[REDACTED]"}},
        )

    def test_binance_futures_leverage_is_mapped_to_raw_symbols(self) -> None:
        venue = {"adapter": "BINANCE", "adapter_options": {}, "account_type": "USDT_FUTURES",
                 "default_leverage": 2.0, "leverages": None}
        markets = [{"instrument_id": "ETHUSDT-PERP.BINANCE", "bar_type": "ETHUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL",
                    "venue": "BINANCE"}]
        self.assertEqual(binance_futures_leverages(venue, markets), {"ETHUSDT": 2})


if __name__ == "__main__":
    unittest.main()
