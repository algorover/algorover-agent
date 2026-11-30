"""Custom strategies (ADR 0016): naming, package copies, drafts, revisions and the operations.

The package check runs the real inspection subprocess in ``RealPackageCheckTests``; the
other tests stand in for it so they stay fast.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import tempfile
import unittest
from unittest.mock import patch

from algorover_core.runtime_operations import OwnerFailure

from algorover.custom_strategies import markets, naming
from algorover.custom_strategies.package import custom_manifest, package_file_allowed, rewrite_self_imports
from algorover.custom_strategies.store import CustomStrategyError, CustomStrategyStore
from algorover.custom_strategies.display_names import strategy_display_name, strategy_display_names
from algorover.platform.paths import bound_account
from algorover.runtime_operations import LiveRuntimeOperations
from algorover.services.custom_strategies import _value_type, validate_parameter_types
from algorover.inspection import Inspection
from algorover.services.telemetry import without_custom_identity
from support.fake_inspection import FakeInspection
from support.stub_tasks import StubJobs
from algorover import trading_usage
from algorover.strategies.workspace import inherit_workspace_configuration

RUNTIME_ID = "sha256:" + "7" * 64
ACCOUNT = "c" * 64
NAME = "netting_dca"
SLUG = "netting-dca"

STRATEGY = '''
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy

from strategies.netting_dca.helpers import double


class NettingDcaConfig(StrategyConfig, frozen=True):
    instrument_id: str = "BTCUSDT-PERP.BINANCE"
    bar_type: str = "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"
    period: int = 10
    stop_loss_pct: float = 5.0
    note: str = ""


class NettingDca(Strategy):
    def __init__(self, config: NettingDcaConfig) -> None:
        super().__init__(config)
        self.width = double(config.period)
'''
INIT = '''from strategies.netting_dca.strategy import NettingDca
from strategies.netting_dca.strategy import NettingDcaConfig

__all__ = ["NettingDca", "NettingDcaConfig"]
'''
PRESET = {
    "strategy": {"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                 "period": 14, "stop_loss_pct": 5.0},
    "backtest": {
        "markets": [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL",
                     "venue": "BINANCE", "data_type": "bars"}],
        "venues": {"BINANCE": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                               "default_leverage": 2}},
    },
}
MANIFEST = {
    "slug": SLUG, "version": "1.2.0", "name": "Netting DCA",
    "translations": {"zh-CN": {"name": "净额 DCA", "summary": "摘要"}},
    "benchmark": {"evidence": {}}, "backtest": {"return_pct": 1}, "capacity": {"usd": 1000},
    "execution_profile": {"maximum_supported_leverage": 3.0, "default_leverage": 2.0},
    "parameter_definitions": [
        {"name": "period", "path": "strategy.period", "editable": False, "value_type": "integer",
         "constraints": {"minimum": 5, "maximum": 30}},
    ],
}


def install_source(strategies: Path, *, name: str = NAME, slug: str = SLUG, version: str = "1.2.0") -> Path:
    package = strategies / name
    (package / "configs").mkdir(parents=True)
    (package / "tests").mkdir()
    (strategies / "__init__.py").touch()
    (package / "__init__.py").write_text(INIT.replace("netting_dca", name))
    (package / "strategy.py").write_text(STRATEGY.replace("netting_dca", name))
    (package / "helpers.py").write_text("def double(value):\n    return value * 2\n")
    (package / "configs" / "default.json").write_text(json.dumps(PRESET))
    (package / "marketplace.json").write_text(json.dumps({**MANIFEST, "slug": slug, "version": version}))
    (package / "tests" / "test_strategy.py").write_text("x = 1\n")
    (package / ".marketplace.json").write_text(json.dumps({"source": "algorover-marketplace", "slug": slug,
                                                           "version": version, "package_sha256": "a" * 64}))
    runs = package / "runs" / "20260101-000000-000000"
    runs.mkdir(parents=True)
    (runs / "run.json").write_text("{}")
    return package


def variant_preset() -> dict:
    """``PRESET`` offered on OKX and GATEIO as well, the shape most published presets have."""
    preset = json.loads(json.dumps(PRESET))
    preset["backtest"]["venue_variants"] = {
        venue: {"venues": {venue: {"starting_balance": 1000, "base_currency": "USDT", "account_type": "MARGIN"}},
                "markets": [{"instrument_id": instrument, "bar_type": f"{instrument}-1-HOUR-LAST-EXTERNAL",
                             "venue": venue, "data_type": "bars"}],
                "strategy": {"instrument_id": instrument, "bar_type": f"{instrument}-1-HOUR-LAST-EXTERNAL"},
                **({"days": 200} if venue == "GATEIO" else {})}
        for venue, instrument in (("OKX", "BTC-USDT-SWAP.OKX"), ("GATEIO", "BTC_USDT-PERP.GATEIO"))}
    return preset


def listed_preset() -> dict:
    """EP-554's shape: one Binance market named in lists, as several published strategies do."""
    instrument = "SUIUSDT-PERP.BINANCE"
    return {
        "strategy": {"instrument_ids": [instrument], "bar_types": [f"{instrument}-1-HOUR-LAST-EXTERNAL"], "bar_minutes": 60},
        "backtest": {"markets": [{"instrument_id": instrument, "bar_type": f"{instrument}-1-HOUR-LAST-EXTERNAL",
                                  "venue": "BINANCE", "data_type": "bars"}],
                     "venues": json.loads(json.dumps(PRESET["backtest"]["venues"]))},
    }


# A strategy on instruments named in lists that trades exactly one, as EP-554's did.
LISTED_STRATEGY = '''
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy


class NettingDcaConfig(StrategyConfig, frozen=True):
    instrument_ids: list[str]
    bar_types: list[str]
    bar_minutes: int = 60


class NettingDca(Strategy):
    def __init__(self, config: NettingDcaConfig) -> None:
        super().__init__(config)
        if len(config.instrument_ids) != 1:
            raise ValueError("One instrument required")
'''


def passing_check(path: Path, name: str, digest: str, presets: list[str]) -> dict:
    return {"problems": [], "descriptor": {"strategy": name, "strategy_path": f"strategies.{name}.strategy:NettingDca",
                                           "config_path": f"strategies.{name}.strategy:NettingDcaConfig",
                                           "config_schema": {"type": "object", "properties": {
                                               "instrument_id": {"type": "string"}, "bar_type": {"type": "string"},
                                               "period": {"type": "integer"}, "stop_loss_pct": {"type": "number"}}}}}


def no_parameter_problems(path: Path, descriptor: dict, presets: list[str]) -> list:
    return []


class NamingTests(unittest.TestCase):
    def test_display_width_counts_cjk_and_full_width_as_two(self) -> None:
        self.assertEqual(naming.display_width("ATR 加仓"), 8)
        self.assertEqual(naming.display_width("ＡＢ"), 4)

    def test_labels_follow_the_width_character_and_meaning_rules(self) -> None:
        names = ["Netting DCA", "净额 DCA"]
        self.assertEqual(naming.validate_label("  ATR   加仓 ", names), "ATR 加仓")
        self.assertEqual(naming.validate_label("八个汉字八个汉字", names), "八个汉字八个汉字")
        cases = {"": "empty", "a": "too_short", "九个汉字九个汉字九": "too_long", "ATR_加仓": "characters",
                 "自定义 2": "generic", "Custom": "generic", "Netting DCA v2": "repeats_name", "净额dca 改": "repeats_name"}
        for value, reason in cases.items():
            with self.subTest(value=value), self.assertRaises(naming.LabelError) as raised:
                naming.validate_label(value, names)
            self.assertEqual(raised.exception.reason, reason)
        self.assertEqual(naming.validate_label("MA200 过滤 (4h)", names), "MA200 过滤 (4h)")

    def test_duplicate_labels_get_a_number_that_still_fits(self) -> None:
        self.assertEqual(naming.unique_label("ATR 加仓", ["atr 加仓"]), ("ATR 加仓 2", True))
        self.assertEqual(naming.unique_label("ＡＴＲ", ["ATR", "atr 2"]), ("ＡＴＲ 3", True))
        label, adjusted = naming.unique_label("八个汉字八个汉字", ["八个汉字八个汉字"])
        self.assertTrue(adjusted)
        self.assertLessEqual(naming.display_width(label), naming.LABEL_MAX_WIDTH)
        self.assertEqual(naming.unique_label("Fresh", ["Other"]), ("Fresh", False))

    def test_automatic_labels_read_in_each_language(self) -> None:
        label = naming.auto_label(2)
        self.assertEqual([naming.label_text(label, locale) for locale in ("en", "zh-CN", "zh-TW", "ko")],
                         ["Custom 2", "自定义 2", "自訂 2", "커스텀 2"])
        self.assertEqual(naming.next_auto_seq([naming.auto_label(1), naming.user_label("x"), naming.auto_label(4)]), 5)
        self.assertEqual(naming.display_name({"en": "Netting DCA", "zh-CN": "净额 DCA"}, label, "zh-CN"), "净额 DCA · 自定义 2")
        self.assertEqual(naming.display_name({"en": "Netting DCA"}, label, "ko"), "Netting DCA · 커스텀 2")

    def test_revision_identifiers_round_trip_and_satisfy_the_contract_patterns(self) -> None:
        import re

        custom_id = naming.new_custom_id()
        self.assertTrue(naming.valid_custom_id(custom_id))
        slug, version = naming.revision_slug(custom_id, 12), naming.revision_version(12)
        self.assertRegex(slug, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        self.assertTrue(re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version))
        self.assertEqual(naming.parse_revision_slug(slug), (custom_id, 12))
        self.assertEqual(naming.parse_revision_directory(slug.replace("-", "_")), (custom_id, 12))
        self.assertEqual(naming.revision_directory(custom_id, 12), slug.replace("-", "_"))
        self.assertIsNone(naming.parse_revision_slug("custom-abc-r1"))
        self.assertTrue(naming.is_custom_identifier("custom_k7m2q9_r3"))
        self.assertFalse(naming.is_custom_identifier("customer-alpha"))


class PackageTests(unittest.TestCase):
    def test_self_imports_become_relative_at_every_depth(self) -> None:
        source = (b"from strategies.alpha.strategy import A, B\n"
                  b"from strategies.alpha import helpers\n"
                  b"from os import path\n"
                  b"def f():\n    from strategies.alpha.sub.deep import x  # lazy\n    return x\n"
                  b"from .already import y\n")
        top, problems = rewrite_self_imports(source, PurePosixPath("__init__.py"))
        self.assertEqual(problems, [])
        self.assertIn(b"from .strategy import A, B\n", top)
        self.assertIn(b"from . import helpers\n", top)
        self.assertIn(b"    from .sub.deep import x  # lazy\n", top)
        self.assertIn(b"from os import path\n", top)
        nested, _ = rewrite_self_imports(b"from strategies.alpha.strategy import A\n", PurePosixPath("sub/mod.py"))
        self.assertEqual(nested, b"from ..strategy import A\n")
        self.assertEqual(rewrite_self_imports(top, PurePosixPath("__init__.py"))[0], top)

    def test_imports_that_cannot_be_rewritten_are_reported_with_their_line(self) -> None:
        _, problems = rewrite_self_imports(b"import os\nimport strategies.alpha.strategy as s\n", PurePosixPath("strategy.py"))
        self.assertEqual([(item["kind"], item["file"], item["line"]) for item in problems],
                         [("import_rewrite", "strategy.py", 2)])
        _, problems = rewrite_self_imports(b"def broken(:\n", PurePosixPath("strategy.py"))
        self.assertEqual((problems[0]["kind"], problems[0]["line"]), ("syntax_error", 1))

    def test_only_shipped_package_files_belong_to_a_package(self) -> None:
        allowed = ["__init__.py", "strategy.py", "sub/mod.py", "configs/default.json", "marketplace.json", "LICENSE"]
        refused = ["runs/x/run.json", "configs/sub/a.json", "notes.txt", "tests/test_a.py", "test_strategy.py",
                   "__pycache__/a.py", ".marketplace.json", "../escape.py", "data.csv", "configs/a.yaml"]
        for name in allowed:
            self.assertTrue(package_file_allowed(PurePosixPath(name)), name)
        for name in refused:
            self.assertFalse(package_file_allowed(PurePosixPath(name)), name)

    def test_custom_manifest_keeps_names_and_drops_publisher_evidence_and_bounds(self) -> None:
        cleaned = custom_manifest(MANIFEST)
        self.assertEqual((cleaned["name"], cleaned["translations"]), (MANIFEST["name"], MANIFEST["translations"]))
        for field in ("benchmark", "backtest", "capacity"):
            self.assertNotIn(field, cleaned)
        self.assertNotIn("maximum_supported_leverage", cleaned["execution_profile"])
        self.assertEqual(cleaned["parameter_definitions"][0], {"name": "period", "path": "strategy.period",
                                                               "editable": True, "value_type": "integer"})
        self.assertIn("constraints", MANIFEST["parameter_definitions"][0])


