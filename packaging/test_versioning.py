from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from packaging.versioning import product_version, render_bootstrap, semver_key, stage_plugin, stage_python_project


ROOT = Path(__file__).resolve().parents[1]


class VersioningTests(unittest.TestCase):
    def test_standalone_installer_persists_lifecycle_without_outer_module_imports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bootstrap = render_bootstrap(ROOT / "apps/algorover-bootstrap/bootstrap.mjs", root / "bootstrap.mjs", product_version("live"))
            result = subprocess.run([
                "node", str(bootstrap), "update", "--product", "live", "--environment", "local",
                "--runtime-home", str(root / "home"), "--live-state-root", str(root / "live"),
                "--channel-url", "http://127.0.0.1:1/live/channels/local.json",
                "--expected-product-version", product_version("live"), "--expected-runtime-id", "sha256:" + "a" * 64,
            ], capture_output=True, text=True, timeout=15, env={**os.environ, "ALGOROVER_LIVE_DASHBOARD_PORT": "19797"})
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("undefined", result.stderr)
            self.assertNotIn("bootstrap_internal_failure", result.stderr)
            journal = json.loads((root / "home/runtime/lifecycle.json").read_text())
            self.assertEqual(journal["phase"], "repair_required")
            self.assertEqual(journal["interrupted_phase"], "prepare")

    def test_rendered_installer_is_standalone_and_unknown_entry_does_not_create_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bootstrap = render_bootstrap(ROOT / "apps/algorover-bootstrap/bootstrap.mjs", root / "bootstrap.mjs", product_version("live"))
            self.assertNotIn('from "./lifecycle.mjs"', bootstrap.read_text())
            self.assertNotIn('from "./processes.mjs"', bootstrap.read_text())
            self.assertNotIn('from "./services.mjs"', bootstrap.read_text())
            # Declarations lose ``export``; the launcher's shell ``export`` lines must survive.
            self.assertIn("`export ${key}=", bootstrap.read_text())
            checked = subprocess.run(["node", "--check", str(bootstrap)], capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            retired = subprocess.run(["node", str(bootstrap), "rollback", "--product", "live", "--runtime-home", str(root / "home")], capture_output=True, text=True)
            self.assertEqual(retired.returncode, 1)
            self.assertIn("AlgoRover bootstrap: usage", retired.stderr)
            self.assertFalse((root / "home").exists())

    def test_production_delivery_uses_algorover_api_origin(self) -> None:
        config = json.loads((ROOT / "packaging/delivery-config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["environments"]["production"]["marketplace_origin"], "https://api.algorover.ai")

    def test_product_versions_are_injected_without_mutating_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            version = product_version("live")
            live = stage_python_project(ROOT / "python/algorover-live", root / "live", version)
            self.assertEqual((live / "src/algorover/VERSION").read_text().strip(), version)
            self.assertEqual((ROOT / "python/algorover-live/src/algorover/VERSION").read_text().strip(), "0.0.0")
            plugin = stage_plugin(
                ROOT / "plugins/algorover-live", root / "plugin", version=version,
                product="live", channel_url="http://127.0.0.1:8765/live/channels/local.json",
                marketplace_origin="http://127.0.0.1:18080",
                environment="local", plugin_name="algorover-local", mcp_server="algorover-live-local",
                mcp_environment={
                    "ALGOROVER_ENV": "local", "ALGOROVER_PLUGIN_STATE_ROOT": str(root / "runtime/plugins"),
                    "ALGOROVER_LIVE_STATE_ROOT": str(root / "state/live"),
                    "ALGOROVER_LIVE_DASHBOARD_PORT": "19797",
                    "ALGOROVER_MARKETPLACE_ORIGIN": "http://127.0.0.1:18080",
                }, display_suffix=" (Local)",
            )
            self.assertEqual(json.loads((plugin / ".codex-plugin/plugin.json").read_text())["version"], version)
            self.assertEqual(json.loads((plugin / "delivery.json").read_text())["product_version"], version)
            self.assertEqual(json.loads((plugin / "delivery.json").read_text())["product"], "live")
            self.assertEqual(json.loads((plugin / "delivery.json").read_text())["environment"], "local")
            self.assertEqual(json.loads((plugin / ".codex-plugin/plugin.json").read_text())["name"], "algorover-local")
            # Verify the single file actually delivered: the module bindings of the new recovery functions must all be inlined, and the file must load and run.
            staged_bootstrap = plugin / "bootstrap.mjs"
            checked = subprocess.run(["node", "--check", str(staged_bootstrap)], capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("function managedTradingProcesses(", staged_bootstrap.read_text())
            script = """
const bootstrap = await import(process.env.TEST_BOOTSTRAP_URL);
for (const name of ['managedTradingRecovery', 'serviceCommand', 'resumeTradingAfterUpgrade']) {
  if (typeof bootstrap[name] !== 'function') throw new Error(`missing ${name}`);
}
const home = process.env.TEST_RUNTIME_HOME;
const result = await bootstrap.serviceCommand({ action: 'status', kind: 'tradingd', home, product: 'live', environmentName: 'local' });
if (result.service.registered !== false || result.service.tradingd !== null) throw new Error('unexpected service status');
const ready = await bootstrap.resumeTradingAfterUpgrade(home, async () => ({result:'not_held'}));
if (ready !== 'not_held') throw new Error('readiness binding differs');
"""
            loaded = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True,
                                    env={**os.environ, "TEST_BOOTSTRAP_URL": staged_bootstrap.as_uri(),
                                         "TEST_RUNTIME_HOME": str(root / "home"), "ALGOROVER_SERVICE_MODE": "detached"})
            self.assertEqual(loaded.returncode, 0, loaded.stderr)
            bootstrap = render_bootstrap(ROOT / "apps/algorover-bootstrap/bootstrap.mjs", root / "bootstrap.mjs", version)
            self.assertIn(f'const BOOTSTRAP_PRODUCT_VERSION = "{version}";', bootstrap.read_text())
            self.assertIn("__ALGOROVER_PRODUCT_VERSION__", (ROOT / "apps/algorover-bootstrap/bootstrap.mjs").read_text())

    def test_plugin_binds_one_runtime_release_per_platform_in_platform_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            bindings = [
                {"os": "macos", "arch": "arm64", "release_version": "1.0.5", "runtime_id": "sha256:" + "1" * 64},
                {"os": "linux", "arch": "amd64", "release_version": "1.0.6", "runtime_id": "sha256:" + "2" * 64},
            ]
            plugin = stage_plugin(
                ROOT / "plugins/algorover-live", Path(temporary) / "plugin", product="live", version="1.0.6",
                channel_url="https://example.test/live/channels/production.json", marketplace_origin="https://example.test",
                runtime_bindings=bindings,
            )
            delivery = json.loads((plugin / "delivery.json").read_text())
            self.assertEqual(delivery["schema"], "algorover-delivery-v1")
            self.assertEqual(delivery["product_version"], "1.0.6")
            self.assertEqual(delivery["runtime_bindings"], [bindings[1], bindings[0]])
            self.assertNotIn("expected_runtime_ids", delivery)

    def test_semver_key_orders_numerically_and_rejects_other_forms(self) -> None:
        self.assertLess(semver_key("1.0.9"), semver_key("1.0.10"))
        self.assertLess(semver_key("0.9.99"), semver_key("1.0.0"))
        for invalid in ("1.0", "1.0.0-rc.1", "01.0.0", "1.0.0+build"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                semver_key(invalid)

    def test_live_is_the_only_version_authority(self) -> None:
        self.assertRegex(product_version("live"), r"^\d+\.\d+\.\d+$")
        self.assertEqual(sorted(path.parent.name for path in (ROOT / "packaging").glob("*/VERSION")), ["live"])
        with self.assertRaisesRegex(ValueError, "unknown AlgoRover product"):
            product_version("research")


if __name__ == "__main__":
    unittest.main()
