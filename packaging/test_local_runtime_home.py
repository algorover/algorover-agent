from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_runtime_home import local_runtime_home


class LocalRuntimeHomeTests(unittest.TestCase):
    delivery = Path("/repo/.local/algorover-delivery/live")

    def test_windows_uses_short_per_user_root(self) -> None:
        with patch("local_runtime_home.os.name", "nt"), patch("local_runtime_home.Path.home", return_value=Path(r"C:\Users\developer")), patch.dict("local_runtime_home.os.environ", {}, clear=True):
            self.assertEqual(local_runtime_home("live", self.delivery), Path(r"C:\Users\developer\.algorover-live"))

    def test_posix_keeps_delivery_local_root_and_ignores_override(self) -> None:
        with patch("local_runtime_home.os.name", "posix"), patch.dict("local_runtime_home.os.environ", {"ALGOROVER_LIVE_RUNTIME_HOME": "/tmp/elsewhere"}), patch("local_runtime_home.Path.home", side_effect=AssertionError("home must not be consulted")):
            self.assertEqual(local_runtime_home("live", self.delivery), self.delivery / ".installed-runtime")

    def test_windows_override_wins_before_the_short_default(self) -> None:
        override = Path(__file__).resolve().parent
        with patch("local_runtime_home.os.name", "nt"), patch.dict("local_runtime_home.os.environ", {"ALGOROVER_LIVE_RUNTIME_HOME": str(override)}), patch("local_runtime_home.Path.home", side_effect=AssertionError("default must not be consulted")):
            self.assertEqual(local_runtime_home("live", self.delivery), override)
        with patch("local_runtime_home.os.name", "nt"), patch.dict("local_runtime_home.os.environ", {"ALGOROVER_OTHER_RUNTIME_HOME": str(override)}, clear=True), patch("local_runtime_home.Path.home", return_value=Path(r"C:\Users\developer")):
            self.assertEqual(local_runtime_home("live", self.delivery), Path(r"C:\Users\developer\.algorover-live"))

    def test_unknown_product_rejected(self) -> None:
        for product in ("other", "research"):
            with self.assertRaises(ValueError):
                local_runtime_home(product, self.delivery)


if __name__ == "__main__":
    unittest.main()
