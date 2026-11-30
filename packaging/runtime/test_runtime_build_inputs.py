from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import ci_stage_runtime as stage


class PersistentPythonInputTests(unittest.TestCase):
    def test_runtime_environment_isolated_from_callers_virtualenv(self) -> None:
        with patch.dict(stage.os.environ, {
            "VIRTUAL_ENV": "/tmp/caller-venv",
            "PYTHONHOME": "/tmp/caller-python",
            "PYTHONPATH": "/tmp/caller-path",
        }, clear=False):
            environment = dict(stage.os.environ)
            for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"):
                environment.pop(key, None)
            environment["PYTHONNOUSERSITE"] = "1"
        self.assertNotIn("VIRTUAL_ENV", environment)
        self.assertNotIn("PYTHONHOME", environment)
        self.assertNotIn("PYTHONPATH", environment)
        self.assertEqual(environment["PYTHONNOUSERSITE"], "1")

    def test_staged_python_accepts_versioned_macos_entrypoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            versioned = root / "runtime/python/bin/python3.12"
            versioned.parent.mkdir(parents=True)
            versioned.write_text("python", encoding="utf-8")
            self.assertEqual(stage.staged_python(root), versioned)

    def test_install_is_idempotent_and_does_not_register_global_launchers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / "python3"
            python.touch()
            environment = {"UV_PYTHON_INSTALL_DIR": str(root), "UV_OFFLINE": "1"}
            identity = json.dumps({"version": "3.12.13", "prefix": str(root)})
            for reinstall in (False, True):
                with self.subTest(reinstall=reinstall):
                    environment["ALGOROVER_RUNTIME_REINSTALL"] = "1" if reinstall else "0"
                    with patch.object(stage, "run", side_effect=["", str(python), identity]) as run:
                        self.assertEqual(stage.prepare_managed_python("uv", "3.12.13", environment), (python, root))
                    command = run.call_args_list[0].args[0]
                    self.assertIn("--no-bin", command)
                    self.assertIn("--no-registry", command)
                    self.assertEqual("--reinstall" in command, reinstall)
                    self.assertEqual(command[command.index("--install-dir") + 1], str(root))
                    self.assertEqual(run.call_args_list[0].kwargs["env"], environment)
                    self.assertIn("--no-python-downloads", run.call_args_list[1].args[0])

    def test_explicit_input_does_not_install_python(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            python = root / "python3"
            python.touch()
            with patch.object(stage, "run", return_value=json.dumps({"version": "3.12.13", "prefix": str(root)})) as run:
                self.assertEqual(stage.prepare_managed_python("uv", "3.12.13", {}, python), (python, root))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][0], str(python))

    def test_build_failure_cleanup_preserves_shared_input_and_isolates_stages(self) -> None:
        class BuildFailure(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            cache = root / "cache"
            prefix = cache / "managed-python" / "cpython-fixture"
            python = prefix / ("python.exe" if os.name == "nt" else "bin/python3")
            python.parent.mkdir(parents=True)
            python.write_text("pristine Python fixture", encoding="utf-8")
            seen_install_roots: list[str] = []

            def prepare(
                _uv: str, _version: str, environment: dict[str, str], _supplied: Path | None,
            ) -> tuple[Path, Path]:
                seen_install_roots.append(environment["UV_PYTHON_INSTALL_DIR"])
                return python, prefix

            for build in ("first", "second", "third"):
                output = root / build / ".build" / "candidate"
                args = ["--product", "live", "--target-id", "macos-arm64-cp312",
                        "--release-version", stage.product_version("live"), "--output", str(output)]
                with patch.dict(os.environ, {"ALGOROVER_RUNTIME_CACHE": str(cache)}), \
                        patch.object(stage, "prepare_managed_python", side_effect=prepare), \
                        patch.object(stage, "run", side_effect=lambda command, **_kw: "uv 0.11.18" if command[-1] == "--version" else "3.12.13"), \
                        patch.object(stage, "build_web_app", side_effect=BuildFailure):
                    with self.assertRaises(BuildFailure):
                        stage.main(args)
                staged = stage.staged_python(output / "stage")
                self.assertEqual(staged.read_text(), "pristine Python fixture")
                staged.write_text("build-specific mutation", encoding="utf-8")
                # Mirror the delivery owner's success/failure cleanup boundary.
                shutil.rmtree(output.parent)
                self.assertEqual(python.read_text(), "pristine Python fixture")
            self.assertEqual(seen_install_roots, [str(cache / "managed-python")] * 3)

    def test_rejects_cache_inside_build_cleanup_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for nested in ("candidate/cache", "shared-cache"):
                output = root / nested.replace("/", "-") / ".build" / "candidate"
                cache = output.parent / nested
                with patch.dict(os.environ, {"ALGOROVER_RUNTIME_CACHE": str(cache)}), \
                        patch.object(stage, "prepare_managed_python") as prepare:
                    with self.assertRaisesRegex(SystemExit, "outside the temporary Runtime build"):
                        stage.main(["--product", "live", "--target-id", "macos-arm64-cp312",
                                    "--release-version", stage.product_version("live"), "--output", str(output)])
                    prepare.assert_not_called()


class PersistentNautilusWheelTests(unittest.TestCase):
    def test_builds_missing_native_wheel_once_and_reuses_it_after_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wheel = root / "vendor/wheels/nautilus_trader/1.228.1/nautilus_trader-1.228.1-cp312-cp312-macosx_15_0_arm64.whl"
            build = root / ".build"
            build.mkdir()
            python = build / "python"

            def build_wheel(*_args: object, **_kwargs: object) -> None:
                wheel.parent.mkdir(parents=True)
                wheel.write_bytes(b"native builder fixture")

            with patch.object(stage, "ROOT", root), \
                    patch.object(stage.nautilus_version, "checked_version", return_value="1.228.1"), \
                    patch.object(stage.nautilus_version, "validate_wheel"), \
                    patch.object(stage, "uv_executable", return_value="uv"), \
                    patch.object(stage, "run", side_effect=build_wheel) as run:
                self.assertEqual(stage.find_nautilus_wheel("macos-arm64-cp312", python), wheel)
                shutil.rmtree(build)
                self.assertEqual(stage.find_nautilus_wheel("macos-arm64-cp312", python), wheel)
                self.assertEqual(stage.find_nautilus_wheel("macos-arm64-cp312", python), wheel)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["env"]["NAUTILUS_PYTHON"], str(python))

    def test_other_package_version_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wheels = root / "vendor/wheels/nautilus_trader/1.228.1"
            wheels.mkdir(parents=True)
            (wheels / "nautilus_trader-9.9.9-cp312-cp312-macosx_15_0_arm64.whl").touch()
            with patch.object(stage, "ROOT", root), \
                    patch.object(stage.nautilus_version, "checked_version", return_value="1.228.1"), \
                    patch.object(stage, "run") as run:
                with self.assertRaisesRegex(SystemExit, "found 0"):
                    stage.find_nautilus_wheel("macos-arm64-cp312")
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
