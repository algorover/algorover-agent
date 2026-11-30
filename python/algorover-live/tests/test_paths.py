from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.platform import paths


class StateRootTests(unittest.TestCase):
    def test_windows_default_uses_the_stable_user_profile(self) -> None:
        home = Path("C:/Users/example")
        environment = {
            "APPDATA": "C:/Users/example/AppData/Local/Packages/OpenAI.Codex/LocalCache/Roaming",
        }
        with (
            patch.object(paths, "os", SimpleNamespace(name="nt", environ=environment)),
            patch.object(paths.Path, "home", return_value=home),
        ):
            self.assertEqual(paths.state_root(), home / ".algorover")

    def test_explicit_home_still_wins_on_windows(self) -> None:
        configured = "D:/AlgoRoverState"
        environment = {"ALGOROVER_HOME": configured, "APPDATA": "C:/redirected"}
        with patch.object(paths, "os", SimpleNamespace(name="nt", environ=environment)):
            self.assertEqual(paths.state_root(), Path(configured))

    def test_posix_default_is_unchanged(self) -> None:
        home = Path("/Users/example")
        with (
            patch.object(paths, "os", SimpleNamespace(name="posix", environ={})),
            patch.object(paths.Path, "home", return_value=home),
        ):
            self.assertEqual(paths.state_root(), home / ".algorover")



if __name__ == "__main__":
    unittest.main()
