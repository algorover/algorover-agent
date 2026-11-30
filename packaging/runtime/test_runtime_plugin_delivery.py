from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlsplit

import ci_stage_runtime


ROOT = Path(__file__).resolve().parents[2]


class RuntimePluginDeliveryTests(unittest.TestCase):
    def test_upload_namespace_matches_the_plugin_template(self) -> None:
        config = json.loads((ROOT / "packaging/delivery-config.json").read_text(encoding="utf-8"))
        production = config["environments"]["production"]
        self.assertEqual(production["r2"], {"remote": "r2file", "bucket": "edge-file", "prefix": "algorover"})
        self.assertEqual(urlsplit(production["base_url"]).path, "/algorover")
        self.assertEqual(sorted(config["products"]), ["live"])
        delivery = json.loads((ROOT / "plugins/algorover-live/delivery.json").read_text(encoding="utf-8"))
        self.assertEqual(delivery["channel_url"], f"{production['base_url']}/live/channels/production.json")

    def test_runtime_embedded_plugin_uses_the_production_namespace_and_version(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "plugin"
            version = ci_stage_runtime.product_version("live")
            ci_stage_runtime.stage_runtime_plugin(destination, "live", version)
            delivery = json.loads((destination / "delivery.json").read_text(encoding="utf-8"))
            self.assertEqual(urlsplit(delivery["channel_url"]).path, "/algorover/live/channels/production.json")
            self.assertEqual(delivery["environment"], "production")
            self.assertEqual(delivery["product_version"], version)
            # The embedded template binds nothing; the Host stages it for its own Runtime.
            self.assertEqual(delivery["runtime_bindings"], [])
            self.assertEqual(delivery["product"], "live")
            self.assertEqual(delivery["marketplace_origin"], "https://api.algorover.ai")
            for host in ("codex", "claude"):
                manifest = json.loads((destination / f".{host}-plugin/plugin.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["version"], version)
            self.assertIn(f'const BOOTSTRAP_PRODUCT_VERSION = "{version}";', (destination / "bootstrap.mjs").read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, "unknown AlgoRover product"):
                ci_stage_runtime.stage_runtime_plugin(Path(temporary) / "retired", "research", version)


if __name__ == "__main__":
    unittest.main()
