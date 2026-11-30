from __future__ import annotations

import importlib
import json
import hashlib
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import venv
import zipfile

import ci_stage_runtime


class BuildFrontendIsolationTests(unittest.TestCase):
    def test_aster_runtime_check_requires_recovery_health_and_agent_fields(self) -> None:
        data = types.ModuleType("nautilus_trader.adapters.aster.data")
        execution = types.ModuleType("nautilus_trader.adapters.aster.execution")
        config = types.ModuleType("nautilus_trader.adapters.aster.config")
        data.AsterDataClient = types.SimpleNamespace(opening_health_ok=lambda: True)
        execution.AsterExecutionClient = types.SimpleNamespace(opening_health_ok=lambda: True)
        config.AsterExecClientConfig = types.SimpleNamespace(__struct_fields__=("account_address", "private_key"))
        modules = {m.__name__: m for m in (data, execution, config)}
        with patch.dict(sys.modules, modules):
            exec(ci_stage_runtime.ASTER_NATIVE_BINDINGS_CHECK, {})
            execution.AsterExecutionClient = object
            with self.assertRaisesRegex(AssertionError, "Aster recovery health"):
                exec(ci_stage_runtime.ASTER_NATIVE_BINDINGS_CHECK, {})

    def test_live_bindings_check_refuses_a_wheel_built_before_the_binding(self) -> None:
        def native(client: type) -> dict[str, types.ModuleType]:
            core = types.ModuleType("nautilus_trader.core")
            core.nautilus_pyo3 = types.SimpleNamespace(bitget=types.SimpleNamespace(BitgetHttpClient=client))
            return {"nautilus_trader": types.ModuleType("nautilus_trader"), "nautilus_trader.core": core}

        class Current:
            def get_account_settings(self) -> None: ...

        class Old:
            def get_account_assets(self) -> None: ...

        with patch.dict(sys.modules, native(Current)):
            exec(ci_stage_runtime.LIVE_NATIVE_BINDINGS_CHECK, {})
        with patch.dict(sys.modules, native(Old)), self.assertRaisesRegex(AssertionError, "get_account_settings"):
            exec(ci_stage_runtime.LIVE_NATIVE_BINDINGS_CHECK, {})

    def test_dashboard_install_uses_the_configured_registry_for_lockfile_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            ci_stage_runtime, "npm_executable", return_value="/usr/bin/npm"
        ), patch.object(ci_stage_runtime, "run") as run:
            ci_stage_runtime.build_web_app(Path(directory), reuse_dependencies=False)
        install = run.call_args_list[0]
        self.assertEqual(install.args[0], ["/usr/bin/npm", "ci", "--ignore-scripts"])
        self.assertEqual(install.kwargs["env"]["npm_config_replace_registry_host"], "always")

    def test_dashboard_install_preserves_explicit_registry_replacement_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"NPM_CONFIG_REPLACE_REGISTRY_HOST": "never"}
        ), patch.object(ci_stage_runtime, "npm_executable", return_value="/usr/bin/npm"), patch.object(
            ci_stage_runtime, "run"
        ) as run:
            ci_stage_runtime.build_web_app(Path(directory), reuse_dependencies=False)
        environment = run.call_args_list[0].kwargs["env"]
        self.assertEqual(environment["NPM_CONFIG_REPLACE_REGISTRY_HOST"], "never")
        self.assertNotIn("npm_config_replace_registry_host", environment)

    def _web_app(self, root: Path, installed: dict[str, object] | None) -> Path:
        locked = {
            "": {"name": "app"},
            "node_modules/vite": {"version": "8.2.0", "dev": True},
            "node_modules/@esbuild/win32-x64": {"version": "0.28.2", "optional": True},
        }
        (root / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": locked}), encoding="utf-8")
        if installed is not None:
            (root / "node_modules").mkdir()
            (root / "node_modules" / ".package-lock.json").write_text(
                json.dumps({"lockfileVersion": 3, "packages": installed}), encoding="utf-8")
        return root

    def _commands(self, web_app: Path) -> list[list[str]]:
        with patch.object(ci_stage_runtime, "npm_executable", return_value="/usr/bin/npm"), patch.object(
            ci_stage_runtime, "run"
        ) as run, patch("sys.stderr"):
            ci_stage_runtime.build_web_app(web_app, reuse_dependencies=True)
        return [call.args[0] for call in run.call_args_list]

    def test_reused_dependencies_must_be_an_install_of_the_current_lockfile(self) -> None:
        build = ["/usr/bin/npm", "run", "build"]
        install = ["/usr/bin/npm", "ci", "--ignore-scripts"]
        current = {"node_modules/vite": {"version": "8.2.0", "dev": True}}  # other platforms' optional package absent
        cases = {
            "current install": (current, [build]),
            "never installed": (None, [install, build]),
            "a dependency added since": ({}, [install, build]),
            "a dependency upgraded since": ({"node_modules/vite": {"version": "7.0.0"}}, [install, build]),
            "a dependency removed since": ({**current, "node_modules/esbuild": {"version": "0.27.0"}}, [install, build]),
        }
        for name, (installed, expected) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(self._commands(self._web_app(Path(directory), installed)), expected)

    def test_installed_frontend_wins_over_checkout_and_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            build_env = root / "build environment"
            venv.EnvBuilder(with_pip=False).create(build_env)
            python = ci_stage_runtime.environment_python(build_env)
            site_packages = Path(subprocess.check_output(
                [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                text=True,
            ).strip())
            frontend = site_packages / "build"
            frontend.mkdir()
            (frontend / "__init__.py").write_text("", encoding="utf-8")
            (frontend / "__main__.py").write_text(
                "import json, pathlib, sys\n"
                "pathlib.Path(sys.argv[sys.argv.index('--outdir') + 1]).joinpath('frontend.json').write_text(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            wheelhouse = root / "wheel house"
            wheelhouse.mkdir()
            for name in ("checkout one", "moved checkout"):
                with self.subTest(checkout=name):
                    checkout = root / name
                    checkout.mkdir()
                    (checkout / "build.py").write_text("raise SystemExit('shadow frontend executed')", encoding="utf-8")
                    project = checkout / "project sources" / "algorover-core"
                    environment = {**os.environ, "PYTHONPATH": str(checkout)}
                    real_run = ci_stage_runtime.run
                    with patch.object(ci_stage_runtime, "run", side_effect=lambda command, **kwargs: real_run(command, cwd=checkout, **kwargs)):
                        ci_stage_runtime.build_project_wheel(python, project, wheelhouse, environment)
                    self.assertEqual(json.loads((wheelhouse / "frontend.json").read_text()), [
                        "--wheel", "--no-isolation", "--outdir", str(wheelhouse), str(project),
                    ])


def _core_wheel(root: Path, *, distribution: str = "algorover-backtest-core", version: str = "0.1.0") -> Path:
    path = root / f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl"
    dist_info = f"{distribution.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{dist_info}/METADATA", f"Metadata-Version: 2.3\nName: {distribution}\nVersion: {version}\n")
        archive.writestr("algorover_backtest_core/__init__.py", "")
    return path


class BacktestCoreWheelTests(unittest.TestCase):
    def test_executable_on_path_resolves_a_bare_string_command(self) -> None:
        executable = Path(sys.executable)
        with patch.dict(os.environ, {"PATH": str(executable.parent)}):
            resolved = ci_stage_runtime.executable_on_path(executable.name)
            if resolved is None:
                self.fail("the current Python executable must resolve from its parent directory")
            self.assertEqual(Path(resolved).resolve(), executable.resolve())
            self.assertIsNone(ci_stage_runtime.executable_on_path("algorover-command-that-does-not-exist"))

    def test_operation_registry_digest_is_loaded_through_the_packaging_boundary(self) -> None:
        operation = SimpleNamespace(
            first_operation_registry=lambda: SimpleNamespace(registry_digest="sha256:fixture"),
        )
        with patch.object(importlib, "import_module", return_value=operation) as load:
            self.assertEqual(ci_stage_runtime.load_operation_registry_digest(), "sha256:fixture")
        load.assert_called_once_with("algorover_runtime_host.contracts.operation")

    def test_missing_wrong_distribution_or_version_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = (
                root / "algorover_backtest_core-0.1.0-py3-none-any.whl",
                _core_wheel(root, distribution="other-core"),
                _core_wheel(root, version="9.9.9"),
            )
            for wheel in cases:
                with self.subTest(wheel=wheel), self.assertRaisesRegex(SystemExit, "backtest core wheel"):
                    ci_stage_runtime.validate_backtest_core_wheel(wheel, None, "git:" + "a" * 40)

    def test_hash_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SystemExit, "SHA-256"):
                ci_stage_runtime.validate_backtest_core_wheel(
                    _core_wheel(Path(directory)), "sha256:" + "0" * 64, "git:" + "a" * 40,
                )

    def test_valid_wheel_is_copied_byte_for_byte_with_release_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wheel = _core_wheel(root)
            digest = "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
            identity = ci_stage_runtime.validate_backtest_core_wheel(wheel, digest, "git:" + "a" * 40)
            copied = ci_stage_runtime.stage_backtest_core_wheel(wheel, root / "wheelhouse")
            self.assertEqual(copied.read_bytes(), wheel.read_bytes())
            self.assertEqual(identity["distribution"], "algorover-backtest-core")
            self.assertEqual(identity["version"], "0.1.0")
            self.assertEqual(identity["sha256"], digest)
            self.assertEqual(identity["source_identity"], "git:" + "a" * 40)

    def test_install_is_offline_no_deps_and_exactly_once(self) -> None:
        command = ci_stage_runtime.backtest_core_install_command("uv", Path("/python"), Path("/core.whl"))
        self.assertEqual(command.count("/core.whl"), 1)
        self.assertIn("--offline", command)
        self.assertIn("--no-deps", command)

    def test_vendor_identity_uses_reproducible_tree_algorithm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vendor = root / "vendor/nautilus_trader"
            vendor.mkdir(parents=True)
            (vendor / "source.rs").write_text("source", encoding="utf-8")
            with patch.object(ci_stage_runtime, "ROOT", root):
                self.assertEqual(ci_stage_runtime.nautilus_vendor_identity(), {
                    "algorithm": "algorover-runtime-component-v1",
                    "digest": ci_stage_runtime.tree_digest(vendor),
                })

    def test_build_spec_and_prefix_probe_bind_core_identity(self) -> None:
        module_file = ci_stage_runtime.__file__
        if module_file is None:
            self.fail("ci_stage_runtime must be loaded from a source file")
        module_path = Path(module_file)
        source = module_path.read_text(encoding="utf-8")
        validate = (module_path.parent / "validate_prefix.py").read_text(encoding="utf-8")
        self.assertIn('"build_input_identity": {', source)
        self.assertIn('"backtest_core": backtest_core_identity', source)
        self.assertIn('"nautilus_vendor": nautilus_vendor_identity()', source)
        # The staged prefix must run backtests through the backtest core itself (the
        # algorover_core.backtest compatibility alias no longer exists).
        self.assertIn("importlib.import_module('algorover_backtest_core.runner').execute_local_backtest", validate)
        self.assertNotIn("algorover_core.backtest", validate)


class SuppliedManagedPythonTests(unittest.TestCase):
    def test_python_staging_and_component_identity_exclude_os_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prefix = root / "prefix"
            (prefix / "lib/python3.12").mkdir(parents=True)
            (prefix / "lib/python3.12/module.py").write_text("pass")
            original = ci_stage_runtime.tree_digest(prefix)
            for name in ci_stage_runtime.GENERATED_FILESYSTEM_METADATA:
                (prefix / "lib/python3.12" / name).write_text("folder settings")
            self.assertEqual(ci_stage_runtime.tree_digest(prefix), original)
            ci_stage_runtime.stage_python_prefix(prefix, root / "stage")
            self.assertEqual(ci_stage_runtime.tree_digest(root / "stage"), original)
            self.assertEqual(len(list((root / "stage/lib/python3.12").iterdir())), 1)
            self.assertEqual(len(list((prefix / "lib/python3.12").iterdir())), 4)

    def test_python_staging_rejects_metadata_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "prefix/.DS_Store").mkdir(parents=True)
            with self.assertRaisesRegex(SystemExit, "regular file"):
                ci_stage_runtime.stage_python_prefix(root / "prefix", root / "stage")

    def test_macos_wheel_selection_uses_canonical_os_and_exact_architecture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wheels = root / "vendor" / "wheels" / "nautilus_trader" / "1.228.1"
            wheels.mkdir(parents=True)
            for architecture in ("arm64", "x86_64"):
                for version in (15, 26):
                    (wheels / f"nautilus_trader-1.228.1-cp312-cp312-macosx_{version}_0_{architecture}.whl").touch()
            with patch.object(ci_stage_runtime, "ROOT", root), \
                    patch.object(ci_stage_runtime.nautilus_version, "checked_version", return_value="1.228.1"), \
                    patch.object(ci_stage_runtime.nautilus_version, "validate_wheel"):
                for architecture in ("arm64", "x86_64"):
                    with self.subTest(architecture=architecture):
                        wheel = ci_stage_runtime.find_nautilus_wheel(f"macos-{architecture}-cp312")
                        self.assertEqual(wheel.name, f"nautilus_trader-1.228.1-cp312-cp312-macosx_15_0_{architecture}.whl")

    def test_runtime_python_projects(self) -> None:
        common = {path.name for path in ci_stage_runtime.COMMON_PROJECTS}
        self.assertEqual(common, {"algorover-core", "algorover-host"})
        self.assertEqual(ci_stage_runtime.LIVE_PROJECT.name, "algorover-live")
        self.assertTrue((ci_stage_runtime.LIVE_PROJECT / "pyproject.toml").is_file())

    def test_build_requirements_belong_to_runtime_packaging(self) -> None:
        self.assertTrue(ci_stage_runtime.PACKAGING_REQUIREMENTS.is_file())
        self.assertEqual(
            ci_stage_runtime.PACKAGING_REQUIREMENTS.relative_to(ci_stage_runtime.ROOT).as_posix(),
            "packaging/runtime/build-requirements.txt",
        )
        self.assertTrue(ci_stage_runtime.BUILD_REQUIREMENTS.is_file())
        self.assertNotEqual(ci_stage_runtime.BUILD_REQUIREMENTS, ci_stage_runtime.PACKAGING_REQUIREMENTS)

    def test_stages_only_built_mcp_app_resources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "stage"
            (source / "dist").mkdir(parents=True)
            (source / "dist" / "onboarding.html").write_text("onboarding", encoding="utf-8")
            (source / "dist" / "confirmation.html").write_text("confirmation", encoding="utf-8")
            (source / "dist" / "search-results.html").write_text("search-results", encoding="utf-8")
            (source / "dist" / "view.html").write_text("view", encoding="utf-8")
            (source / "dist" / "activities.html").write_text("activities", encoding="utf-8")
            (source / "node_modules").mkdir()
            (source / "src").mkdir()
            ci_stage_runtime.stage_mcp_app(source, destination)
            self.assertEqual(
                sorted(path.name for path in destination.iterdir()),
                ["activities.html", "confirmation.html", "onboarding.html", "search-results.html", "view.html"],
            )

    def test_rejects_missing_mcp_app_resource(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source" / "dist").mkdir(parents=True)
            (root / "source" / "dist" / "onboarding.html").write_text("onboarding", encoding="utf-8")
            (root / "source" / "dist" / "confirmation.html").write_text("confirmation", encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "search-results.html"):
                ci_stage_runtime.stage_mcp_app(root / "source", root / "stage")

    def test_accepts_exact_version_and_resolved_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            python = root / "python3"
            python.write_text("fixture", encoding="utf-8")
            with patch.object(
                ci_stage_runtime,
                "run",
                return_value=json.dumps({"version": "3.12.13", "prefix": str(root.resolve())}),
            ):
                actual_python, prefix = ci_stage_runtime.supplied_managed_python(python, "3.12.13")
            self.assertEqual(actual_python, python.resolve())
            self.assertEqual(prefix, root.resolve())

    def test_accepts_a_valid_symlinked_python_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            canonical = root / "Cellar" / "python"
            canonical.mkdir(parents=True)
            alias = root / "opt" / "python"
            alias.parent.mkdir()
            alias.symlink_to(canonical, target_is_directory=True)
            python = root / "python3"
            python.write_text("fixture", encoding="utf-8")
            with patch.object(
                ci_stage_runtime,
                "run",
                return_value=json.dumps({"version": "3.12.13", "prefix": str(alias)}),
            ):
                actual_python, prefix = ci_stage_runtime.supplied_managed_python(python, "3.12.13")
            self.assertEqual(actual_python, python.resolve())
            self.assertEqual(prefix, canonical.resolve())

    def test_rejects_wrong_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            python = root / "python3"
            python.write_text("fixture", encoding="utf-8")
            with patch.object(
                ci_stage_runtime,
                "run",
                return_value=json.dumps({"version": "3.12.14", "prefix": str(root.resolve())}),
            ):
                with self.assertRaisesRegex(SystemExit, "must be CPython 3.12.13"):
                    ci_stage_runtime.supplied_managed_python(python, "3.12.13")


if __name__ == "__main__":
    unittest.main()
