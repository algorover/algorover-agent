import importlib.util
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "runtime" / "prepare_nautilus_runtime_assets.py"


def load_module():
    spec = importlib.util.spec_from_file_location("prepare_nautilus_runtime_assets", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PrepareRuntimeAssetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_module()

    def write_wheel(self, root: Path, filename: str, version: str = "1.228.0") -> None:
        with zipfile.ZipFile(root / filename, "w") as archive:
            archive.writestr(f"nautilus_trader-{version}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: nautilus-trader\nVersion: {version}\n")
            archive.writestr(f"nautilus_trader-{version}.dist-info/WHEEL", "Wheel-Version: 1.0\n")

    def test_build_validates_and_marks_supported_cp312_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-win_amd64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp314-cp314-manylinux_2_43_x86_64.whl")
            manifest, sums = self.mod.build(root)
            self.assertEqual(manifest["version"], "1.228.0")
            self.assertEqual(sum(1 for row in manifest["wheels"] if row["live"]), 3)
            self.assertEqual(len(sums.splitlines()), 4)

    def test_build_marks_optional_intel_target_live_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-win_amd64.whl")
            manifest, _sums = self.mod.build(root)
            intel = next(row for row in manifest["wheels"] if row["arch"] == "x86_64")
            self.assertTrue(intel["live"])

    def test_build_rejects_missing_live_target_and_metadata_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl")
            with self.assertRaisesRegex(ValueError, "missing required Live"):
                self.mod.build(root)
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-win_amd64.whl", version="1.227.0")
            with self.assertRaisesRegex(ValueError, "disagree"):
                self.mod.build(root)

    def test_main_writes_platform_independent_lf_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            versions_root = Path(temporary) / "vendor" / "wheels" / "nautilus_trader"
            root = versions_root / "1.228.0"
            root.mkdir(parents=True)
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl")
            self.write_wheel(root, "nautilus_trader-1.228.0-cp312-cp312-win_amd64.whl")

            fake_script = Path(temporary) / "scripts" / "runtime" / "prepare_nautilus_runtime_assets.py"
            fake_script.parent.mkdir(parents=True)
            with patch.object(self.mod, "__file__", str(fake_script)):
                self.assertEqual(self.mod.main([]), 0)

            self.assertNotIn(b"\r\n", (root / "SHA256SUMS").read_bytes())
            self.assertNotIn(b"\r\n", (root / "manifest.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
