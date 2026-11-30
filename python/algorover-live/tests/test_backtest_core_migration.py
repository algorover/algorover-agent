from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
import tomllib
import unittest
from unittest.mock import patch

import algorover.strategies.presets as product_presets
import algorover_backtest_core.preset_schema as core_schema
import algorover_backtest_core.presets as core_presets


class BacktestCoreMigrationTests(unittest.TestCase):
    @property
    def root(self) -> Path:
        return Path(__file__).resolve().parents[3]

    def test_product_consumers_do_not_import_legacy_backtest_namespace(self) -> None:
        source_roots = (self.root / "python/algorover-live/src",)
        for path in (path for root in source_roots for path in root.rglob("*.py")):
            with self.subTest(path=path.relative_to(self.root)):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                imports: list[str] = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        imports.append(node.module)
                    elif isinstance(node, ast.Import):
                        imports.extend(alias.name for alias in node.names)
                self.assertFalse(
                    any(name.startswith("algorover_core.backtest") for name in imports),
                    path.relative_to(self.root),
                )

    def test_product_preset_schema_functions_are_core_objects(self) -> None:
        for name in (
            "preset_strategy_values",
            "preset_backtest_values",
            "preset_markets",
            "preset_venues",
            "public_adapter_options",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(product_presets, name), getattr(core_schema, name))
        for name in (
            "benchmark_venue",
            "preset_venue_options",
            "resolve_strategy_parameters",
            "validate_venue_variants",
        ):
            with self.subTest(name=name):
                self.assertIs(getattr(product_presets, name), getattr(core_presets, name))

    def test_product_resolve_preset_is_the_derivation_seam_over_the_core_function(self) -> None:
        from algorover.venues import derivation

        self.assertIs(product_presets.resolve_preset, derivation.resolve_preset)
        market = {"venue": "BINANCE", "instrument_id": "ETHUSDT-PERP.BINANCE", "data_type": "bars",
                  "bar_type": "ETHUSDT-PERP.BINANCE-1-HOUR-LAST-EXTERNAL"}
        declared = {"strategy": {"instrument_id": market["instrument_id"], "bar_type": market["bar_type"]},
                    "backtest": {"markets": [market], "venues": {"BINANCE": {"starting_balance": 1}}}}
        self.assertEqual(derivation.resolve_preset(declared, "BINANCE"), core_presets.resolve_preset(declared, "BINANCE"))
        self.assertEqual(derivation.resolve_preset(declared, None), core_presets.resolve_preset(declared, None))

    def test_product_preset_wrappers_inject_root_and_preserve_core_results(self) -> None:
        strategy = SimpleNamespace(name="alpha", config_cls=object)
        root = Path("/isolated/strategies")
        cases = (
            ("preset_names", (strategy,), (root, strategy), ["default"]),
            ("load_preset", (strategy, "demo"), (root, strategy, "demo"), ("demo", {"x": 1})),
        )
        with patch.object(product_presets, "strategies_root", return_value=root):
            for name, arguments, expected_arguments, result in cases:
                with self.subTest(name=name), patch.object(
                    product_presets.core_presets,
                    name,
                    return_value=result,
                ) as core_function:
                    self.assertEqual(getattr(product_presets, name)(*arguments), result)
                    core_function.assert_called_once_with(*expected_arguments)

    def test_product_preset_wrappers_do_not_translate_core_errors(self) -> None:
        strategy = SimpleNamespace(name="alpha", config_cls=object)
        error = ValueError("core owns this error")
        with (
            patch.object(product_presets, "strategies_root", return_value=Path("/isolated/strategies")),
            patch.object(product_presets.core_presets, "load_preset", side_effect=error),
        ):
            with self.assertRaises(ValueError) as raised:
                product_presets.load_preset(strategy, None)
        self.assertIs(raised.exception, error)

    def test_nautilus_free_preset_reader_matches_the_core_implementation(self) -> None:
        import json
        import tempfile

        from algorover.strategies import preset_files
        from algorover_backtest_core import presets as core_presets

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configs = root / "alpha" / "configs"
            configs.mkdir(parents=True)
            (configs / "default.json").write_text(json.dumps({"strategy": {"x": 1}}))
            (configs / "fast.json").write_text(json.dumps({"strategy": {"x": 2}}))
            (configs / "broken.json").write_text("[1]")
            (root / "bare" / "configs").mkdir(parents=True)
            (root / "bare" / "configs" / "only.json").write_text("{}")
            for name, preset in (("alpha", None), ("alpha", "fast"), ("bare", None), ("missing", None)):
                with self.subTest(name=name, preset=preset):
                    strategy = SimpleNamespace(name=name)
                    self.assertEqual(preset_files.preset_names(root, name), core_presets.preset_names(root, strategy))
                    self.assertEqual(preset_files.load_preset(root, name, preset),
                                     core_presets.load_preset(root, strategy, preset))
            for preset, error in (("absent", FileNotFoundError), ("broken", TypeError)):
                with self.subTest(preset=preset):
                    with self.assertRaises(error):
                        core_presets.load_preset(root, SimpleNamespace(name="alpha"), preset)
                    with self.assertRaises(error):
                        preset_files.load_preset(root, "alpha", preset)

    def test_product_dependencies_use_external_core_with_correct_extra(self) -> None:
        live = tomllib.loads(
            (self.root / "python/algorover-live/pyproject.toml").read_text(encoding="utf-8")
        )["project"]["dependencies"]
        shared = tomllib.loads(
            (self.root / "python/algorover-core/pyproject.toml").read_text(encoding="utf-8")
        )["project"]["dependencies"]
        self.assertIn("algorover-backtest-core[reporting]==0.1.0", live)
        expected_nautilus = (
            self.root / "vendor/nautilus_trader/VERSION"
        ).read_text(encoding="utf-8").strip()
        self.assertIn(f"nautilus_trader=={expected_nautilus}", live)
        self.assertNotIn(f"nautilus-trader=={expected_nautilus}", live)
        self.assertIn("algorover-backtest-core==0.1.0", shared)
        self.assertNotIn("algorover-backtest-core[reporting]==0.1.0", shared)


if __name__ == "__main__":
    unittest.main()