class MarketTests(unittest.TestCase):
    """Bar type syntax and changing what a one-market preset trades (``custom_strategies.markets``)."""

    def test_bar_types_name_the_parts_they_lack(self) -> None:
        for value in ("BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "BTC-USDT-SWAP.OKX-5-MINUTE-LAST-INTERNAL@1-MINUTE-EXTERNAL",
                      "btcusdt-perp.binance-1-hour-last-external"):
            self.assertIsNone(markets.bar_type_problem(value), value)
        bare = markets.bar_type_problem("BTCUSDT-PERP.BINANCE")
        self.assertEqual((bare["missing"], bare["invalid"], bare["example"]),
                         (["step", "aggregation", "price_type", "source"], [], "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"))
        self.assertIn("lacks the step, aggregation, price type, source", bare["message"])
        self.assertEqual(markets.bar_type_problem("BTCUSDT-PERP.BINANCE-1-HOUR")["missing"], ["price_type", "source"])
        self.assertEqual(markets.bar_type_problem("BTCUSDT-PERP.BINANCE-0-HOURS-LAST-EXTERNAL")["invalid"], ["step", "aggregation"])
        self.assertEqual(markets.bar_type_problem("BTCUSDT-PERP")["missing"], ["instrument_id"])
        self.assertEqual(markets.bar_type_problem("")["missing"][0], "instrument_id")
        self.assertEqual(markets.bar_type_problem("X.BINANCE-1-HOUR-LAST-EXTERNAL@1-MINUTES")["invalid"], ["composite"])

    def test_a_bar_type_must_be_data_the_backtest_loads(self) -> None:
        market = [{"instrument_id": "BTCUSDT-PERP.BINANCE", "bar_type": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}]
        self.assertTrue(markets.bar_covered("BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", market))
        self.assertFalse(markets.bar_covered("BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL", market))
        self.assertFalse(markets.bar_covered("ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", market))
        # Bars the engine aggregates itself only need their instrument's data.
        self.assertTrue(markets.bar_covered("BTCUSDT-PERP.BINANCE-4-HOUR-LAST-INTERNAL@1-HOUR-EXTERNAL", market))
        self.assertFalse(markets.bar_covered("ETHUSDT-PERP.BINANCE-4-HOUR-LAST-INTERNAL", market))

    def test_choice_describes_the_market_and_what_each_symbol_keeps(self) -> None:
        choice = markets.market_choice(variant_preset())
        self.assertEqual((choice["retargetable"], choice["symbol"], choice["timeframe"]), (True, "BTC", "1-HOUR"))
        self.assertEqual([item["venue"] for item in choice["venues"]], ["BINANCE", "OKX", "GATEIO"])
        offered = {item["symbol"]: item["venues"] for item in choice["symbols"]}
        self.assertEqual((offered["BTC"], offered["SOL"], offered["XRP"]),
                         (["BINANCE", "OKX", "GATEIO"], ["BINANCE", "OKX"], ["BINANCE"]))
        odd = json.loads(json.dumps(PRESET))
        odd["strategy"]["bar_type"] = odd["backtest"]["markets"][0]["bar_type"] = "BTCUSDT-PERP.BINANCE-2-MINUTE-LAST-EXTERNAL"
        self.assertEqual(markets.market_choice(odd)["timeframes"][0], "2-MINUTE")

    def test_retarget_rewrites_strategy_markets_and_variants_together(self) -> None:
        from algorover_backtest_core.preset_schema import preset_venue_options, resolve_preset, validate_venue_variants

        preset = variant_preset()
        changed, changes = markets.retarget(preset, "SOL", "4-HOUR")
        self.assertEqual([(item["venue"], item["action"], item["instrument_id"]["to"], item["bar_type"]["to"]) for item in changes], [
            ("BINANCE", "update", "SOLUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"),
            ("OKX", "update", "SOL-USDT-SWAP.OKX", "SOL-USDT-SWAP.OKX-4-HOUR-LAST-EXTERNAL"),
            ("GATEIO", "remove", None, None)])
        validate_venue_variants(changed)
        self.assertEqual(preset_venue_options(changed), ["BINANCE", "OKX"])
        for venue in ("BINANCE", "OKX"):
            resolved = resolve_preset(changed, venue)
            market = resolved["backtest"]["markets"][0]
            self.assertEqual((resolved["strategy"]["instrument_id"], resolved["strategy"]["bar_type"]),
                             (market["instrument_id"], market["bar_type"]))
            self.assertEqual((resolved["strategy"]["period"], market["data_type"]), (14, "bars"))
        self.assertEqual(changed["backtest"]["venues"], preset["backtest"]["venues"])
        self.assertEqual(preset, variant_preset())
        # Only the timeframe; every venue keeps its symbol and the data it loads follows.
        changed, changes = markets.retarget(preset, "BTC", "1-DAY")
        self.assertEqual([item["action"] for item in changes], ["update"] * 3)
        self.assertEqual(changed["backtest"]["venue_variants"]["GATEIO"]["days"], 200)
        self.assertEqual(changed["backtest"]["venue_variants"]["OKX"]["markets"][0]["bar_type"], "BTC-USDT-SWAP.OKX-1-DAY-LAST-EXTERNAL")
        same, changes = markets.retarget(preset, "BTC", "1-HOUR")
        self.assertEqual((same, [item["action"] for item in changes]), (preset, ["unchanged"] * 3))
        # A symbol only the benchmark venue lists leaves a preset without variants.
        alone, _ = markets.retarget(preset, "XRP", "1-HOUR")
        self.assertNotIn("venue_variants", alone["backtest"])

    def test_a_symbol_outside_the_shortlist_keeps_its_venues_when_only_the_timeframe_changes(self) -> None:
        text = json.dumps(variant_preset())
        preset = json.loads(text.replace("BTCUSDT", "ONDOUSDT").replace("BTC-USDT", "ONDO-USDT").replace("BTC_USDT", "ONDO_USDT"))
        choice = markets.market_choice(preset)
        self.assertEqual((choice["retargetable"], choice["symbol"]), (True, "ONDO"))
        # The symbol it trades is selectable (first), beside the shortlist.
        self.assertEqual(choice["symbols"][0], {"symbol": "ONDO", "venues": ["BINANCE", "OKX", "GATEIO"]})
        self.assertEqual([item["symbol"] for item in choice["symbols"]][1:], list(markets.SYMBOLS))
        for timeframe in ("1-MINUTE", "5-MINUTE", "15-MINUTE"):
            changed, changes = markets.retarget(preset, "ONDO", timeframe)
            self.assertEqual([(item["venue"], item["action"], item["instrument_id"]["to"], item["bar_type"]["to"]) for item in changes], [
                ("BINANCE", "update", "ONDOUSDT-PERP.BINANCE", f"ONDOUSDT-PERP.BINANCE-{timeframe}-LAST-EXTERNAL"),
                ("OKX", "update", "ONDO-USDT-SWAP.OKX", f"ONDO-USDT-SWAP.OKX-{timeframe}-LAST-EXTERNAL"),
                ("GATEIO", "update", "ONDO_USDT-PERP.GATEIO", f"ONDO_USDT-PERP.GATEIO-{timeframe}-LAST-EXTERNAL")])
            self.assertEqual(changed["strategy"]["bar_type"], changed["backtest"]["markets"][0]["bar_type"])
            self.assertEqual(changed["strategy"]["instrument_id"], "ONDOUSDT-PERP.BINANCE")
        same, changes = markets.retarget(preset, "ONDO", "1-HOUR")
        self.assertEqual((same, [item["action"] for item in changes]), (preset, ["unchanged"] * 3))
        # The checks that remain: an unknown timeframe, and switching to a symbol not offered.
        for symbol, timeframe, reason in (("ONDO", "7-HOUR", "timeframe_unsupported"), ("PEPE", "1-HOUR", "symbol_unsupported")):
            with self.assertRaises(markets.MarketChangeError) as raised:
                markets.retarget(preset, symbol, timeframe)
            self.assertEqual(raised.exception.reason, reason)
        # Switching away follows the shortlist as before; ONDO is then no longer offered.
        moved, changes = markets.retarget(preset, "SOL", "1-HOUR")
        self.assertEqual([item["action"] for item in changes], ["update", "update", "remove"])
        self.assertNotIn("ONDO", [item["symbol"] for item in markets.market_choice(moved)["symbols"]])

    def basket(self) -> dict:
        """A portfolio on three Binance markets that also reads BTC on a slower bar."""
        ids = [f"{coin}USDT-PERP.BINANCE" for coin in ("BTC", "ETH", "ADA")]
        return {
            "strategy": {"instrument_ids": ids, "bar_types": [f"{value}-1-HOUR-LAST-EXTERNAL" for value in ids],
                         "signal_instrument_id": ids[0], "signal_bar_type": f"{ids[0]}-4-HOUR-LAST-EXTERNAL",
                         "signal_parameters": {"n": 20}, "leverage": 1.0},
            "backtest": {
                "markets": [{"instrument_id": value, "bar_type": f"{value}-1-HOUR-LAST-EXTERNAL", "venue": "BINANCE"} for value in ids]
                + [{"instrument_id": ids[0], "bar_type": f"{ids[0]}-4-HOUR-LAST-EXTERNAL", "venue": "BINANCE"}],
                "venues": {"BINANCE": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "USDT_FUTURES",
                                       "leverages": {ids[0]: 3, ids[1]: 2}}},
            },
        }

    def test_a_preset_on_several_markets_offers_each_symbol_as_a_slot(self) -> None:
        choice = markets.market_choice(self.basket())
        self.assertEqual((choice["retargetable"], choice["kind"], choice["venue"]), (True, "basket", "BINANCE"))
        self.assertEqual([slot["symbol"] for slot in choice["slots"]], ["BTC", "ETH", "ADA"])
        self.assertEqual(choice["slots"][0]["bar_types"],
                         ["BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"])
        self.assertIn("SUI", choice["symbols"])

    def test_replacing_symbols_of_a_basket_rewrites_every_place_at_once(self) -> None:
        preset = self.basket()
        changed, changes = markets.retarget_basket(preset, {"BTC": "SOL", "ADA": "BTC"})  # BTC moves into ADA's slot
        strategy, backtest = changed["strategy"], changed["backtest"]
        self.assertEqual(strategy["instrument_ids"], ["SOLUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"])
        self.assertEqual(strategy["bar_types"][0], "SOLUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
        self.assertEqual((strategy["signal_instrument_id"], strategy["signal_bar_type"]),
                         ("SOLUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"))
        self.assertEqual(strategy["signal_parameters"], {"n": 20})
        self.assertEqual([market["instrument_id"] for market in backtest["markets"]],
                         ["SOLUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE"])
        self.assertEqual(backtest["markets"][3]["bar_type"], "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL")
        self.assertEqual(backtest["venues"]["BINANCE"]["leverages"], {"SOLUSDT-PERP.BINANCE": 3, "ETHUSDT-PERP.BINANCE": 2})
        self.assertEqual([(item["action"], item["symbol"]) for item in changes], [
            ("update", {"from": "BTC", "to": "SOL"}), ("unchanged", {"from": "ETH", "to": "ETH"}),
            ("update", {"from": "ADA", "to": "BTC"})])
        self.assertEqual(preset, self.basket())  # the input is not modified
        self.assertEqual(markets.retarget_basket(preset, {})[0], preset)
        # The result is again a basket of distinct markets the page can change.
        self.assertEqual([slot["symbol"] for slot in markets.market_choice(changed)["slots"]], ["SOL", "ETH", "BTC"])

    def test_basket_replacements_that_cannot_be_made_say_why(self) -> None:
        for replacements, reason in (({"BTC": "ETH"}, "symbol_duplicate"), ({"BTC": "PEPE"}, "symbol_unsupported"),
                                     ({"SOL": "XRP"}, "symbol_unsupported")):
            with self.subTest(replacements=replacements), self.assertRaises(markets.MarketChangeError) as raised:
                markets.retarget_basket(self.basket(), replacements)
            self.assertEqual(raised.exception.reason, reason)
        unloaded = self.basket()
        unloaded["strategy"]["hedge_instrument_id"] = "XRPUSDT-PERP.BINANCE"   # named, but no market loads it
        self.assertEqual(markets.market_choice(unloaded)["reason"], "markets_complex")
        variants = self.basket()
        variants["backtest"]["venue_variants"] = {"OKX": {"markets": []}}   # a variant trading other symbols
        self.assertFalse(markets.market_choice(variants)["retargetable"])

    def test_venue_variants_of_a_basket_follow_or_are_removed(self) -> None:
        preset = self.basket()
        okx = {coin: f"{coin}-USDT-SWAP.OKX" for coin in ("BTC", "ETH", "ADA")}
        preset["backtest"]["venue_variants"] = {"OKX": {
            "strategy": {"instrument_ids": list(okx.values()), "signal_instrument_id": okx["BTC"]},
            "markets": [{"instrument_id": value, "bar_type": f"{value}-1-HOUR-LAST-EXTERNAL", "venue": "OKX"} for value in okx.values()]}}
        self.assertEqual(markets.market_choice(preset)["variant_venues"], ["OKX"])
        changed, changes = markets.retarget_basket(preset, {"ADA": "SOL"})   # OKX offers SOL: the variant follows
        variant = changed["backtest"]["venue_variants"]["OKX"]
        self.assertEqual(variant["strategy"]["instrument_ids"][2], "SOL-USDT-SWAP.OKX")
        self.assertEqual(variant["markets"][2]["bar_type"], "SOL-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(changes[-1], {"venue": "OKX", "action": "update"})
        removed, changes = markets.retarget_basket(preset, {"ADA": "SUI"})   # OKX does not offer SUI here
        self.assertNotIn("venue_variants", removed["backtest"])
        self.assertEqual(changes[-1], {"venue": "OKX", "action": "remove"})
        self.assertEqual(markets.retarget_basket(preset, {})[1][-1], {"venue": "OKX", "action": "unchanged"})

    def test_one_market_named_in_lists_is_a_basket_symbols_can_be_added_to_and_removed_from(self) -> None:
        preset = listed_preset()
        choice = markets.market_choice(preset)
        self.assertEqual((choice["kind"], [slot["symbol"] for slot in choice["slots"]], choice["resizable"], choice["resize_reason"]),
                         ("basket", ["SUI"], True, None))
        grown, changes = markets.retarget_basket(preset, {}, add=["BTC"])
        sui, btc = "SUIUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"
        self.assertEqual(grown["strategy"]["instrument_ids"], [sui, btc])
        self.assertEqual(grown["strategy"]["bar_types"], [f"{sui}-1-HOUR-LAST-EXTERNAL", f"{btc}-1-HOUR-LAST-EXTERNAL"])
        self.assertEqual(grown["backtest"]["markets"][1], {"instrument_id": btc, "bar_type": f"{btc}-1-HOUR-LAST-EXTERNAL",
                                                           "venue": "BINANCE", "data_type": "bars"})
        self.assertEqual(grown["strategy"]["bar_minutes"], 60)  # the strategy's own fields stay its own
        self.assertEqual([(item["action"], item["symbol"]) for item in changes],
                         [("unchanged", {"from": "SUI", "to": "SUI"}), ("add", {"from": None, "to": "BTC"})])
        self.assertEqual(preset, listed_preset())  # the input is not modified
        # Replaced, removed and added in one change: replacements first, then removals, then additions.
        changed, changes = markets.retarget_basket(grown, {"BTC": "ETH"}, remove=["SUI"], add=["SOL"])
        self.assertEqual(changed["strategy"]["instrument_ids"], ["ETHUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE"])
        self.assertEqual([market["instrument_id"] for market in changed["backtest"]["markets"]],
                         ["ETHUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE"])
        self.assertEqual([item["action"] for item in changes], ["drop", "update", "add"])
        for kwargs, reason in (({"remove": ["SUI"]}, "markets_empty"), ({"add": ["SUI"]}, "symbol_duplicate"),
                               ({"add": ["PEPE"]}, "symbol_unsupported"), ({"remove": ["BTC"]}, "symbol_unsupported")):
            with self.subTest(kwargs=kwargs), self.assertRaises(markets.MarketChangeError) as raised:
                markets.retarget_basket(preset, {}, **kwargs)
            self.assertEqual(raised.exception.reason, reason)
        with self.assertRaises(markets.MarketChangeError) as raised:
            markets.retarget_basket(grown, {"SUI": "ETH"}, remove=["SUI"])
        self.assertEqual(raised.exception.reason, "symbol_conflict")

    def test_baskets_naming_their_markets_elsewhere_can_only_replace(self) -> None:
        single = self.basket()   # three markets on one bar, but the signal is a single value and leverages are keyed
        single["backtest"]["markets"] = single["backtest"]["markets"][:3]
        del single["strategy"]["signal_bar_type"]
        keyed = listed_preset()
        keyed["backtest"]["venues"]["BINANCE"]["leverages"] = {"SUIUSDT-PERP.BINANCE": 2}
        unaligned = markets.retarget_basket(listed_preset(), {}, add=["BTC"])[0]
        unaligned["strategy"]["bar_types"].reverse()
        for reason, preset in (("timeframes_mixed", self.basket()), ("market_fields_single", single),
                               ("market_named_elsewhere", keyed), ("market_lists_unaligned", unaligned)):
            with self.subTest(reason=reason):
                choice = markets.market_choice(preset)
                self.assertEqual((choice["kind"], choice["resizable"], choice["resize_reason"]), ("basket", False, reason))
                with self.assertRaises(markets.MarketChangeError) as raised:
                    markets.retarget_basket(preset, {}, add=["SOL"])
                self.assertEqual(raised.exception.reason, "markets_fixed")
        self.assertEqual(markets.retarget_basket(self.basket(), {"ADA": "SOL"})[0]["strategy"]["instrument_ids"][2],
                         "SOLUSDT-PERP.BINANCE")   # replacing stays as it was

    def test_venue_variants_follow_added_and_removed_symbols_or_are_removed(self) -> None:
        preset = markets.retarget_basket(listed_preset(), {}, add=["BTC"])[0]
        okx = ["SUI-USDT-SWAP.OKX", "BTC-USDT-SWAP.OKX"]
        preset["backtest"]["venue_variants"] = {"OKX": {
            "venues": {"OKX": {"starting_balance": 1000, "base_currency": "USDT", "account_type": "MARGIN"}},
            "strategy": {"instrument_ids": okx, "bar_types": [f"{value}-1-HOUR-LAST-EXTERNAL" for value in okx]},
            "markets": [{"instrument_id": value, "bar_type": f"{value}-1-HOUR-LAST-EXTERNAL", "venue": "OKX", "data_type": "bars"}
                        for value in okx]}}
        self.assertTrue(markets.market_choice(preset)["resizable"])
        grown, changes = markets.retarget_basket(preset, {}, add=["SOL"])   # OKX offers SOL: the variant follows
        variant = grown["backtest"]["venue_variants"]["OKX"]
        self.assertEqual(variant["strategy"]["instrument_ids"], [*okx, "SOL-USDT-SWAP.OKX"])
        self.assertEqual(variant["markets"][2]["bar_type"], "SOL-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL")
        self.assertEqual(changes[-1], {"venue": "OKX", "action": "update"})
        shrunk = markets.retarget_basket(preset, {}, remove=["BTC"])[0]["backtest"]["venue_variants"]["OKX"]
        self.assertEqual((shrunk["strategy"]["bar_types"], [market["instrument_id"] for market in shrunk["markets"]]),
                         (["SUI-USDT-SWAP.OKX-1-HOUR-LAST-EXTERNAL"], ["SUI-USDT-SWAP.OKX"]))
        removed, changes = markets.retarget_basket(preset, {}, add=["ADA"])   # OKX does not offer ADA here
        self.assertNotIn("venue_variants", removed["backtest"])
        self.assertEqual(changes[-1], {"venue": "OKX", "action": "remove"})
        # A variant whose bars come from the benchmark's lists is not in step with its own markets.
        del preset["backtest"]["venue_variants"]["OKX"]["strategy"]["bar_types"]
        self.assertEqual(markets.market_choice(preset)["resize_reason"], "market_lists_unaligned")

    def test_other_presets_on_the_same_symbols_follow_a_resize(self) -> None:
        eth = json.loads(json.dumps(listed_preset()).replace("SUI", "ETH"))
        changed, entries = markets.retarget_followers(listed_preset(), {"same": listed_preset(), "eth": eth, "broken": None},
                                                      add=["BTC"])
        self.assertEqual(changed["same"]["strategy"]["instrument_ids"], ["SUIUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"])
        self.assertEqual([(entry["preset"], entry["action"], entry["reason"]) for entry in entries],
                         [("broken", "keep", "preset_invalid"), ("eth", "keep", "other_symbol"), ("same", "update", None)])

    def test_presets_whose_market_cannot_be_chosen_say_why(self) -> None:
        two = json.loads(json.dumps(PRESET))
        two["backtest"]["markets"].append({"instrument_id": "ETHUSDT-PERP.BINANCE", "venue": "BINANCE",
                                           "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"})
        mismatched = json.loads(json.dumps(PRESET))
        mismatched["strategy"]["instrument_id"] = "ETHUSDT-PERP.BINANCE"
        leader = json.loads(json.dumps(PRESET))
        leader["strategy"]["leader_instrument_id"] = "BTCUSDT-PERP.BINANCE"
        equities = json.loads(json.dumps(PRESET).replace("BTCUSDT-PERP.BINANCE", "SPY:ARCA.ALPACA").replace("BINANCE", "ALPACA"))
        for preset, reason in ((mismatched, "markets_inconsistent"), (leader, "markets_complex"),
                               (equities, "venue_unsupported"), ({"strategy": {}}, "preset_invalid")):
            with self.subTest(reason=reason):
                self.assertEqual(markets.market_choice(preset)["reason"], reason)
                with self.assertRaises(markets.MarketChangeError):
                    markets.retarget(preset, "ETH", "1-HOUR")
        # Several markets of one venue are chosen per symbol (basket), never as one symbol and timeframe.
        self.assertEqual(markets.market_choice(two)["kind"], "basket")
        with self.assertRaises(markets.MarketChangeError):
            markets.retarget(two, "ETH", "1-HOUR")
        for symbol, timeframe, reason in (("PEPE", "1-HOUR", "symbol_unsupported"), ("ETH", "7-HOUR", "timeframe_unsupported")):
            with self.assertRaises(markets.MarketChangeError) as raised:
                markets.retarget(PRESET, symbol, timeframe)
            self.assertEqual(raised.exception.reason, reason)

    def test_other_presets_on_the_same_symbol_follow_and_the_rest_stay(self) -> None:
        def preset(symbol: str, timeframe: str = "1-HOUR") -> dict:
            text = json.dumps(variant_preset()).replace("BTC", symbol).replace("1-HOUR", timeframe)
            return json.loads(text)

        others = {"minimum_balance": {**preset("BTC"), "strategy": {**preset("BTC")["strategy"], "period": 3}},
                  "demo_1m": preset("BTC", "1-MINUTE"), "tuned_eth": preset("ETH"), "broken": None,
                  "pair": {**PRESET, "strategy": {**PRESET["strategy"], "instrument_ids": ["BTCUSDT-PERP.BINANCE"]}}}
        changed, entries = markets.retarget_followers(variant_preset(), others, symbol="SOL", timeframe="4-HOUR")
        self.assertEqual([(item["preset"], item["action"], item["reason"], item["symbols"], item["remove_venues"]) for item in entries], [
            ("broken", "keep", "preset_invalid", [], []),
            ("demo_1m", "update", None, ["BTC"], ["GATEIO"]),
            ("minimum_balance", "update", None, ["BTC"], ["GATEIO"]),
            ("pair", "keep", "markets_complex", [], []),
            ("tuned_eth", "keep", "other_symbol", ["ETH"], [])])
        self.assertEqual(sorted(changed), ["demo_1m", "minimum_balance"])
        # The follower keeps what makes it its own preset: its parameters, and a timeframe of its own.
        self.assertEqual(changed["minimum_balance"]["strategy"],
                         {"instrument_id": "SOLUSDT-PERP.BINANCE", "bar_type": "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL",
                          "period": 3, "stop_loss_pct": 5.0})
        self.assertEqual(changed["demo_1m"]["backtest"]["markets"][0]["bar_type"], "SOLUSDT-PERP.BINANCE-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual(changed["demo_1m"]["backtest"]["venue_variants"]["OKX"]["strategy"]["bar_type"],
                         "SOL-USDT-SWAP.OKX-1-MINUTE-LAST-EXTERNAL")
        self.assertEqual({item["preset"]: item.get("timeframe") for item in entries if item["action"] == "update"},
                         {"demo_1m": "1-MINUTE", "minimum_balance": "4-HOUR"})
        # A timeframe-only change leaves a preset on another timeframe as it is.
        changed, entries = markets.retarget_followers(variant_preset(), {"demo_1m": preset("BTC", "1-MINUTE")},
                                                      symbol="BTC", timeframe="4-HOUR")
        self.assertEqual((changed, entries[0]["action"]), ({}, "unchanged"))
        # Several markets of one venue: a preset on the same symbols follows, one on another set stays.
        same = self.basket()
        same["strategy"]["signal_parameters"] = {"n": 5}
        other = json.loads(json.dumps(self.basket()).replace("ADA", "XRP"))
        changed, entries = markets.retarget_followers(self.basket(), {"same": same, "other": other, "single": PRESET},
                                                      replacements={"BTC": "SOL"})
        self.assertEqual([(item["preset"], item["action"], item["reason"]) for item in entries],
                         [("other", "keep", "other_symbol"), ("same", "update", None), ("single", "keep", "markets_complex")])
        self.assertEqual((changed["same"]["strategy"]["signal_instrument_id"], changed["same"]["strategy"]["signal_parameters"]),
                         ("SOLUSDT-PERP.BINANCE", {"n": 5}))


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.account = Path(temporary.name) / "accounts" / ACCOUNT
        self.strategies = self.account / "strategies"
        install_source(self.strategies)
        self.store = CustomStrategyStore(self.account, owner_id=ACCOUNT)
        self.checks: list[str] = []

    def check(self, path: Path, name: str, digest: str, presets: list[str]) -> dict:
        self.checks.append(name)
        self.presets = presets
        return passing_check(path, name, digest, presets)

    def create(self, label: str | None = "ATR 加仓", key: str | None = None) -> str:
        return self.store.create(source_slug=SLUG, source_version="1.2.0", label=label, idempotency_key=key)["custom_id"]

    def commit(self, custom_id: str, **changes) -> dict:
        options = {"change_summary": None, "parameters": None, "preset": "default", "check": self.check,
                   "validate_parameters": no_parameter_problems,
                   "inherit_configuration": inherit_workspace_configuration, "idempotency_key": None, **changes}
        return self.store.commit(custom_id, **options)

    def test_create_copies_only_package_files_rewrites_imports_and_cleans_the_manifest(self) -> None:
        custom_id = self.create()
        draft = self.store.draft_directory(custom_id)
        self.assertEqual(sorted(path.relative_to(draft).as_posix() for path in draft.rglob("*") if path.is_file()),
                         ["__init__.py", "configs/default.json", "helpers.py", "marketplace.json", "strategy.py"])
        self.assertIn("from .strategy import NettingDca", (draft / "__init__.py").read_text())
        self.assertIn("from .helpers import double", (draft / "strategy.py").read_text())
        self.assertNotIn("benchmark", json.loads((draft / "marketplace.json").read_text()))
        record = self.store.load(custom_id)
        self.assertEqual((record["current_revision"], record["revisions"], record["owner_id"]), (0, [], ACCOUNT))
        self.assertEqual(record["root"], {"slug": SLUG, "version": "1.2.0", "names": {"en": "Netting DCA", "zh-CN": "净额 DCA"}})
        self.assertEqual(record["source"], {"kind": "marketplace", "slug": SLUG, "version": "1.2.0"})
        self.assertEqual(self.store.draft_status(record)["state"], "new")
        # The source package is untouched.
        self.assertIn("from strategies.netting_dca.strategy", (self.strategies / NAME / "__init__.py").read_text())

    def test_commit_makes_an_immutable_installed_revision_and_the_next_one(self) -> None:
        custom_id = self.create()
        first = self.commit(custom_id, parameters={"period": 20})
        self.assertTrue(first["committed"])
        revision = first["revision"]
        self.assertEqual((revision["revision"], revision["slug"], revision["version"]), (1, f"custom-{custom_id}-r1", "0.0.1"))
        self.assertEqual(revision["changes"]["parameters"], [{"name": "period", "from": 14, "to": 20}])
        self.assertEqual(revision["changes"]["files"], ["configs/default.json"])
        self.assertEqual(revision["change_summary"], "period 14→20")
        directory = self.strategies / f"custom_{custom_id}_r1"
        self.assertEqual(json.loads((directory / ".marketplace.json").read_text()),
                         {"source": "custom", "slug": f"custom-{custom_id}-r1", "version": "0.0.1"})
        from algorover.packages.installed import installed_package_digest

        self.assertEqual(installed_package_digest(self.strategies, revision["slug"], "0.0.1"), revision["package_digest"])
        self.assertEqual(json.loads((directory / "configs" / "default.json").read_text())["strategy"]["period"], 20)
        record = self.store.load(custom_id)
        self.assertEqual(self.store.draft_status(record)["state"], "clean")
        self.assertEqual(self.commit(custom_id), {"committed": False, "unchanged": True, "revision": 1})
        self.assertEqual(self.commit(custom_id, parameters={"period": 20})["unchanged"], True)

        before = {path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
        self.store.draft_write(custom_id, "strategy.py",
                               (self.store.draft_directory(custom_id) / "strategy.py").read_text() + "\n# tighter stop\n")
        self.assertEqual(self.store.draft_status(self.store.load(custom_id))["changed_files"], ["strategy.py"])
        second = self.commit(custom_id, parameters={"stop_loss_pct": 3.0}, change_summary="止损 5%→3%")
        self.assertEqual((second["revision"]["revision"], second["revision"]["change_summary"]), (2, "止损 5%→3%"))
        self.assertEqual(second["revision"]["changes"]["files"], ["configs/default.json", "strategy.py"])
        after = {path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(self.store.load(custom_id)["current_revision"], 2)
        self.assertEqual(self.checks, [f"custom_{custom_id}_r1", f"custom_{custom_id}_r2"])

    def test_only_the_default_and_changed_presets_are_checked(self) -> None:
        broken = json.loads(json.dumps(PRESET))
        broken["strategy"]["no_such_field"] = 1
        (self.strategies / NAME / "configs" / "research.json").write_text(json.dumps(broken))
        custom_id = self.create()
        self.assertTrue(self.commit(custom_id)["committed"])
        self.assertEqual(self.presets, ["default"])
        self.store.draft_write(custom_id, "configs/research.json", json.dumps(PRESET))
        self.commit(custom_id)
        self.assertEqual(self.presets, ["default", "research"])

    def test_market_requirements_are_dropped_only_when_the_markets_change(self) -> None:
        manifest = json.loads((self.strategies / NAME / "marketplace.json").read_text())
        manifest["market_requirements"] = {"family": "pair", "base": "BTC", "quote": "USDT"}
        (self.strategies / NAME / "marketplace.json").write_text(json.dumps(manifest))
        custom_id = self.create()
        first = self.commit(custom_id, parameters={"period": 20})
        self.assertEqual(first["notices"], [])
        revision = self.strategies / f"custom_{custom_id}_r1"
        self.assertIn("market_requirements", json.loads((revision / "marketplace.json").read_text()))
        preset = json.loads(json.dumps(PRESET))
        preset["strategy"].update(instrument_id="ETHUSDT-PERP.BINANCE", bar_type="ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
        preset["backtest"]["markets"] = [{"instrument_id": "ETHUSDT-PERP.BINANCE", "venue": "BINANCE",
                                          "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}]
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        second = self.commit(custom_id)
        self.assertEqual([item["kind"] for item in second["notices"]], ["market_requirements_removed"])
        revision = self.strategies / f"custom_{custom_id}_r2"
        self.assertNotIn("market_requirements", json.loads((revision / "marketplace.json").read_text()))

    def test_manifest_markets_follow_the_default_preset(self) -> None:
        custom_id = self.create()
        self.commit(custom_id, parameters={"period": 20})
        markets = json.loads((self.strategies / f"custom_{custom_id}_r1" / "marketplace.json").read_text())["markets"]
        self.assertEqual(markets, {"assets": ["BTC"], "quote_assets": ["USDT"], "venues": ["BINANCE"],
                                   "data_types": ["bars"], "timeframes": ["1-hour"], "market_count": 1})
        preset = json.loads(json.dumps(PRESET))
        preset["strategy"].update(instrument_id="ETHUSDT-PERP.BINANCE", bar_type="ETHUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL")
        preset["backtest"]["markets"] = [{"instrument_id": "ETHUSDT-PERP.BINANCE", "venue": "BINANCE", "data_type": "bars",
                                          "bar_type": "ETHUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL"}]
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        self.commit(custom_id)
        markets = json.loads((self.strategies / f"custom_{custom_id}_r2" / "marketplace.json").read_text())["markets"]
        self.assertEqual((markets["assets"], markets["timeframes"]), (["ETH"], ["15-minute"]))
        # A default preset whose markets cannot be read leaves no markets rather than the source's.
        del preset["backtest"]["markets"][0]["data_type"]
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        self.commit(custom_id)
        self.assertNotIn("markets", json.loads((self.strategies / f"custom_{custom_id}_r3" / "marketplace.json").read_text()))

    def test_commit_reports_problems_without_creating_a_revision(self) -> None:
        custom_id = self.create()
        self.store.draft_write(custom_id, "configs/default.json", '{\n  "strategy": {\n    "period": 14,\n  }\n}\n')
        problems = self.commit(custom_id)["problems"]
        self.assertEqual((problems[0]["kind"], problems[0]["file"], problems[0]["line"]), ("json_invalid", "configs/default.json", 4))
        self.store.draft_reset(custom_id, None)
        self.assertEqual(self.commit(custom_id, parameters={"no_such": 1})["problems"][0]["kind"], "parameter_unknown")
        self.store.draft_write(custom_id, "helpers.py", "import strategies.netting_dca.strategy as s\n")
        self.assertEqual(self.commit(custom_id)["problems"][0]["kind"], "import_rewrite")
        self.store.draft_reset(custom_id, None)
        failing = self.commit(custom_id, check=lambda path, name, digest, presets: {
            "problems": [{"kind": "load_error", "file": "strategy.py", "line": 3}], "descriptor": None})
        self.assertEqual(failing, {"committed": False, "problems": [{"kind": "load_error", "file": "strategy.py", "line": 3}]})
        typed = self.commit(custom_id, validate_parameters=lambda path, descriptor, presets: [{"kind": "parameter_type"}])
        self.assertEqual(typed["problems"], [{"kind": "parameter_type"}])
        self.assertEqual(self.store.load(custom_id)["revisions"], [])
        self.assertEqual(sorted(path.name for path in self.strategies.iterdir()), ["__init__.py", NAME])

    def test_changing_the_market_is_planned_confirmed_and_written_into_the_draft(self) -> None:
        (self.strategies / NAME / "configs" / "default.json").write_text(json.dumps(variant_preset()))
        custom_id = self.create()
        self.assertTrue(self.commit(custom_id)["committed"])
        path = self.store.draft_directory(custom_id) / "configs" / "default.json"
        before = path.read_bytes()
        market = {"preset": "default", "symbol": "SOL", "timeframe": "4-HOUR"}
        planned = self.store.draft_market(custom_id, **market, apply=False, remove_venues=None, expected_sha256=None)
        plan = planned["plan"]
        self.assertEqual((planned["applied"], plan["remove_venues"], path.read_bytes()), (False, ["GATEIO"], before))
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, **market, apply=True, remove_venues=[], expected_sha256=plan["preset_sha256"])
        self.assertEqual((raised.exception.code, path.read_bytes()), ("custom_market_confirmation_required", before))
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, **market, apply=True, remove_venues=["GATEIO"], expected_sha256="0" * 64)
        self.assertEqual(raised.exception.code, "custom_draft_changed")
        applied = self.store.draft_market(custom_id, **market, apply=True, remove_venues=["GATEIO"],
                                          expected_sha256=plan["preset_sha256"])
        self.assertEqual((applied["applied"], applied["draft"]["state"], applied["draft"]["changed_files"]),
                         (True, "modified", ["configs/default.json"]))
        draft = json.loads(path.read_text())
        self.assertEqual(list(draft["backtest"]["venue_variants"]), ["OKX"])
        self.assertEqual(draft["backtest"]["markets"][0]["bar_type"], "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL")
        second = self.commit(custom_id)
        self.assertEqual(second["revision"]["changes"]["parameters"], [
            {"name": "bar_type", "from": "BTCUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL", "to": "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"},
            {"name": "instrument_id", "from": "BTCUSDT-PERP.BINANCE", "to": "SOLUSDT-PERP.BINANCE"}])
        self.assertEqual(self.presets, ["default"])
        # The earlier revision and the source keep trading BTC on all three venues.
        for directory in (self.strategies / f"custom_{custom_id}_r1", self.strategies / NAME):
            self.assertEqual(json.loads((directory / "configs" / "default.json").read_text()), variant_preset())
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, preset="default", symbol="PEPE", timeframe="1-HOUR", apply=False,
                                    remove_venues=None, expected_sha256=None)
        self.assertEqual(raised.exception.code, "custom_market_unsupported")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, preset="research", symbol="BTC", timeframe="1-HOUR", apply=False,
                                    remove_venues=None, expected_sha256=None)
        self.assertEqual(raised.exception.code, "custom_market_unsupported")

    def test_changing_the_market_moves_every_preset_that_trades_it(self) -> None:
        """The package's other presets are configurations the panel deploys: one left on the old
        symbol traded BTC after the user had chosen another market (QA 2026-11-16)."""
        configs = self.strategies / NAME / "configs"
        (configs / "default.json").write_text(json.dumps(variant_preset()))
        balance = variant_preset()
        balance["strategy"]["period"] = 3
        (configs / "minimum_balance.json").write_text(json.dumps(balance))
        eth = json.loads(json.dumps(PRESET).replace("BTC", "ETH"))
        (configs / "tuned_eth.json").write_text(json.dumps(eth))
        custom_id = self.create()
        draft = self.store.draft_directory(custom_id) / "configs"
        market = {"preset": "default", "symbol": "SOL", "timeframe": "4-HOUR"}
        plan = self.store.draft_market(custom_id, **market, apply=False, remove_venues=None, expected_sha256=None)["plan"]
        self.assertEqual([(item["preset"], item["action"], item["reason"]) for item in plan["presets"]],
                         [("minimum_balance", "update", None), ("tuned_eth", "keep", "other_symbol")])
        self.assertEqual(plan["remove_venues"], ["GATEIO"])
        # A preset edited after the plan was shown refuses the apply, whichever preset it is.
        (draft / "minimum_balance.json").write_text(json.dumps(balance, indent=1))
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, **market, apply=True, remove_venues=["GATEIO"], expected_sha256=plan["preset_sha256"])
        self.assertEqual(raised.exception.code, "custom_draft_changed")
        plan = self.store.draft_market(custom_id, **market, apply=False, remove_venues=None, expected_sha256=None)["plan"]
        self.store.draft_market(custom_id, **market, apply=True, remove_venues=["GATEIO"], expected_sha256=plan["preset_sha256"])
        moved = json.loads((draft / "minimum_balance.json").read_text())
        self.assertEqual((moved["strategy"]["instrument_id"], moved["strategy"]["period"], list(moved["backtest"]["venue_variants"])),
                         ("SOLUSDT-PERP.BINANCE", 3, ["OKX"]))
        self.assertEqual(moved["backtest"]["markets"][0]["bar_type"], "SOLUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL")
        self.assertEqual(json.loads((draft / "tuned_eth.json").read_text()), eth)
        # Every rewritten preset is checked when the revision is saved; the untouched one is not.
        self.assertTrue(self.commit(custom_id)["committed"])
        self.assertEqual(self.presets, ["default", "minimum_balance"])
        # Naming another preset moves the same set: the default follows it.
        back = {"preset": "minimum_balance", "symbol": "BTC", "timeframe": "4-HOUR"}
        plan = self.store.draft_market(custom_id, **back, apply=False, remove_venues=None, expected_sha256=None)["plan"]
        self.assertEqual([(item["preset"], item["action"]) for item in plan["presets"]], [("default", "update"), ("tuned_eth", "keep")])

    def test_symbols_of_a_basket_are_replaced_through_the_same_plan_and_apply(self) -> None:
        basket = MarketTests("basket").basket()
        (self.strategies / NAME / "configs" / "default.json").write_text(json.dumps(basket))
        custom_id = self.create()
        path = self.store.draft_directory(custom_id) / "configs" / "default.json"
        before = path.read_bytes()
        arguments = {"preset": "default", "symbol": None, "timeframe": None, "remove_venues": None, "replacements": {"ETH": "SUI"}}
        planned = self.store.draft_market(custom_id, **arguments, apply=False, expected_sha256=None)
        plan = planned["plan"]
        self.assertEqual((planned["applied"], plan["kind"], plan["replacements"], plan["remove_venues"], path.read_bytes()),
                         (False, "basket", {"ETH": "SUI"}, [], before))
        self.assertEqual([item["action"] for item in plan["changes"]], ["unchanged", "update", "unchanged"])
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, **arguments, apply=True, expected_sha256="0" * 64)
        self.assertEqual(raised.exception.code, "custom_draft_changed")
        applied = self.store.draft_market(custom_id, **arguments, apply=True, expected_sha256=plan["preset_sha256"])
        self.assertTrue(applied["applied"])
        draft = json.loads(path.read_text())
        self.assertEqual(draft["strategy"]["instrument_ids"][1], "SUIUSDT-PERP.BINANCE")
        self.assertEqual(draft["backtest"]["markets"][1]["bar_type"], "SUIUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_market(custom_id, **{**arguments, "replacements": {"BTC": "SUI"}}, apply=False, expected_sha256=None)
        self.assertEqual(raised.exception.code, "custom_market_unsupported")

    def test_replacing_into_a_removed_slot_keeps_the_replacement_in_the_draft(self) -> None:
        from algorover_backtest_core.preset_schema import resolve_preset

        preset = listed_preset()
        for venue, ids in (
            ("BINANCE", ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE"]),
            ("OKX", ["ETH-USDT-SWAP.OKX", "BTC-USDT-SWAP.OKX"]),
        ):
            bars = [f"{instrument}-1-HOUR-LAST-EXTERNAL" for instrument in ids]
            strategy = {"instrument_ids": ids, "bar_types": bars}
            rows = [{"instrument_id": instrument, "bar_type": bar, "venue": venue}
                    for instrument, bar in zip(ids, bars)]
            if venue == "BINANCE":
                preset["strategy"].update(strategy)
                preset["backtest"]["markets"] = rows
            else:
                # OKX's slot order differs from the base, so deletion must use the variant's own original positions.
                preset["backtest"]["venue_variants"] = {
                    venue: {"strategy": strategy, "markets": rows, "venues": {venue: {}}},
                }
        custom_id = self.create()
        path = self.store.draft_directory(custom_id) / "configs" / "default.json"
        for additions in ([], ["SOL"]):
            with self.subTest(additions=additions):
                self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
                before = path.read_bytes()
                arguments = {"preset": "default", "symbol": None, "timeframe": None, "replacements": {"BTC": "ETH"},
                             "remove_symbols": ["ETH"], "add_symbols": additions, "remove_venues": []}
                preview = self.store.draft_market(custom_id, **arguments, apply=False, expected_sha256=None)
                plan = preview["plan"]
                self.assertFalse(preview["applied"])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual([(row["action"], row["symbol"]) for row in plan["changes"] if "symbol" in row],
                                 [("update", {"from": "BTC", "to": "ETH"}), ("drop", {"from": "ETH", "to": None})]
                                 + [("add", {"from": None, "to": symbol}) for symbol in additions])
                self.assertEqual(plan["changes"][-1], {"venue": "OKX", "action": "update"})
                self.assertEqual(plan["remove_venues"], [])
                applied = self.store.draft_market(custom_id, **arguments, apply=True, expected_sha256=plan["preset_sha256"])
                self.assertTrue(applied["applied"])
                self.assertEqual(applied["plan"], plan)
                draft = json.loads(path.read_text())
                for venue in ("BINANCE", "OKX"):
                    resolved = resolve_preset(draft, venue)
                    ids = [markets.instrument_id(venue, symbol) for symbol in ["ETH", *additions]]
                    bars = [f"{instrument}-1-HOUR-LAST-EXTERNAL" for instrument in ids]
                    self.assertEqual(resolved["strategy"]["instrument_ids"], ids)
                    self.assertEqual(resolved["strategy"]["bar_types"], bars)
                    self.assertEqual([(row["instrument_id"], row["bar_type"]) for row in resolved["backtest"]["markets"]],
                                     list(zip(ids, bars)))

    def test_draft_paths_and_sizes_are_bounded(self) -> None:
        custom_id = self.create()
        for path in ("../x.py", "/abs.py", "notes.txt", "runs/a.py", "configs/a/b.json", ".marketplace.json", "a\\b.py"):
            with self.subTest(path=path), self.assertRaises(CustomStrategyError) as raised:
                self.store.draft_write(custom_id, path, "x = 1\n")
            self.assertEqual(raised.exception.code, "custom_draft_path_invalid")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_write(custom_id, "big.py", "x" * (200 * 1024 + 1))
        self.assertEqual(raised.exception.code, "custom_draft_too_large")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_write(custom_id, "strategy.py", None)
        self.assertEqual(raised.exception.code, "custom_draft_path_invalid")
        written = self.store.draft_write(custom_id, "indicators/atr.py", "def atr():\n    return 1\n")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_write(custom_id, "indicators/atr.py", "x", expected_sha256="0" * 64)
        self.assertEqual(raised.exception.code, "custom_draft_changed")
        self.store.draft_write(custom_id, "indicators/atr.py", "x = 2\n", expected_sha256=written["sha256"])
        self.assertEqual(self.store.draft_read(custom_id, "indicators/atr.py")["content"], "x = 2\n")
        os.symlink(self.strategies / NAME / "strategy.py", self.store.draft_directory(custom_id) / "linked.py")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_files(custom_id)
        self.assertEqual(raised.exception.code, "custom_draft_path_invalid")

    def test_local_edits_and_reset(self) -> None:
        custom_id = self.create()
        self.commit(custom_id)
        draft = self.store.draft_directory(custom_id)
        (draft / "strategy.py").write_text("changed\n")
        (draft / "notes.txt").write_text("my notes\n")
        status = self.store.draft_status(self.store.load(custom_id))
        self.assertEqual((status["state"], status["changed_files"], status["ignored_files"]),
                         ("modified", ["strategy.py"], ["notes.txt"]))
        self.store.draft_reset(custom_id, None)
        self.assertEqual(self.store.draft_status(self.store.load(custom_id))["state"], "clean")
        self.assertTrue((draft / "notes.txt").exists())
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.draft_reset(custom_id, 9)
        self.assertEqual(raised.exception.code, "custom_revision_not_found")

    def test_labels_are_unique_per_source_and_fall_back_to_numbers(self) -> None:
        first = self.create("ATR 加仓")
        second = self.store.create(source_slug=SLUG, source_version="1.2.0", label="atr 加仓", idempotency_key=None)
        self.assertTrue(second["label_adjusted"])
        self.assertEqual(self.store.load(second["custom_id"])["label"], {"kind": "user", "text": "atr 加仓 2"})
        third, fourth = self.create(None), self.create("")
        self.assertEqual([self.store.load(item)["label"] for item in (third, fourth)],
                         [naming.auto_label(1), naming.auto_label(2)])
        with self.assertRaises(CustomStrategyError) as raised:
            self.create("Netting DCA 改")
        self.assertEqual((raised.exception.code, raised.exception.detail), ("custom_label_invalid", "repeats_name"))
        self.assertEqual(self.store.update_label(first, "ATR 动态加仓")["label_adjusted"], False)
        self.assertEqual(self.store.load(first)["label"]["text"], "ATR 动态加仓")
        self.store.update_label(first, None)
        self.assertEqual(self.store.load(first)["label"], naming.auto_label(3))

    def test_create_is_idempotent_by_key(self) -> None:
        first = self.store.create(source_slug=SLUG, source_version="1.2.0", label="ATR 加仓", idempotency_key="k" * 20)
        again = self.store.create(source_slug=SLUG, source_version="1.2.0", label="ATR 加仓", idempotency_key="k" * 20)
        self.assertEqual(first, again)
        self.assertEqual(len(self.store.ids()), 1)
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.create(source_slug=SLUG, source_version="1.2.0", label="other", idempotency_key="k" * 20)
        self.assertEqual(raised.exception.code, "idempotency_conflict")
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.create(source_slug=SLUG, source_version="9.9.9", label=None, idempotency_key=None)
        self.assertEqual(raised.exception.code, "custom_source_not_installed")

    def test_a_custom_revision_can_be_the_source_of_another_custom_strategy(self) -> None:
        parent = self.create("ATR 加仓")
        self.commit(parent, parameters={"period": 20})
        child = self.store.create(source_slug=f"custom-{parent}-r1", source_version="0.0.1", label="只做多",
                                  idempotency_key=None)["custom_id"]
        record = self.store.load(child)
        self.assertEqual(record["source"]["kind"], "custom")
        self.assertEqual(record["root"]["slug"], SLUG)
        self.assertEqual(self.commit(child)["revision"]["changes"]["files"], [])
        self.assertEqual(strategy_display_name(self.account, f"custom-{child}-r1", "0.0.1", {}, "zh-CN"),
                         "净额 DCA · 只做多 r1")
        self.assertEqual(strategy_display_name(self.account, SLUG, "1.2.0", MANIFEST), "Netting DCA 1.2.0")

    def test_every_language_names_a_package_and_each_revision_keeps_its_own_number(self) -> None:
        custom_id = self.create("ATR 加仓")
        self.commit(custom_id, parameters={"period": 20})
        self.commit(custom_id, parameters={"period": 30})
        first = strategy_display_names(self.strategies, naming.revision_directory(custom_id, 1))
        self.assertEqual((first["en"], first["zh-CN"]), ("Netting DCA · ATR 加仓 r1", "净额 DCA · ATR 加仓 r1"))
        self.assertEqual(set(first), set(naming.SUPPORTED_LOCALES))  # an untranslated language reads the English name
        # An older revision's run stays named by its own revision after a newer one is saved.
        self.assertEqual(strategy_display_names(self.strategies, naming.revision_directory(custom_id, 2))["zh-CN"], "净额 DCA · ATR 加仓 r2")
        self.assertEqual(strategy_display_names(self.strategies, SLUG.replace("-", "_")), {"en": "Netting DCA", "zh-CN": "净额 DCA"})
        for gone in ("custom_zzzzzz_r1", "not_installed", "../accounts", "custom_draft"):
            self.assertEqual(strategy_display_names(self.strategies, gone), {})

    def test_panel_settings_follow_each_new_revision(self) -> None:
        configurations = self.account / "strategy-configurations"
        (configurations / NAME).mkdir(parents=True)
        (configurations / NAME / "mine.json").write_text(json.dumps({"strategy": NAME, "name": "mine", "revision": 1}))
        custom_id = self.create()
        self.commit(custom_id)
        first = json.loads((configurations / f"custom_{custom_id}_r1" / "mine.json").read_text())
        self.assertEqual(first, {"strategy": f"custom_{custom_id}_r1", "name": "mine", "revision": 1})
        self.commit(custom_id, parameters={"period": 21})
        self.assertEqual(json.loads((configurations / f"custom_{custom_id}_r2" / "mine.json").read_text())["strategy"],
                         f"custom_{custom_id}_r2")

    def test_parameters_show_the_value_a_saved_configuration_uses_instead(self) -> None:
        # QA1023: a backtest or deployment takes capital, order multiplier and maximum equivalent leverage from
        # the saved execution configuration; the parameters page says so where that value differs.
        from algorover.services.custom_strategies import _parameters

        custom_id = self.create()
        self.commit(custom_id)
        name = f"custom_{custom_id}_r1"
        draft = self.store.draft_directory(custom_id) / "configs" / "default.json"
        preset = json.loads(draft.read_text())
        preset["strategy"].update(initial_capital=3100, leverage=2, max_equivalent_leverage=1.5)
        draft.write_text(json.dumps(preset))
        configurations = self.account / "strategy-configurations" / name
        configurations.mkdir(parents=True)
        (configurations / "default.json").write_text(json.dumps({
            "strategy": name, "name": "default", "revision": 1, "target_id": "BINANCE", "base_preset": "default",
            "settings": {"starting_balances": {"BINANCE": 3000}, "leverages": {"BINANCE": 2}, "max_equivalent_leverage": 1}}))
        parameters, _ = _parameters(self.store, self.store.load(custom_id), "draft")
        effective = {item["name"]: item.get("effective") for item in parameters["items"]}
        self.assertEqual(effective["initial_capital"], [{"configuration": "default", "value": 3000}])
        self.assertIsNone(effective["leverage"])  # equal to the parameter: nothing to say
        self.assertEqual(effective["max_equivalent_leverage"], [{"configuration": "default", "value": 1}])
        self.assertIsNone(effective["period"])

    def test_delete_is_refused_while_an_instance_runs_and_removes_everything(self) -> None:
        custom_id = self.create()
        self.commit(custom_id)
        self.commit(custom_id, parameters={"period": 21})
        (self.account / "strategy-configurations" / f"custom_{custom_id}_r2").mkdir(parents=True, exist_ok=True)
        locked: list[str] = []

        class Lock:
            def __init__(self, name):
                locked.append(name)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        running = {f"custom_{custom_id}_r1": [{"instance_id": "si_1"}]}
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.delete(custom_id, instances=lambda name: running.get(name, []), lock=Lock)
        self.assertEqual(raised.exception.code, "custom_strategy_in_use")
        self.assertTrue((self.strategies / f"custom_{custom_id}_r1").is_dir())
        # A stopped instance that still holds a position or orders keeps the strategy too.
        with self.assertRaises(CustomStrategyError) as raised:
            self.store.delete(custom_id, instances=lambda name: [], lock=Lock, holdings=lambda name: running.get(name, []))
        self.assertEqual(raised.exception.code, "strategy_has_exposure")
        self.assertTrue((self.strategies / f"custom_{custom_id}_r1").is_dir())
        result = self.store.delete(custom_id, instances=lambda name: [], lock=Lock)
        self.assertEqual(result, {"custom_id": custom_id, "deleted": True, "revisions": 2})
        self.assertEqual(sorted(path.name for path in self.strategies.iterdir()), ["__init__.py", NAME])
        self.assertFalse((self.account / "strategy-configurations" / f"custom_{custom_id}_r2").exists())
        self.assertEqual(self.store.ids(), [])
        self.assertEqual(locked, [f"custom_{custom_id}_r1", f"custom_{custom_id}_r2"])

    def test_an_interrupted_delete_is_finished_later(self) -> None:
        custom_id = self.create()
        self.commit(custom_id)
        self.store.directory(custom_id).replace(self.store.root / f".deleting-{custom_id}")
        self.store.finish_deletions(lambda name: open(os.devnull))
        self.assertFalse((self.strategies / f"custom_{custom_id}_r1").exists())
        self.assertEqual(list(self.store.root.glob(".deleting-*")), [])


class ParameterTypeTests(unittest.TestCase):
    def test_a_declared_type_that_contradicts_the_value_gives_way_to_the_value(self) -> None:
        self.assertEqual(_value_type("number", True), "boolean")
        self.assertEqual(_value_type("number", "1-WEEK-LAST-EXTERNAL"), "string")
        self.assertEqual(_value_type("string", [1.0, 1.2]), "array")
        self.assertEqual(_value_type("integer", 100000.0), "number")
        self.assertEqual(_value_type("number", 10), "number")
        self.assertEqual(_value_type("integer", None), "integer")
        self.assertEqual(_value_type(None, "BTCUSDT-PERP.BINANCE"), "string")

    def test_every_preset_and_venue_is_checked_field_by_field(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            (package / "configs").mkdir()
            preset = json.loads(json.dumps(PRESET))
            preset["strategy"]["period"] = 20.5
            preset["strategy"]["extra"] = 1
            preset["strategy"]["is_backtest"] = False  # the release path flag is not a strategy field
            (package / "configs" / "default.json").write_text(json.dumps(preset))
            schema = passing_check(package, "x", "d", ["default"])["descriptor"]
            schema["config_schema"]["additionalProperties"] = False
            schema["config_schema"]["required"] = ["period", "stop_loss_pct", "lookback"]
            problems = validate_parameter_types(package, schema, ["default"])
        self.assertEqual(sorted((item["kind"], item["path"]) for item in problems),
                         [("parameter_missing", "strategy.lookback"), ("parameter_type", "strategy.period"),
                          ("parameter_unknown", "strategy.extra")])
        self.assertEqual(problems[0]["preset"], "default")


class OperationTests(unittest.TestCase):
    """The ``custom_strategy.*`` operations and their effect on the other operations."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patcher = patch.dict(os.environ, {"ALGOROVER_HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.strategies = self.root / "accounts" / ACCOUNT / "strategies"
        install_source(self.strategies)
        self.inspection = FakeInspection()
        self.inspection.check_package = passing_check
        self.operations = LiveRuntimeOperations(self.root, runtime_id=RUNTIME_ID, inspection=self.inspection,
                                                jobs=StubJobs(self.root / "runtime-jobs"), account_owner=lambda: ACCOUNT)
        usage = patch("algorover.trading_usage.account_trading_snapshots", return_value=[])
        usage.start()
        self.addCleanup(usage.stop)

    def call(self, operation: str, arguments: dict):
        with bound_account(ACCOUNT):
            return self.operations.execute(operation, arguments)

    def test_chat_flow_create_commit_list_and_installed_views(self) -> None:
        created = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0", "label": "ATR 加仓",
                                                       "idempotency_key": "create-key-0000001", "locale": "zh-CN"}).output
        summary = created["custom_strategy"]
        self.assertEqual((summary["display_name"], summary["current_revision"], summary["draft"]["state"]),
                         ("净额 DCA · ATR 加仓", 0, "new"))
        custom_id = summary["custom_id"]
        listing = self.call("custom_strategy.draft.read", {"custom_id": custom_id}).output
        self.assertIn("strategy.py", [item["path"] for item in listing["files"]])
        committed = self.call("custom_strategy.revision.commit", {
            "custom_id": custom_id, "parameters": {"period": 20}, "idempotency_key": "commit-key-000001"})
        self.assertEqual((committed.effect, committed.output["committed"]), ("applied", True))
        unchanged = self.call("custom_strategy.revision.commit", {"custom_id": custom_id, "idempotency_key": "commit-key-000002"})
        self.assertEqual((unchanged.effect, unchanged.output), ("known_no_effect", {"committed": False, "unchanged": True, "revision": 1}))
        replayed = self.call("custom_strategy.revision.commit", {
            "custom_id": custom_id, "parameters": {"period": 20}, "idempotency_key": "commit-key-000001"})
        self.assertEqual(replayed.output["revision"]["revision"], 1)

        listed = self.call("custom_strategy.list", {"locale": "en"}).output
        self.assertEqual([(item["display_name"], item["current"]["slug"]) for item in listed["custom_strategies"]],
                         [("Netting DCA · ATR 加仓", f"custom-{custom_id}-r1")])
        detail = self.call("custom_strategy.get", {"custom_id": custom_id, "locale": "en"}).output["custom_strategy"]
        self.assertEqual([item["revision"] for item in detail["revisions"]], [1])
        self.assertEqual({item["name"]: item["value"] for item in detail["parameters"]["items"]}["period"], 20)

        installed = self.call("strategy.installed.list", {}).output["strategies"]
        self.assertEqual([item["slug"] for item in installed], [SLUG])
        view = {item["name"]: item for item in self.call("strategy.installed.view", {"locale": "zh-CN"}).output["strategies"]}
        revision = view[f"custom_{custom_id}_r1"]
        self.assertEqual((revision["source"], revision["display_name"], revision["custom"]),
                         ("custom", "净额 DCA · ATR 加仓 r1", {"id": custom_id, "revision": 1, "label": "ATR 加仓", "current": True}))
        self.assertEqual(revision["marketplace"], {"source": "custom", "slug": f"custom-{custom_id}-r1", "version": "0.0.1"})
        self.assertNotIn("custom", view[NAME])
        self.call("custom_strategy.revision.commit", {"custom_id": custom_id, "parameters": {"period": 21},
                                                      "idempotency_key": "commit-key-000004"})
        names = [item["name"] for item in self.call("strategy.installed.view", {}).output["strategies"]]
        self.assertEqual(sorted(names), sorted([NAME, f"custom_{custom_id}_r2"]))

        with self.assertRaises(OwnerFailure) as refused:
            self.call("strategy.uninstall", {"strategy": f"custom_{custom_id}_r1"})
        self.assertEqual(refused.exception.code, "invalid_product_input")
        resolved = self.call("strategy.configuration.resolve", {
            "strategy_slug": f"custom-{custom_id}-r1", "strategy_version": "0.0.1", "preset": "default", "overrides": {}}).output
        self.assertEqual(resolved["resolved_configuration"]["configuration"]["strategy"]["period"], 20)
        workspace = self.call("workspace.configuration.get", {"strategy": f"custom_{custom_id}_r1", "configuration": "default",
                                                              "locale": "zh-CN"}).output
        self.assertEqual(workspace["workspace"]["strategy"]["display_name"], "净额 DCA · ATR 加仓 r1")
        # A chat card does not send its language: it picks from the names of every language.
        self.assertEqual(workspace["workspace"]["strategy"]["display_names"]["en"], "Netting DCA · ATR 加仓 r1")
        self.assertEqual(workspace["workspace"]["strategy"]["display_names"]["zh-CN"], "净额 DCA · ATR 加仓 r1")

    def test_listed_assets_are_what_the_current_revision_trades(self) -> None:
        custom_id = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0", "label": "ETH",
                                                         "idempotency_key": "create-key-0000003"}).output["custom_strategy"]["custom_id"]
        preset = json.loads(json.dumps(PRESET))
        preset["strategy"].update(instrument_id="ETHUSDT-PERP.BINANCE", bar_type="ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL")
        preset["backtest"]["markets"] = [{"instrument_id": "ETHUSDT-PERP.BINANCE", "venue": "BINANCE", "data_type": "bars",
                                          "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}]
        self.call("custom_strategy.draft.write", {"custom_id": custom_id, "path": "configs/default.json",
                                                  "content": json.dumps(preset)})
        self.call("custom_strategy.revision.commit", {"custom_id": custom_id, "idempotency_key": "commit-key-000005"})
        # A revision committed before manifests followed the presets still names the source's asset.
        manifest_path = self.strategies / f"custom_{custom_id}_r1" / "marketplace.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["markets"] = {"assets": ["HYPE"], "quote_assets": ["USDT"]}
        manifest_path.write_text(json.dumps(manifest))
        listed = self.call("custom_strategy.list", {}).output["custom_strategies"]
        self.assertEqual([item["assets"] for item in listed], [["ETH"]])
        view = {item["name"]: item for item in self.call("strategy.installed.view", {}).output["strategies"]}
        self.assertEqual((view[f"custom_{custom_id}_r1"]["assets"], view[NAME]["assets"]), (["ETH"], ["BTC"]))

    def test_the_market_is_chosen_through_the_operation_and_parameters_show_the_draft(self) -> None:
        custom_id = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0",
                                                         "idempotency_key": "create-key-0000004"}).output["custom_strategy"]["custom_id"]
        self.call("custom_strategy.revision.commit", {"custom_id": custom_id, "idempotency_key": "commit-key-000006"})
        detail = self.call("custom_strategy.get", {"custom_id": custom_id}).output["custom_strategy"]
        self.assertEqual((detail["market"]["retargetable"], detail["market"]["symbol"], detail["parameters"]["source"]),
                         (True, "BTC", "revision"))
        arguments = {"custom_id": custom_id, "symbol": "ETH", "timeframe": "15-MINUTE"}
        planned = self.call("custom_strategy.draft.market", arguments)
        self.assertEqual((planned.effect, planned.output["applied"]), ("known_no_effect", False))
        applied = self.call("custom_strategy.draft.market", {**arguments, "apply": True, "remove_venues": [],
                                                              "expected_sha256": planned.output["plan"]["preset_sha256"]})
        self.assertEqual((applied.effect, applied.output["applied"]), ("applied", True))
        detail = self.call("custom_strategy.get", {"custom_id": custom_id}).output["custom_strategy"]
        values = {item["name"]: item["value"] for item in detail["parameters"]["items"]}
        self.assertEqual((values["instrument_id"], values["bar_type"], detail["parameters"]["source"]),
                         ("ETHUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL", "draft"))
        self.assertEqual((detail["market"]["symbol"], detail["market"]["timeframe"]), ("ETH", "15-MINUTE"))
        with self.assertRaises(OwnerFailure) as raised:
            self.call("custom_strategy.draft.market", {**arguments, "symbol": "PEPE"})
        self.assertEqual(raised.exception.code, "custom_market_unsupported")
        # A preset being edited by hand into invalid JSON still opens; it just offers no market choice.
        self.call("custom_strategy.draft.write", {"custom_id": custom_id, "path": "configs/default.json", "content": "{"})
        detail = self.call("custom_strategy.get", {"custom_id": custom_id}).output["custom_strategy"]
        self.assertEqual((detail["market"]["reason"], detail["parameters"]["items"]), ("preset_invalid", []))

    def test_symbols_are_added_to_a_basket_through_the_operation(self) -> None:
        custom_id = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0",
                                                         "idempotency_key": "create-key-0000005"}).output["custom_strategy"]["custom_id"]
        self.call("custom_strategy.draft.write", {"custom_id": custom_id, "path": "configs/default.json",
                                                  "content": json.dumps(listed_preset())})
        market = self.call("custom_strategy.get", {"custom_id": custom_id}).output["custom_strategy"]["market"]
        self.assertEqual((market["kind"], market["resizable"]), ("basket", True))
        arguments = {"custom_id": custom_id, "add_symbols": ["BTC"]}
        plan = self.call("custom_strategy.draft.market", arguments).output["plan"]
        self.assertEqual((plan["kind"], plan["replacements"], plan["add_symbols"], plan["remove_symbols"], plan["remove_venues"]),
                         ("basket", {}, ["BTC"], [], []))
        applied = self.call("custom_strategy.draft.market", {**arguments, "apply": True, "remove_venues": [],
                                                              "expected_sha256": plan["preset_sha256"]})
        self.assertEqual((applied.effect, applied.output["applied"]), ("applied", True))
        detail = self.call("custom_strategy.get", {"custom_id": custom_id}).output["custom_strategy"]
        values = {item["name"]: item["value"] for item in detail["parameters"]["items"]}
        self.assertEqual(values["instrument_ids"], ["SUIUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"])
        self.assertEqual([slot["symbol"] for slot in detail["market"]["slots"]], ["SUI", "BTC"])
        for bad in ({"add_symbols": ["ETH", "ETH"]}, {"replacements": []}, {"add_symbols": []}, {"remove_symbols": [1]}):
            with self.subTest(bad=bad), self.assertRaises(OwnerFailure) as raised:
                self.call("custom_strategy.draft.market", {"custom_id": custom_id, **bad})
            self.assertEqual(raised.exception.code, "invalid_product_input")
        with self.assertRaises(OwnerFailure) as raised:
            self.call("custom_strategy.draft.market", {"custom_id": custom_id, "remove_symbols": ["SUI", "BTC"]})
        self.assertEqual(raised.exception.code, "custom_market_unsupported")

    def test_failures_have_custom_codes(self) -> None:
        cases = [
            ("custom_strategy.get", {"custom_id": "zzzzzz"}, "custom_strategy_not_found"),
            ("custom_strategy.get", {"custom_id": "../etc"}, "custom_strategy_not_found"),
            ("custom_strategy.create", {"source_slug": "missing", "source_version": "1.0.0", "idempotency_key": "k" * 20},
             "custom_source_not_installed"),
            ("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0", "label": "Custom",
                                        "idempotency_key": "l" * 20}, "custom_label_invalid"),
        ]
        for operation, arguments, code in cases:
            with self.subTest(operation=operation, code=code), self.assertRaises(OwnerFailure) as raised:
                self.call(operation, arguments)
            self.assertEqual(raised.exception.code, code)

    def test_delete_refuses_while_the_trading_service_cannot_be_asked(self) -> None:
        from algorover.trading_usage import StrategyUsageUnknown

        created = self.call("custom_strategy.create", {"source_slug": SLUG, "source_version": "1.2.0",
                                                       "idempotency_key": "create-key-0000003"}).output
        custom_id = created["custom_strategy"]["custom_id"]
        self.call("custom_strategy.revision.commit", {"custom_id": custom_id, "idempotency_key": "commit-key-000003"})
        with patch("algorover.trading_usage.strategy_instances", side_effect=StrategyUsageUnknown("x")):
            with self.assertRaises(OwnerFailure) as raised:
                self.call("custom_strategy.delete", {"custom_id": custom_id})
        self.assertEqual(raised.exception.code, "trading_service_unavailable")
        with patch("algorover.trading_usage.strategy_instances", return_value=[]):
            self.assertTrue(self.call("custom_strategy.delete", {"custom_id": custom_id}).output["deleted"])

    def test_events_name_custom_strategies_only_as_custom(self) -> None:
        event = {"event": "backtest_started", "payload": {"strategy_slug": "custom_k7m2q9_r3", "strategy_version": "0.0.3",
                                                          "mode": "backtest"}}
        self.assertEqual(without_custom_identity(event)["payload"], {"mode": "backtest", "strategy_slug": "custom"})
        ordinary = {"event": "backtest_started", "payload": {"strategy_slug": SLUG, "strategy_version": "1.2.0"}}
        self.assertEqual(without_custom_identity(ordinary), ordinary)

    def test_marketplace_names_in_the_custom_namespace_cannot_be_installed(self) -> None:
        from algorover.packages.repository import preflight_install

        with self.assertRaisesRegex(ValueError, "custom-"):
            preflight_install("custom-k7m2q9-r1", "1.0.0", require_unused=trading_usage.require_strategy_unused)


class RealPackageCheckTests(unittest.TestCase):
    """The package check in its own process (imports NautilusTrader and the copied code)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patcher = patch.dict(os.environ, {"ALGOROVER_HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account = self.root / "accounts" / ACCOUNT
        install_source(self.account / "strategies")
        self.store = CustomStrategyStore(self.account, owner_id=ACCOUNT)
        self.inspection = Inspection(self.root, RUNTIME_ID, wait_seconds=60)

    def commit(self, custom_id: str, **changes) -> dict:
        with bound_account(ACCOUNT):
            return self.store.commit(custom_id, change_summary=None, parameters=changes.get("parameters"), preset="default",
                                     check=self.inspection.check_package, validate_parameters=validate_parameter_types,
                                     inherit_configuration=inherit_workspace_configuration, idempotency_key=None)

    def test_large_history_and_legacy_migration_preserve_revision_packages(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        preset = json.loads((self.store.draft_directory(custom_id) / "configs/default.json").read_text())
        preset["strategy"]["note"] = ""
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        entries = []
        for number in range(11):
            result = self.commit(custom_id, parameters={"note": str(number) * 55_000})
            self.assertTrue(result["committed"])
            entries.append(result["revision"])
        path = self.store.directory(custom_id) / "strategy.json"
        self.assertLess(path.stat().st_size, 1024 * 1024)
        legacy = self.store.load(custom_id)
        legacy["schema"] = "algorover-custom-strategy-v1"
        legacy["revisions"] = entries
        payload = json.dumps(legacy).encode()
        self.assertGreater(len(payload), 1024 * 1024)
        saved = path.read_bytes()
        with self.assertRaises(CustomStrategyError) as failure:
            self.store._save(legacy)
        self.assertEqual(failure.exception.code, "custom_strategy_limit")
        self.assertEqual(path.read_bytes(), saved)
        path.write_bytes(payload)
        before = {entry["revision"]: (self.store.revision_directory(custom_id, entry["revision"]) / "revision.json").read_bytes()
                  for entry in entries}
        self.assertEqual(self.store.load(custom_id)["current_revision"], 11)
        self.assertEqual(path.read_bytes(), payload)
        self.store.update_label(custom_id, None)
        migrated = self.store.load(custom_id)
        self.assertEqual(migrated["current_revision"], 11)
        self.assertLess(path.stat().st_size, 1024 * 1024)
        for entry, indexed in zip(entries, migrated["revisions"]):
            self.assertEqual(self.store.revision_changes(custom_id, indexed), entry["changes"])
            self.assertEqual((self.store.revision_directory(custom_id, entry["revision"]) / "revision.json").read_bytes(),
                             before[entry["revision"]])
        self.assertEqual(self.store.load(custom_id), migrated)
        self.assertTrue(self.commit(custom_id, parameters={"note": "done"})["committed"])

    def test_interrupted_migration_keeps_the_original_record_and_can_retry(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        entry = self.commit(custom_id)["revision"]
        path = self.store.directory(custom_id) / "strategy.json"
        legacy = self.store.load(custom_id)
        legacy.update(schema="algorover-custom-strategy-v1", revisions=[entry])
        original = json.dumps(legacy).encode()
        path.write_bytes(original)
        revision = self.store.revision_directory(custom_id, 1) / "revision.json"
        metadata = revision.read_bytes()
        revision.write_text("{")
        with self.assertRaises(CustomStrategyError) as failure:
            self.store.update_label(custom_id, None)
        self.assertEqual(failure.exception.code, "custom_strategy_corrupt")
        self.assertEqual(path.read_bytes(), original)
        revision.write_bytes(metadata)
        self.store.update_label(custom_id, None)
        migrated = self.store.load(custom_id)
        self.assertNotIn("changes", migrated["revisions"][0])
        self.assertEqual(self.store.revision_changes(custom_id, migrated["revisions"][0]), entry["changes"])
        self.store.update_label(custom_id, "Recovered")
        self.assertEqual(self.store.load(custom_id)["label"]["text"], "Recovered")

    def test_missing_revision_history_is_reported_without_losing_legacy_history(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        entry = self.commit(custom_id)["revision"]
        record = self.store.load(custom_id)
        directory = self.store.revision_directory(custom_id, 1)
        hidden = directory.with_name(".removed-revision")
        directory.replace(hidden)
        self.assertIsNone(self.store.revision_changes(custom_id, record["revisions"][0]))
        record.update(schema="algorover-custom-strategy-v1", revisions=[entry])
        (self.store.directory(custom_id) / "strategy.json").write_text(json.dumps(record))
        self.store.update_label(custom_id, None)
        migrated = self.store.load(custom_id)
        self.assertEqual(self.store.revision_changes(custom_id, migrated["revisions"][0]), entry["changes"])

    def test_legacy_display_read_does_not_acquire_the_account_write_lock(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from algorover.custom_strategies.display_names import revision_display_name
        from algorover.platform.file_lock import FileLock

        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        entry = self.commit(custom_id)["revision"]
        legacy = self.store.load(custom_id)
        legacy.update(schema="algorover-custom-strategy-v1", revisions=[entry])
        path = self.store.directory(custom_id) / "strategy.json"
        original = json.dumps(legacy).encode()
        path.write_bytes(original)

        def read_name() -> str | None:
            with FileLock(str(self.account / "strategy-read.lock")):
                return revision_display_name(self.account, naming.revision_directory(custom_id, 1))

        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.store.locked():
                self.assertIn("r1", executor.submit(read_name).result(timeout=5))
        self.assertEqual(path.read_bytes(), original)

    def test_record_read_errors_distinguish_absence_size_and_invalid_json(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        path = self.store.directory(custom_id) / "strategy.json"
        with path.open("wb") as handle:
            handle.truncate(64 * 1024 * 1024 + 1)
        with self.assertRaises(CustomStrategyError) as failure:
            self.store.load(custom_id)
        self.assertEqual(failure.exception.code, "custom_strategy_corrupt")
        path.write_text("{")
        with self.assertRaises(CustomStrategyError) as failure:
            self.store.load(custom_id)
        self.assertEqual(failure.exception.code, "custom_strategy_corrupt")
        path.unlink()
        with self.assertRaises(CustomStrategyError) as failure:
            self.store.load(custom_id)
        self.assertEqual(failure.exception.code, "custom_strategy_not_found")

    def test_market_fields_are_checked_where_they_are_and_never_as_a_raw_parse_error(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        # The screenshot: another instrument, and the instrument id typed as the bar type.
        problems = self.commit(custom_id, parameters={"instrument_id": "ETHUSDT-PERP.BINANCE",
                                                      "bar_type": "ETHUSDT-PERP.BINANCE"})["problems"]
        self.assertEqual([(item["kind"], item["path"]) for item in problems],
                         [("market_mismatch", "strategy.instrument_id"), ("bar_type_invalid", "strategy.bar_type")])
        self.assertEqual(problems[1]["missing"], ["step", "aggregation", "price_type", "source"])
        self.assertNotIn("parameter_value", [item["kind"] for item in problems])
        # A timeframe the backtest data does not have used to be saved and run on the old bars.
        problems = self.commit(custom_id, parameters={"bar_type": "BTCUSDT-PERP.BINANCE-4-HOUR-LAST-EXTERNAL"})["problems"]
        self.assertEqual([(item["kind"], item["path"]) for item in problems], [("market_mismatch", "strategy.bar_type")])
        self.assertEqual(self.store.load(custom_id)["revisions"], [])
        plan = self.store.draft_market(custom_id, preset="default", symbol="ETH", timeframe="4-HOUR", apply=False,
                                       remove_venues=None, expected_sha256=None)["plan"]
        self.store.draft_market(custom_id, preset="default", symbol="ETH", timeframe="4-HOUR", apply=True,
                                remove_venues=[], expected_sha256=plan["preset_sha256"])
        committed = self.commit(custom_id)
        self.assertTrue(committed.get("committed"), committed)

    def test_values_only_the_strategy_itself_rejects_stop_the_save(self) -> None:
        """EP-554: the config class took two instruments or a timeframe the strategy does not trade,
        its own ``__init__`` did not; the revision saved and failed only when it first ran."""
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        code = STRATEGY.replace("        self.width = double(config.period)",
                                "        if config.period > 20:\n"
                                "            raise ValueError('period must be at most 20')\n"
                                "        self.width = double(config.period)")
        self.store.draft_write(custom_id, "strategy.py", code)
        rejected = self.commit(custom_id, parameters={"period": 25})
        self.assertFalse(rejected.get("committed"), rejected)
        self.assertEqual([(item["kind"], item["preset"], item["venue"], item["exception"], item["message"])
                          for item in rejected["problems"]],
                         [("parameter_value", "default", "BINANCE", "ValueError", "period must be at most 20")])
        self.assertEqual(self.store.load(custom_id)["revisions"], [])
        committed = self.commit(custom_id, parameters={"period": 15})
        self.assertTrue(committed.get("committed"), committed)

    def test_a_symbol_added_to_a_strategy_that_trades_one_is_refused_when_saving(self) -> None:
        """EP-554 end to end: the basket picker adds BTC to a one-instrument strategy and the save says why not."""
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        self.store.draft_write(custom_id, "strategy.py", LISTED_STRATEGY)
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(listed_preset()))
        first = self.commit(custom_id)
        self.assertTrue(first.get("committed"), first)
        change = {"preset": "default", "symbol": None, "timeframe": None, "add_symbols": ["BTC"]}
        plan = self.store.draft_market(custom_id, **change, apply=False, remove_venues=None, expected_sha256=None)["plan"]
        self.store.draft_market(custom_id, **change, apply=True, remove_venues=[], expected_sha256=plan["preset_sha256"])
        rejected = self.commit(custom_id)
        self.assertFalse(rejected.get("committed"), rejected)
        self.assertEqual([(item["kind"], item["exception"], item["message"]) for item in rejected["problems"]],
                         [("parameter_value", "ValueError", "One instrument required")])
        self.assertEqual([item["revision"] for item in self.store.load(custom_id)["revisions"]], [1])

    def test_lists_and_backtest_markets_must_name_the_same_markets(self) -> None:
        """Typed into the parameter lists, a market reached the strategy only: one added there was already
        refused, one taken out or named twice saved a revision whose strategy, backtest data and
        deployment legs disagreed."""
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        self.store.draft_write(custom_id, "strategy.py", LISTED_STRATEGY.replace("!= 1", "< 1"))
        ids = ["SUIUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE"]
        bars = [f"{value}-1-HOUR-LAST-EXTERNAL" for value in ids]
        preset = listed_preset()
        preset["strategy"].update(instrument_ids=ids, bar_types=bars)
        preset["backtest"]["markets"] = [{"instrument_id": value, "bar_type": bar, "venue": "BINANCE", "data_type": "bars"}
                                         for value, bar in zip(ids, bars)]
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        self.assertTrue(self.commit(custom_id).get("committed"))

        removed = self.commit(custom_id, parameters={"instrument_ids": ids[:1], "bar_types": bars[:1]})
        self.assertFalse(removed.get("committed"), removed)
        self.assertEqual([(item["kind"], item["preset"], item["venue"], item["path"], item["values"], item["provided"])
                          for item in removed["problems"]],
                         [("market_unused", "default", "BINANCE", "backtest.markets", ids[1:], ids[:1])])
        repeated = self.commit(custom_id, parameters={"instrument_ids": [*ids, ids[0]], "bar_types": [*bars, bars[0]]})
        self.assertEqual([(item["kind"], item["path"], item["values"]) for item in repeated["problems"]],
                         [("market_duplicate", "strategy.instrument_ids", ids[:1])])
        self.assertEqual([item["revision"] for item in self.store.load(custom_id)["revisions"]], [1])

        # The picker takes the market out of every place, and that revision saves.
        change = {"preset": "default", "symbol": None, "timeframe": None, "remove_symbols": ["BTC"]}
        plan = self.store.draft_market(custom_id, **change, apply=False, remove_venues=None, expected_sha256=None)["plan"]
        self.store.draft_market(custom_id, **change, apply=True, remove_venues=[], expected_sha256=plan["preset_sha256"])
        saved = self.commit(custom_id)
        self.assertTrue(saved.get("committed"), saved)

    def test_a_single_field_strategy_may_load_markets_it_does_not_name(self) -> None:
        """Only list-named markets are held to ``backtest.markets``: a strategy on one instrument that
        reads a second market's data without a parameter for it keeps saving."""
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        preset = json.loads((self.store.draft_directory(custom_id) / "configs/default.json").read_text())
        extra = "ETHUSDT-PERP.BINANCE"
        preset["backtest"]["markets"].append({"instrument_id": extra, "bar_type": f"{extra}-1-HOUR-LAST-EXTERNAL",
                                              "venue": "BINANCE", "data_type": "bars"})
        self.store.draft_write(custom_id, "configs/default.json", json.dumps(preset))
        saved = self.commit(custom_id)
        self.assertTrue(saved.get("committed"), saved)

    def test_a_package_that_exports_its_classes_lazily_loads(self) -> None:
        """Published test strategies export through a module ``__getattr__`` that imports on first use."""
        (self.account / "strategies" / NAME / "__init__.py").write_text(
            '__all__ = ["NettingDca", "NettingDcaConfig"]\n\n\n'
            'def __getattr__(name):\n'
            '    if name in __all__:\n'
            '        from . import strategy\n'
            '        return getattr(strategy, name)\n'
            '    raise AttributeError(name)\n\n\n'
            'def __dir__():\n'
            '    return sorted(set(globals()) | set(__all__))\n')
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        committed = self.commit(custom_id)
        self.assertTrue(committed.get("committed"), committed)

    def test_a_copy_with_absolute_self_imports_loads_and_problems_name_file_and_line(self) -> None:
        custom_id = self.store.create(source_slug=SLUG, source_version="1.2.0", label=None, idempotency_key=None)["custom_id"]
        committed = self.commit(custom_id, parameters={"period": 21})
        self.assertTrue(committed.get("committed"), committed)
        revision = self.account / "strategies" / f"custom_{custom_id}_r1"
        descriptor = json.loads(next((revision / ".descriptor").glob("*.json")).read_text())
        self.assertEqual((descriptor["strategy"], descriptor["strategy_path"], descriptor["package_digest"]),
                         (revision.name, f"strategies.{revision.name}.strategy:NettingDca",
                          committed["revision"]["package_digest"]))
        # The committed revision is described without another inspection.
        with bound_account(ACCOUNT):
            self.assertEqual(self.inspection.strategy(self.account / "strategies", revision.name)["config_path"],
                             f"strategies.{revision.name}.strategy:NettingDcaConfig")

        draft = self.store.draft_directory(custom_id)
        source = (draft / "strategy.py").read_text()
        (draft / "strategy.py").write_text(source + "\nvalue = undefined_name\n")
        problems = self.commit(custom_id)["problems"]
        self.assertEqual((problems[0]["kind"], problems[0]["exception"], problems[0]["file"]),
                         ("load_error", "NameError", "strategy.py"))
        self.assertEqual(problems[0]["line"], len(source.splitlines()) + 2)
        (draft / "strategy.py").write_text(source)
        typed = self.commit(custom_id, parameters={"period": "fast"})["problems"]
        self.assertEqual([(item["kind"], item.get("path")) for item in typed][:1], [("parameter_type", "strategy.period")])
        self.assertEqual(self.store.load(custom_id)["current_revision"], 1)


if __name__ == "__main__":
    unittest.main()
