from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.dev import setup_test_env as target


class SetupTestEnvTests(unittest.TestCase):
    def test_linux_architectures_coexist_without_multiple_matches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            markers = ("manylinux_2_35_x86_64", "manylinux_2_35_aarch64", "macosx_15_0_arm64")
            for marker in markers:
                (root / f"nautilus_trader-1.231.2-cp312-cp312-{marker}.whl").touch()
                (root / f"nautilus_trader-1.231.2-cp314-cp314-{marker}.whl").touch()
            for marker in markers:
                self.assertEqual(
                    target.select_platform_wheel(root, marker).name,
                    f"nautilus_trader-1.231.2-cp312-cp312-{marker}.whl",
                )

    @staticmethod
    def _create_backtest_core(root: Path) -> None:
        (root / "src" / "algorover_backtest_core").mkdir(parents=True)
        (root / "pyproject.toml").write_text(
            '[project]\nname = "algorover-backtest-core"\n',
            encoding="utf-8",
        )

    def test_backtest_core_root_defaults_to_validated_vendor_submodule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            product = workspace / "strategy-agent-new"
            product.mkdir()
            core = product / "vendor" / "algorover-backtest-core"
            self._create_backtest_core(core)

            with (
                patch.object(target, "ROOT", product),
                patch.dict(os.environ, {}, clear=True),
            ):
                self.assertEqual(target.backtest_core_root(), core.resolve())

    def test_backtest_core_root_honors_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            product = workspace / "strategy-agent-new"
            product.mkdir()
            core = workspace / "custom-core"
            self._create_backtest_core(core)

            with (
                patch.object(target, "ROOT", product),
                patch.dict(
                    os.environ,
                    {"ALGOROVER_BACKTEST_CORE_ROOT": str(core)},
                    clear=True,
                ),
            ):
                self.assertEqual(target.backtest_core_root(), core.resolve())

    def test_backtest_core_root_resolves_relative_override_from_product_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            product = Path(directory) / "strategy-agent-new"
            product.mkdir()
            core = product / "checkouts" / "backtest-core"
            self._create_backtest_core(core)

            with (
                patch.object(target, "ROOT", product),
                patch.dict(
                    os.environ,
                    {"ALGOROVER_BACKTEST_CORE_ROOT": "checkouts/backtest-core"},
                    clear=True,
                ),
            ):
                self.assertEqual(target.backtest_core_root(), core.resolve())

    def test_backtest_core_root_rejects_wrong_distribution_or_missing_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory) / "algorover-backtest-core"
            core.mkdir()
            with patch.dict(
                os.environ,
                {"ALGOROVER_BACKTEST_CORE_ROOT": str(core)},
                clear=True,
            ):
                with self.assertRaisesRegex(SystemExit, "pyproject.toml"):
                    target.backtest_core_root()

            (core / "pyproject.toml").write_text(
                '[project]\nname = "wrong-project"\n',
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"ALGOROVER_BACKTEST_CORE_ROOT": str(core)},
                clear=True,
            ):
                with self.assertRaisesRegex(SystemExit, "algorover-backtest-core"):
                    target.backtest_core_root()

    def test_select_repository_wheel_uses_cp312_for_the_current_platform(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wheel_root = Path(directory)
            expected = wheel_root / "nautilus_trader-1.228.0-cp312-cp312-win_amd64.whl"
            expected.touch()
            (wheel_root / "nautilus_trader-1.228.0-cp314-cp314-manylinux_2_43_x86_64.whl").touch()
            version = type("Version", (), {"major": 3, "minor": 14})()
            with (
                patch.object(target, "WHEEL_ROOT", wheel_root),
                patch.object(target.sys, "version_info", version),
                patch.object(target, "platform_wheel_marker", return_value="win_amd64"),
            ):
                self.assertEqual(target.select_repository_wheel(), expected)

    def test_select_repository_wheel_routes_each_stored_platform(self) -> None:
        cases = (
            ("darwin", "arm64", "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl"),
            ("darwin", "x86_64", "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl"),
            ("linux", "x86_64", "nautilus_trader-1.228.0-cp312-cp312-manylinux_2_35_x86_64.whl"),
        )
        for system, machine, filename in cases:
            with self.subTest(system=system), tempfile.TemporaryDirectory() as directory:
                wheel_root = Path(directory)
                expected = wheel_root / filename
                expected.touch()
                (wheel_root / filename.replace("cp312-cp312", "cp314-cp314")).touch()
                version = type("Version", (), {"major": 3, "minor": 14})()
                with (
                    patch.object(target, "WHEEL_ROOT", wheel_root),
                    patch.object(target.sys, "platform", system),
                    patch.object(target.sys, "version_info", version),
                    patch.object(target.platform, "machine", return_value=machine),
                ):
                    self.assertEqual(target.select_repository_wheel(), expected)

    def test_select_repository_wheel_distinguishes_both_macos_architectures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wheel_root = Path(directory)
            arm64 = wheel_root / "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_arm64.whl"
            intel = wheel_root / "nautilus_trader-1.228.0-cp312-cp312-macosx_15_0_x86_64.whl"
            arm64.touch()
            intel.touch()
            version = type("Version", (), {"major": 3, "minor": 14})()
            with (
                patch.object(target, "WHEEL_ROOT", wheel_root),
                patch.object(target.sys, "platform", "darwin"),
                patch.object(target.sys, "version_info", version),
                patch.object(target.platform, "machine", return_value="x86_64"),
            ):
                self.assertEqual(target.select_repository_wheel(), intel)

    def test_missing_platform_wheel_stops_before_environment_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(target, "WHEEL_ROOT", Path(directory)),
                patch.object(target, "platform_wheel_marker", return_value="win_amd64"),
            ):
                with self.assertRaisesRegex(SystemExit, "expected one repository Nautilus wheel"):
                    target.select_repository_wheel()

    def test_cpython_312_installs_when_uv_cannot_find_it(self) -> None:
        interpreter = Path("/managed/bin/python3.12")
        missing = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="not found")
        present = subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{interpreter}\n", stderr="")
        with (
            patch.object(target, "uv_executable", return_value="uv"),
            patch.object(target.subprocess, "run", side_effect=[missing, present]) as spawned,
            patch.object(target, "run") as install,
            patch.object(target, "interpreter_release", return_value=(3, 12)),
        ):
            self.assertEqual(target.cpython_312(), interpreter)
        install.assert_called_once_with(["uv", "python", "install", "3.12"])
        self.assertEqual(spawned.call_count, 2)
        self.assertEqual(spawned.call_args_list[0].args[0][:4], ["uv", "python", "find", "3.12"])

    def test_cpython_312_reuses_an_installed_interpreter(self) -> None:
        interpreter = Path("/managed/bin/python3.12")
        present = subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{interpreter}\n", stderr="")
        with (
            patch.object(target, "uv_executable", return_value="uv"),
            patch.object(target.subprocess, "run", return_value=present),
            patch.object(target, "run") as install,
            patch.object(target, "interpreter_release", return_value=(3, 12)),
        ):
            self.assertEqual(target.cpython_312(), interpreter)
        install.assert_not_called()

    def test_missing_environment_is_created_from_cpython_312(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            venv = Path(directory) / ".venv"
            interpreter = Path(directory) / "python3.12"
            wheel = Path(directory) / "runtime.whl"
            core = Path(directory) / "algorover-backtest-core"
            with (
                patch.object(target, "select_repository_wheel", return_value=wheel),
                patch.object(target, "backtest_core_root", return_value=core),
                patch.object(target, "cpython_312", return_value=interpreter),
                patch.object(target, "run") as run,
            ):
                self.assertEqual(target.main(["--venv", str(venv)]), 0)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands[0], [str(interpreter), "-m", "venv", str(venv.resolve())])
            self.assertNotIn(target.sys.executable, commands[0])

    def test_existing_environment_must_already_be_cpython_312(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            venv = Path(directory) / ".venv"
            python = target.venv_python(venv)
            python.parent.mkdir(parents=True)
            python.touch()
            with (
                patch.object(target, "select_repository_wheel", return_value=Path(directory) / "runtime.whl"),
                patch.object(target, "backtest_core_root", return_value=Path(directory) / "core"),
                patch.object(target, "interpreter_release", return_value=(3, 14)),
                patch.object(target, "run") as run,
            ):
                with self.assertRaisesRegex(SystemExit, "CPython 3.12"):
                    target.main(["--venv", str(venv)])
            run.assert_not_called()

    def test_existing_environment_is_updated_without_recreation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            venv = Path(directory) / ".venv"
            python = target.venv_python(venv)
            python.parent.mkdir(parents=True)
            python.touch()
            wheel = Path(directory) / "runtime.whl"
            core = Path(directory) / "algorover-backtest-core"
            with (
                patch.object(target, "select_repository_wheel", return_value=wheel),
                patch.object(target, "backtest_core_root", return_value=core),
                patch.object(target, "interpreter_release", return_value=(3, 12)),
                patch.object(target, "run") as run,
            ):
                self.assertEqual(target.main(["--venv", str(venv)]), 0)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertFalse(any(command[1:3] == ["-m", "venv"] for command in commands))
            wheel_install = next(command for command in commands if "--force-reinstall" in command)
            self.assertIn("--no-deps", wheel_install)
            self.assertIn(str(wheel), wheel_install)
            editable = next(command for command in commands if "-e" in command)
            self.assertIn("--no-build-isolation", editable)
            self.assertIn("python/algorover-core", editable)
            self.assertIn("python/algorover-live", editable)
            self.assertNotIn("python/algorover-research", editable)
            self.assertIn(str(core), editable)
            requirements_index = next(index for index, command in enumerate(commands) if "packaging/runtime/build-requirements.in" in command)
            self.assertNotIn("--require-hashes", commands[requirements_index])
            editable_index = commands.index(editable)
            self.assertLess(requirements_index, editable_index)
            self.assertEqual(commands[-1][-3:], ["-m", "pip", "check"])

    def test_build_tool_hash_lock_is_an_explicit_replay_choice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            venv = Path(directory) / ".venv"
            python = target.venv_python(venv)
            python.parent.mkdir(parents=True)
            python.touch()
            with patch.dict(target.os.environ, {"ALGOROVER_BUILD_TOOLS_LOCKED": "1"}), \
                    patch.object(target, "select_repository_wheel", return_value=Path(directory) / "runtime.whl"), \
                    patch.object(target, "backtest_core_root", return_value=Path(directory) / "algorover-backtest-core"), \
                    patch.object(target, "interpreter_release", return_value=(3, 12)), \
                    patch.object(target, "run") as run:
                self.assertEqual(target.main(["--venv", str(venv)]), 0)
            commands = [call.args[0] for call in run.call_args_list]
            tools = next(command for command in commands if "--require-hashes" in command)
            self.assertEqual(tools[-1], "packaging/runtime/build-requirements.txt")

    def test_check_scopes_include_the_backtest_core_source(self) -> None:
        source = (target.ROOT / "scripts" / "dev" / "check.sh").read_text(encoding="utf-8")

        self.assertIn(
            "from scripts.dev.setup_test_env import backtest_core_root",
            source,
        )
        self.assertIn("all|runtime|live|core)", source)
        self.assertNotIn("research", source)
        for test_root in (
            "apps/algorover-host/tests",
            "python/algorover-live/tests",
            "python/algorover-core/tests",
        ):
            with self.subTest(test_root=test_root):
                command = next(line for line in source.splitlines() if test_root in line)
                self.assertIn("$BACKTEST_CORE_SRC", command)

    def test_live_declares_the_reporting_extra_as_a_direct_dependency(self) -> None:
        pyproject = tomllib.loads(
            (target.ROOT / "python" / "algorover-live" / "pyproject.toml").read_text(
                encoding="utf-8",
            ),
        )

        self.assertIn(
            "algorover-backtest-core[reporting]==0.1.0",
            pyproject["project"]["dependencies"],
        )

    @unittest.skipIf(os.name == "nt", "check.sh is a POSIX development entry")
    def test_check_rejects_wrong_backtest_core_distribution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory) / "wrong-core"
            (core / "src" / "algorover_backtest_core").mkdir(parents=True)
            (core / "pyproject.toml").write_text(
                '[project]\nname = "wrong-project"\n',
                encoding="utf-8",
            )

            for scope in ("core", "strategies"):
                with self.subTest(scope=scope):
                    completed = subprocess.run(
                        [str(target.ROOT / "scripts" / "dev" / "check.sh"), scope],
                        cwd=target.ROOT,
                        env={**os.environ, "ALGOROVER_BACKTEST_CORE_ROOT": str(core)},
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(completed.returncode, 0)
                    self.assertIn("expected algorover-backtest-core distribution", completed.stderr)

    @unittest.skipIf(os.name == "nt", "check.sh is a POSIX development entry")
    def test_dashboard_check_does_not_require_backtest_core(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake_bin = Path(directory) / "bin"
            fake_bin.mkdir()
            npm = fake_bin / "npm"
            npm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            npm.chmod(0o755)

            completed = subprocess.run(
                [str(target.ROOT / "scripts" / "dev" / "check.sh"), "dashboards"],
                cwd=target.ROOT,
                env={
                    **os.environ,
                    "ALGOROVER_BACKTEST_CORE_ROOT": str(Path(directory) / "missing-core"),
                    "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                },
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == "__main__":
    unittest.main()
