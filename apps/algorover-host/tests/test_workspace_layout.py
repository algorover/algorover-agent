from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from algorover_runtime_host.application.service import RuntimeApplication
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.meta_tools import ToolExecutionCall
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.runtime_manifest import RuntimeProfile


class _CatalogBinding:
    def __init__(self, marker: str) -> None:
        self.marker = marker
        self.calls = 0

    def invoke(self, arguments: object) -> object:
        self.calls += 1
        return {"strategies": []}


class WorkspaceLayoutTests(unittest.TestCase):
    @property
    def root(self) -> Path:
        return Path(__file__).resolve().parents[3]

    def test_machine_readable_layout_points_only_to_existing_boundaries(self) -> None:
        layout = json.loads((self.root / "workspace-layout.json").read_text(encoding="utf-8"))
        self.assertEqual(layout["schema"], "algorover-workspace-layout-v1")
        for value in layout["active"].values():
            for relative in value if isinstance(value, list) else [value]:
                self.assertTrue((self.root / relative).exists(), relative)
        result = subprocess.run(
            ["node", "--test", "apps/algorover-bootstrap/bootstrap.test.mjs"],
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for mapping in layout["compatibility"].values():
            for relative in mapping.values():
                self.assertTrue((self.root / relative).exists(), relative)

    def test_runtime_matrix_declares_minimum_and_linux_longbridge_is_explicitly_disabled(self) -> None:
        matrix = json.loads((self.root / "packaging/runtime/runtime-matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(matrix["python"], {"implementation": "cpython", "requires": ">=3.12"})
        self.assertEqual({target["id"] for target in matrix["targets"]}, {
            "macos-arm64-cp312", "macos-x86_64-cp312", "windows-amd64-cp312", "linux-amd64-glibc235-cp312",
        })
        linux = next(target for target in matrix["targets"] if target["os"] == "linux")
        self.assertEqual(linux["minimum_libc_version"], "2.35")
        self.assertFalse(linux["capabilities"]["longbridge"])

    def test_runtime_packaging_has_no_github_actions_owner(self) -> None:
        delivery = json.loads((self.root / "packaging/delivery-config.json").read_text(encoding="utf-8"))
        configured = delivery["environments"]["production"]["supported_runtime_targets"]
        matrix = json.loads((self.root / "packaging/runtime/runtime-matrix.json").read_text(encoding="utf-8"))
        self.assertTrue(configured)
        self.assertEqual(len(configured), len(set(configured)))
        self.assertTrue(set(configured).issubset({item["id"] for item in matrix["targets"]}))
        self.assertFalse((self.root / ".github/workflows/runtime.yml").exists())
        self.assertFalse((self.root / ".github/workflows/runtime-native-acceptance.yml").exists())
        for script in ("build_runtime.py", "ci_stage_runtime.py", "generate_sbom.py", "slim_prefix.py", "update_dependency_locks.py", "validate_prefix.py"):
            arguments = [sys.executable, "-S", str(self.root / "packaging" / "runtime" / script), "--help"]
            result = subprocess.run(
                arguments,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_runtime_dependency_locks_are_reviewed_inputs_not_post_install_freeze(self) -> None:
        lock_root = self.root / "packaging" / "runtime" / "locks"
        authority = json.loads((lock_root / "LOCKS.json").read_text(encoding="utf-8"))
        self.assertEqual(authority["schema"], "algorover-runtime-dependency-locks-v1")
        self.assertEqual(set(authority["products"]), {"live"})
        self.assertEqual(authority["python_version"], "3.12.13")
        self.assertEqual(authority["uv_version"], "0.11.18")
        for product, product_item in authority["products"].items():
            requirements = self.root / product_item["input_path"]
            self.assertEqual(
                product_item["input_sha256"],
                f"sha256:{hashlib.sha256(requirements.read_bytes()).hexdigest()}",
            )
            for target_id, item in product_item["targets"].items():
                lock = lock_root / item["path"]
                self.assertEqual(item["path"], f"{product}/{target_id}.txt")
                self.assertEqual(item["sha256"], f"sha256:{hashlib.sha256(lock.read_bytes()).hexdigest()}")
                source = lock.read_text(encoding="utf-8")
                self.assertIn("--hash=sha256:", source)
                self.assertNotIn("nautilus-trader==", source)
                self.assertEqual("longbridge==" in source, not target_id.startswith("linux-"))
        stage = (self.root / "packaging" / "runtime" / "ci_stage_runtime.py").read_text(encoding="utf-8")
        self.assertIn('"--require-hashes"', stage)
        self.assertIn('"--no-deps"', stage)
        self.assertNotIn('"freeze"', stage)

    def test_runtime_slimming_keeps_python_and_runtime_modules_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            prefix = Path(temporary) / "runtime" / "python"
            executable = prefix / ("python.exe" if __import__("os").name == "nt" else "bin/python3")
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"python")
            site = prefix / ("Lib/site-packages" if __import__("os").name == "nt" else "lib/python3.12/site-packages")
            (site / "numpy" / "tests").mkdir(parents=True)
            (site / "numpy" / "tests" / "fixture.bin").write_bytes(b"large-test")
            (site / "numpy" / "runtime.py").write_text("value = 1\n", encoding="utf-8")
            (prefix / "include").mkdir()
            (prefix / "include" / "Python.h").write_text("header", encoding="utf-8")
            command_root = prefix / "Scripts" if __import__("os").name == "nt" else executable.parent
            command_root.mkdir(parents=True, exist_ok=True)
            extra_command = command_root / ("pip.exe" if __import__("os").name == "nt" else "pip")
            extra_command.write_text("pip", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    str(self.root / "packaging" / "runtime" / "slim_prefix.py"),
                    "--prefix",
                    str(prefix),
                    "--product",
                    "live",
                ],
                check=True,
                text=True,
                stdout=subprocess.PIPE,
            )
            report = json.loads(result.stdout)
            self.assertIn("include", report["removed_paths"])
            self.assertTrue(executable.is_file())
            self.assertTrue((site / "numpy" / "runtime.py").is_file())
            self.assertFalse((site / "numpy" / "tests").exists())
            self.assertFalse(extra_command.exists())
            launcher_root = prefix / ("Scripts" if __import__("os").name == "nt" else "bin")
            suffix = ".cmd" if __import__("os").name == "nt" else ""
            for name in ("algorover", "algorover-runtime-host"):
                launcher = launcher_root / f"{name}{suffix}"
                self.assertTrue(launcher.is_file())
                self.assertNotIn(str(prefix), launcher.read_text(encoding="utf-8"))
                if __import__("os").name != "nt":
                    subprocess.run(["/bin/sh", "-n", str(launcher)], check=True)

    def test_mcp_apps_have_structured_sources_and_built_self_contained_resources(self) -> None:
        app = self.root / "apps" / "mcp-app"
        kit = self.root / "apps" / "ui-kit"
        self.assertTrue((app / "package.json").is_file())
        views = app / "src" / "views"
        onboarding_source = (views / "onboarding" / "OnboardingCard.tsx").read_text(encoding="utf-8")
        confirmation_source = (views / "confirmation" / "ConfirmationCard.tsx").read_text(encoding="utf-8")
        search_source = (views / "search-results" / "SearchResultsCard.tsx").read_text(encoding="utf-8")
        dashboard_action = (app / "src" / "components" / "DashboardAction.tsx").read_text(encoding="utf-8")
        recommendation_source = (kit / "src" / "recommendation" / "RecommendationCard.tsx").read_text(encoding="utf-8")
        # Each card is one Vite entry built to one self-contained page (ADR 0021).
        for name in ("onboarding", "confirmation", "search-results"):
            self.assertIn('src="./main.tsx"', (views / name / "index.html").read_text(encoding="utf-8"))
        # The Host keeps the questionnaire and runs the recommendation (ADR 0020).
        self.assertIn('"algorover_view_act"', onboarding_source)
        self.assertNotIn("algorover_strategy_recommend", onboarding_source)
        self.assertIn('"algorover_result_state"', confirmation_source)
        self.assertIn("strategies.map", search_source)
        self.assertNotIn("fallbacks", search_source)
        self.assertIn("DashboardAction", search_source)
        self.assertIn("RecommendationCard", onboarding_source)
        self.assertIn("algorover_dashboard_open", dashboard_action)
        self.assertNotIn("slice(0, 3)", search_source)
        self.assertNotIn("sendUserMessage", search_source)
        # The shared kit is presentation only: no Host, MCP or Dashboard API calls.
        for source in (kit / "src").rglob("*.ts*"):
            self.assertNotRegex(source.read_text(encoding="utf-8"), r"callServerTool|callOperation|fetch\(|algorover_", source.name)
        self.assertNotIn("innerHTML", onboarding_source + confirmation_source + search_source + recommendation_source + dashboard_action)

    def test_manifest_capabilities_remove_operations_before_dispatch(self) -> None:
        registry = first_operation_registry()
        application = RuntimeApplication(
            registry=registry,
            bindings={"backtest.start": _CatalogBinding("backtest")},
            available_capabilities=set(),
        )
        backtest = next(
            item for item in registry.payload.operations if item.id == "backtest.run.start"
        )
        with self.assertRaises(ContractError) as unavailable:
            application.get_tools(
                RuntimeProfile.LIVE,
                (backtest.id,),
                include_output_schema=False,
            )
        self.assertEqual(getattr(unavailable.exception, "code", None), "operation_unavailable")

    def test_products_run_in_the_host_without_a_worker_package(self) -> None:
        self.assertFalse((self.root / "python" / "algorover-worker").exists())
        self.assertFalse((self.root / "contracts" / "worker-ipc").exists())
        self.assertTrue((self.root / "apps" / "algorover-host" / "src" / "algorover_runtime_host" / "products" / "__init__.py").is_file())

    def test_unified_runtime_installs_algorover_core_once(self) -> None:
        import tomllib

        live = tomllib.loads((self.root / "python" / "algorover-live" / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("algorover-core==0.1.0", live["project"]["dependencies"])
        self.assertIn(
            "algorover-backtest-core[reporting]==0.1.0",
            live["project"]["dependencies"],
        )
        self.assertNotIn("force-include", live.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {}))

    def test_runtime_stages_backtest_core_distribution_once_with_identity(self) -> None:
        source = (self.root / "packaging/runtime/ci_stage_runtime.py").read_text(encoding="utf-8")
        self.assertEqual(source.count('("algorover-backtest-core", "algorover-backtest-core")'), 1)
        self.assertIn('"backtest_core_wheel": backtest_core_identity', source)
        self.assertIn('"algorover_backtest_core"', source)

if __name__ == "__main__":
    unittest.main()
