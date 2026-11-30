from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_windows_platform


class BuildWindowsPlatformTests(unittest.TestCase):
    delivery = type(
        "Delivery",
        (),
        {
            "current_target_id": staticmethod(lambda: "windows-amd64-cp312"),
            "product_version": staticmethod(lambda product: "1.3.0"),
            "resolve_local_backtest_core_wheel": staticmethod(
                lambda: (Path(r"C:\wheel.whl"), "sha256:" + "a" * 64, "git:" + "b" * 40)
            ),
        },
    )

    def _run(self, arguments: list[str]):
        with (
            patch.object(build_windows_platform.os, "name", "nt"),
            patch.object(build_windows_platform, "_load_build_delivery", return_value=self.delivery),
            patch.object(build_windows_platform, "default_managed_python", return_value=None),
            patch.object(build_windows_platform, "dashboard_node_modules", return_value=Path("missing")),
            patch.object(build_windows_platform.subprocess, "run") as run,
        ):
            self.assertEqual(build_windows_platform.main(arguments), 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["cwd"], build_windows_platform.ROOT)
        return run.call_args.args[0]

    def test_output_keeps_product_and_target_children(self) -> None:
        self.assertEqual(
            build_windows_platform.platform_artifact_output(Path(r"C:\ep"), "windows-amd64-cp312"),
            Path(r"C:\ep") / "live" / "windows-amd64-cp312",
        )

    def test_forwards_output_to_the_live_platform_build(self) -> None:
        command = self._run(["--output", r"C:\ep", "--no-reuse-dashboard-deps"])
        self.assertEqual(command[2:5], ["platform", "live", "windows-amd64-cp312"])
        self.assertEqual(Path(command[command.index("--output") + 1]), Path(r"C:\ep") / "live" / "windows-amd64-cp312")

    def test_omitting_output_keeps_the_canonical_platform_destination(self) -> None:
        self.assertNotIn("--output", self._run(["--no-reuse-dashboard-deps"]))

    def test_product_selection_is_not_accepted(self) -> None:
        with patch.object(build_windows_platform.os, "name", "nt"), self.assertRaises(SystemExit):
            build_windows_platform.main(["--product", "research"])


if __name__ == "__main__":
    unittest.main()
