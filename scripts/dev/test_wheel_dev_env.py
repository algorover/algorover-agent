from __future__ import annotations

import tomllib
import tempfile
import unittest
from pathlib import Path
from pathlib import PurePosixPath
from pathlib import PureWindowsPath
from unittest.mock import patch

from scripts.dev import wheel_dev_env as target


class WheelDevEnvTests(unittest.TestCase):
    def test_windows_keeps_repo_venv_and_runtime_test(self) -> None:
        root = Path("D:/work/example-repo")
        with patch.object(target, "_invoke_wslpath", return_value=None):
            self.assertEqual(target.test_venv(root, platform="win32"), root / ".venv")
            self.assertEqual(
                target.runtime_test_venv(root, platform="win32"),
                root / ".runtime-test" / ".venv",
            )
            self.assertIsNone(target.cargo_target_dir(root, platform="win32"))
            self.assertIsNone(target.isolated_home(root, platform="win32"))
            self.assertEqual(target.expected_python("win32"), (3, 12))
            self.assertFalse(target.shared_windows_worktree(root, platform="win32"))

    def test_wsl_path_is_derived_from_windows_absolute_path(self) -> None:
        windows = Path(r"D:\work\example-repo")
        with patch.object(target, "_invoke_wslpath", return_value=None):
            self.assertEqual(target.windows_abs_to_wsl(windows), PurePosixPath("/mnt/d/work/example-repo"))
            self.assertEqual(
                target.wsl_path_to_windows_abs("/mnt/d/work/example-repo"),
                PureWindowsPath(r"D:\work\example-repo"),
            )

    def test_wslpath_overrides_default_drive_mapping(self) -> None:
        with patch.object(target, "_invoke_wslpath", return_value="/custom/c/repo"):
            self.assertEqual(
                target.windows_abs_to_wsl(Path(r"C:\repo")),
                PurePosixPath("/custom/c/repo"),
            )

    def test_wsl_shared_worktree_uses_home_relative_cache(self) -> None:
        root = Path("/mnt/d/work/example-repo")
        home = Path("/home/dev")
        with (
            patch.object(target, "_invoke_wslpath", return_value=None),
            patch.object(Path, "home", return_value=home),
        ):
            cache = target.linux_cache_root()
            self.assertEqual(cache, home / ".cache" / "algorover-dev" / "strategy-agent")
            self.assertEqual(target.test_venv(root, platform="linux"), cache / "test-venv")
            self.assertEqual(target.cargo_target_dir(root, platform="linux"), cache / "cargo-target")
            self.assertEqual(target.isolated_home(root, platform="linux"), cache / "algorover-home")
            self.assertTrue(target.shared_windows_worktree(root, platform="linux"))
            values = target.layout(root, platform="linux")
            self.assertEqual(values["WINDOWS_ROOT"], str(PureWindowsPath(r"D:\work\example-repo")))
            self.assertEqual(values["WSL_ROOT"], "/mnt/d/work/example-repo")
            self.assertNotIn(".algorover", values.get("ALGOROVER_HOME", ""))
            self.assertNotEqual(values["TEST_VENV"], str(root / ".venv"))

    def test_native_linux_uses_repo_venv_even_before_it_exists(self) -> None:
        root = Path("/home/dev/example-repo")
        with patch.object(target, "_invoke_wslpath", return_value=None):
            self.assertFalse(target.shared_windows_worktree(root, platform="linux"))
            self.assertEqual(target.test_venv(root, platform="linux"), root / ".venv")
            self.assertIsNone(target.cargo_target_dir(root, platform="linux"))
            self.assertIsNone(target.isolated_home(root, platform="linux"))
            values = target.layout(root, platform="linux")
            self.assertNotIn("WINDOWS_ROOT", values)
            self.assertNotIn("WSL_ROOT", values)
            self.assertNotIn("CARGO_TARGET_DIR", values)

    def test_wsl_unc_home_is_not_treated_as_windows_drive_checkout(self) -> None:
        root = Path("/home/dev/example-repo")
        with patch.object(
            target,
            "_invoke_wslpath",
            return_value=r"\\wsl.localhost\Ubuntu\home\dev\example-repo",
        ):
            self.assertFalse(target.shared_windows_worktree(root, platform="linux"))
            self.assertEqual(target.test_venv(root, platform="linux"), root / ".venv")

    def test_print_command_emits_layout_keys(self) -> None:
        with patch.object(target, "_invoke_wslpath", return_value=None):
            self.assertEqual(target.main(["print"]), 0)

    def test_setup_test_uses_dev_setup_script_on_windows_and_non_linux(self) -> None:
        for platform in ("win32", "darwin"):
            with (
                self.subTest(platform=platform),
                patch.object(target, "require_interpreter"),
                patch.object(target, "test_venv", return_value=Path("/tmp/test-venv")),
                patch.object(target, "shared_windows_worktree", return_value=False),
                patch.object(target.sys, "platform", platform),
                patch.object(
                    target.subprocess,
                    "run",
                    return_value=target.subprocess.CompletedProcess([], 0),
                ) as run,
            ):
                self.assertEqual(target.setup_test(), 0)
            self.assertEqual(
                run.call_args_list[0].args[0][1],
                str(target.ROOT / "scripts" / "dev" / "setup_test_env.py"),
            )

    def test_adapter_commands_use_installed_wheel_and_discover(self) -> None:
        python = Path("/unused/python")
        pytest_command = target.adapter_pytest_command(python)
        unittest_command = target.adapter_unittest_command(python)
        self.assertIn("--import-mode=importlib", pytest_command)
        self.assertTrue(
            any(part.endswith("adapters/longbridge") or part.endswith("adapters\\longbridge") for part in pytest_command)
        )
        self.assertIn("discover", unittest_command)
        self.assertIn("test_longbridge_config.py", unittest_command)
        self.assertNotIn("algorover.tests.test_longbridge_config", unittest_command)

    def test_linux_fallback_omits_official_longbridge_sdk(self) -> None:
        self.assertTrue(all("longbridge" not in item for item in target.ALGOROVER_DEPS_WITHOUT_LONGBRIDGE))

    def test_linux_fallback_installs_sibling_and_product_editables_without_index_resolution(self) -> None:
        venv = Path("/tmp/test-venv")
        python = target.venv_python(venv)
        sibling = Path("/workspace/algorover-backtest-core")
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(target, "_nautilus_requirement_specs", return_value=[]),
            patch.object(
                target,
                "_reporting_requirement_specs",
                return_value=["matplotlib==3.10.8", "numpy==2.5.2", "pandas==2.3.3"],
            ),
            patch.object(target, "backtest_core_root", return_value=sibling),
            patch.object(target.subprocess, "run") as run,
        ):
            target._install_linux_env_without_longbridge_sdk(venv)

        commands = [call.args[0] for call in run.call_args_list]
        editable = next(command for command in commands if "-e" in command)
        self.assertIn("--no-deps", editable)
        for path in (str(sibling), "python/algorover-core"):
            self.assertIn(path, editable)
        self.assertNotIn("python/algorover-research", editable)
        dependency_install = next(
            command for command in commands
            if "numpy==2.5.2" in command
        )
        for requirement in (
            "matplotlib==3.10.8",
            "numpy==2.5.2",
            "pandas==2.3.3",
            "tqdm>=4.67.3,<5",
        ):
            self.assertIn(requirement, dependency_install)
        self.assertEqual(commands[-1], [str(python), "-m", "pip", "check"])

    def test_linux_reporting_requirements_match_the_sibling_extra(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            core = Path(temporary)
            requirements = ["matplotlib==3.10.8", "numpy==2.5.2", "pandas==2.3.3"]
            (core / "pyproject.toml").write_text(
                "[project.optional-dependencies]\n"
                'reporting = ["matplotlib==3.10.8", "numpy==2.5.2", "pandas==2.3.3"]\n',
                encoding="utf-8",
            )
            with patch.object(target, "backtest_core_root", return_value=core) as resolver:
                resolved = target.backtest_core_root()
            resolver.assert_called_once_with()
            self.assertEqual(
                set(target._reporting_requirement_specs(resolved)),
                set(requirements),
            )


if __name__ == "__main__":
    unittest.main()
