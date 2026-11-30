from __future__ import annotations

from contextlib import redirect_stderr
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from packaging import build_delivery
from packaging.build_delivery import (
    build,
    canonical,
    digest_bytes,
    ensure_marketplace_registration,
    github_upload,
    local_plugin_version,
    platform_artifact,
    r2_upload,
    release_delivery,
    verify_delivery,
    local_delivery,
    local_product_delivery,
)
from packaging.versioning import product_version
from packaging.runtime.installation_layout import RESOLVER_MODULE, RESOLVER_SOURCE


TARGETS = (
    ("macos-arm64-cp312", "macos", "arm64"),
    ("macos-x86_64-cp312", "macos", "amd64"),
    ("windows-amd64-cp312", "windows", "amd64"),
    ("linux-amd64-glibc235-cp312", "linux", "amd64"),
)


class BuildDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        # Releases read the public production channel; tests serve it from memory.
        self.published: dict[str, bytes] = {}
        read = patch.object(build_delivery.release_carry_over, "read_published", side_effect=lambda url, _limit: self.published.get(url))
        size = patch.object(build_delivery.release_carry_over, "published_archive_size", side_effect=lambda url: len(self.published[url]) if url in self.published else None)
        read.start(); size.start()
        self.addCleanup(read.stop); self.addCleanup(size.stop)

    def publish(self, delivery: Path) -> None:
        """Mirror a reviewed delivery root as if r2-upload had completed."""
        base_url = json.loads((delivery / "deployment.json").read_text())["base_url"]
        for path in (delivery / "repository").rglob("*"):
            if path.is_file():
                self.published[f"{base_url}/{path.relative_to(delivery / 'repository').as_posix()}"] = path.read_bytes()

    def test_plugin_migration_preserves_other_settings_and_is_idempotent(self) -> None:
        original = ('# user settings\nmodel = "example"\n'
                    '[plugins."algorover@algorover-live-dev"]\nenabled = true # old\n'
                    '[plugins."algorover-research@algorover-research-dev"]\nenabled = true\n'
                    '[plugins."algorover-research-local@algorover-local-research"]\nenabled = true\n'
                    # The hosted Research plugin belongs to another repository and stays enabled.
                    '[plugins."algorover-research@algorover-research"]\nenabled = true\n'
                    '[plugins."algorover@algorover-refactoring"]\nenabled = true\n'
                    '[plugins."algorover-local@algorover-local-live"]\nenabled = true\n'
                    '[plugins."unrelated@custom"]\nenabled = true\n')
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_text(original)
            with self.assertRaisesRegex(SystemExit, "Retired AlgoRover"):
                build_delivery.check_codex_plugins(config=config)
            self.assertEqual(config.read_text(), original)
            result = build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(result["disabled_plugins"], [
                "algorover-research-local@algorover-local-research",
                "algorover-research@algorover-research-dev",
                "algorover@algorover-live-dev",
            ])
            self.assertEqual(Path(result["backup"]).read_text(), original)
            self.assertEqual(config.read_text(), original.replace('enabled = true # old', 'enabled = false # old').replace(
                '[plugins."algorover-research@algorover-research-dev"]\nenabled = true',
                '[plugins."algorover-research@algorover-research-dev"]\nenabled = false').replace(
                '[plugins."algorover-research-local@algorover-local-research"]\nenabled = true',
                '[plugins."algorover-research-local@algorover-local-research"]\nenabled = false'))
            again = build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(again["disabled_plugins"], [])
            self.assertIsNone(again["backup"])

    def test_plugin_conflict_does_not_choose_source_or_partially_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            original = ('[plugins."algorover@algorover-live-dev"]\nenabled = true\n'
                        '[plugins."algorover@first"]\nenabled = true\n'
                        '[plugins."algorover@second"]\nenabled = true\n')
            config.write_text(original)
            with self.assertRaisesRegex(SystemExit, "Conflicting enabled AlgoRover"):
                build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(config.read_text(), original)
            self.assertEqual(list(config.parent.iterdir()), [config])

    def test_plugin_migration_handles_missing_enabled_and_disabled_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_text("[plugins.'algorover@algorover-dev']\n# legacy\n"
                              '[plugins."algorover@first"]\nenabled = false\n'
                              '[plugins."algorover@second"]\nenabled = true\n')
            result = build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(result["disabled_plugins"], ["algorover@algorover-dev"])
            self.assertIn("enabled = false\n# legacy", config.read_text())

    def test_plugin_migration_rejects_unfamiliar_layout_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            original = '[plugins]\n"algorover@algorover-live-dev" = {enabled = true}\n'
            config.write_text(original)
            with self.assertRaisesRegex(SystemExit, "Unsupported Codex configuration layout"):
                build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(config.read_text(), original)

    def test_plugin_check_respects_codex_home_and_missing_config(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict(build_delivery.os.environ, {"CODEX_HOME": temporary}):
                self.assertTrue(build_delivery.check_codex_plugins()["valid"])
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_plugin_migration_preserves_crlf_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            original = b'[plugins."algorover@algorover-live-dev"]\r\nenabled = true # keep\r\n'
            config.write_bytes(original)
            build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(config.read_bytes(), original.replace(b'true', b'false'))

    def test_plugin_migration_failed_replace_preserves_original_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            original = b'[plugins."algorover@algorover-live-dev"]\nenabled = true\n'
            config.write_bytes(original)
            with patch.object(build_delivery.os, "replace", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    build_delivery.check_codex_plugins(config=config, migrate=True)
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(list(config.parent.glob('.config.algorover-*')), [])
            backups = list(config.parent.glob('config.algorover-backup-*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), original)

    def test_installed_plugin_rejects_old_version_and_changed_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            staged, installed = Path(temporary) / "staged", Path(temporary) / "installed"
            for root in (staged, installed):
                (root / ".codex-plugin").mkdir(parents=True)
                (root / ".codex-plugin/plugin.json").write_text('{"version":"1.2.7"}')
                (root / ".mcp.json").write_text('{"mcpServers":{"algorover-live-local":{}}}')
                (root / "delivery.json").write_text('{"environment":"local"}')
            build_delivery.validate_installed_plugin(installed, staged, "1.2.7")
            (staged / "resolver.mjs").write_text("current resolver")
            (installed / "resolver.mjs").write_text("stale resolver")
            with self.assertRaisesRegex(SystemExit, "resolver.mjs"):
                build_delivery.validate_installed_plugin(installed, staged, "1.2.7")
            (installed / "resolver.mjs").write_text("current resolver")
            with self.assertRaisesRegex(SystemExit, "version differs"):
                build_delivery.validate_installed_plugin(installed, staged, "1.2.5")
            for relative in (".codex-plugin/plugin.json", ".mcp.json", "delivery.json"):
                old = (installed / relative).read_bytes()
                (installed / relative).write_text('{"environment":"production"}')
                with self.assertRaisesRegex(SystemExit, "differs from staged"):
                    build_delivery.validate_installed_plugin(installed, staged, "1.2.7")
                (installed / relative).write_bytes(old)

    def test_github_upload_targets_only_the_two_public_live_plugin_repositories(self) -> None:
        self.assertEqual(build_delivery.GITHUB_PLUGIN_REPOSITORIES, {
            "live": {
                "openai": "git@github.com:algorover/algorover-openai-live.git",
                "claude": "git@github.com:algorover/algorover-claude-live.git",
            },
        })

    def test_single_local_entry_builds_live_then_starts_environment(self) -> None:
        args = type("Args", (), {"plugin_cachebuster": "test", "managed_python": None, "uv_cache": None, "reuse_dashboard_deps": True})()
        order: list[str] = []
        with patch("packaging.build_delivery.local_product_delivery", side_effect=lambda product_args: order.append(product_args.product)) as build_product, patch("packaging.build_delivery.stop_orphan_local_session", side_effect=lambda: order.append("stop")) as stop_session, patch("packaging.build_delivery.os.execv", side_effect=OSError("stop")) as launch, patch("packaging.build_delivery.subprocess.call", side_effect=OSError("stop")) as windows_launch:
            with self.assertRaisesRegex(OSError, "stop"):
                local_delivery(args)
        self.assertEqual(order, ["stop", "live"])
        stop_session.assert_called_once()
        self.assertEqual([call.args[0].product for call in build_product.call_args_list], ["live"])
        if os.name == "nt":
            windows_launch.assert_called_once()
            launch.assert_not_called()
        else:
            launch.assert_called_once()
            windows_launch.assert_not_called()

    def test_windows_exclusive_bind_is_an_occupied_channel_port(self) -> None:
        self.assertTrue(build_delivery.channel_port_unavailable(OSError(errno.EADDRINUSE, "in use")))
        self.assertFalse(build_delivery.channel_port_unavailable(OSError(errno.EACCES, "denied")))
        self.assertTrue(build_delivery.channel_port_unavailable(OSError(13, "forbidden", None, 10013)))

    def test_unchanged_local_delivery_skips_build_but_repairs_missing_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            args = type("Args", (), {
                "product": "live", "output": output, "base_url": None, "target_id": None,
                "plugin_cachebuster": None, "managed_python": None, "uv_cache": None,
                "reuse_dashboard_deps": True, "manifest": None, "archive": None,
            })()
            build_delivery.atomic_json(output / "build-report.json", {
                "schema": "algorover-functional-delivery-report-v1", "product": "live",
                "local_input_fingerprint": "inputs", "local_target_id": "windows-amd64-cp312",
                "channel_url": "http://127.0.0.1:8765/live/channels/local.json",
            })
            with patch.object(build_delivery, "local_input_fingerprint", return_value="inputs"), patch.object(
                build_delivery, "selected_target_id", return_value="windows-amd64-cp312"
            ), patch.object(build_delivery, "verify_delivery"), patch.object(
                build_delivery, "build"
            ) as build_runtime, patch.object(build_delivery, "install_local", return_value=0) as install:
                self.assertEqual(local_product_delivery(args), 0)
                build_runtime.assert_not_called()
                install.assert_called_once()

    def test_local_fingerprint_ignores_generated_files_and_tracks_shared_ui(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ui = root / "apps/ui-kit/src/index.ts"
            ui.parent.mkdir(parents=True)
            ui.write_text("export const value = 1", encoding="utf-8")
            core = root / "vendor/algorover-backtest-core"
            core.mkdir(parents=True)
            def git_result(command, **kwargs):
                return subprocess.CompletedProcess(command, 0, stdout="" if "status" in command else "a" * 40)
            with patch.object(build_delivery, "ROOT", root), patch.object(
                build_delivery.subprocess, "run", side_effect=git_result
            ):
                before = build_delivery.local_input_fingerprint("live")
                generated = root / "python/algorover-live/src/algorover/ui_assets/app/index.html"
                generated.parent.mkdir(parents=True)
                generated.write_text("built bundle", encoding="utf-8")
                self.assertEqual(build_delivery.local_input_fingerprint("live"), before)
                ui.write_text("export const value = 2", encoding="utf-8")
                self.assertNotEqual(build_delivery.local_input_fingerprint("live"), before)

    def test_local_product_releases_assembly_and_runs_guarded_gc_before_install(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            args = type("Args", (), {
                "product": "live", "output": output, "base_url": None, "target_id": None,
                "plugin_cachebuster": "test", "managed_python": None, "uv_cache": None,
                "reuse_dashboard_deps": True, "manifest": None, "archive": None,
            })()
            bootstrap = output / "marketplace/plugins/algorover-live/bootstrap.mjs"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text("bootstrap", encoding="utf-8")
            runtime_home = output / ".installed-runtime"
            pointer = runtime_home / "runtime/current.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text(json.dumps({
                "schema": "algorover-runtime-pointer-v1",
                "current_runtime_id": "sha256:" + "a" * 64,
                "previous_runtime_id": None,
            }), encoding="utf-8")
            staging = output / "staging-build"
            staging.mkdir()
            (staging / "attempt").mkdir()
            with patch.dict(os.environ, {"ALGOROVER_LIVE_RUNTIME_HOME": str(runtime_home)}), patch("packaging.build_delivery.build"), patch("packaging.build_delivery.install_local", return_value=0), patch("packaging.build_delivery.subprocess.run") as run, patch.object(build_delivery, "platform_build_root", return_value=staging):
                self.assertEqual(local_product_delivery(args), 0)
            command = run.call_args.args[0]
            self.assertIn("gc", command)
            self.assertEqual(command[1], str(build_delivery.BOOTSTRAP))
            self.assertEqual(command[command.index("--force") + 1], "yes")
            self.assertEqual(command[command.index("--runtime-home") + 1], str(runtime_home.resolve()))
            self.assertEqual(command[command.index("--maximum-releases") + 1], "2")
            self.assertFalse(staging.exists())
            self.assertFalse((output / ".build").exists())

    def test_local_gc_removes_cached_runtime_metadata_before_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            args = type("Args", (), {
                "product": "live", "output": output, "base_url": None, "target_id": None,
                "plugin_cachebuster": "test", "managed_python": None, "uv_cache": None,
                "reuse_dashboard_deps": True, "manifest": None, "archive": None,
            })()
            bootstrap = output / "marketplace/plugins/algorover-live/bootstrap.mjs"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text("cached bootstrap", encoding="utf-8")
            runtime_home = output / ".installed-runtime"
            releases = runtime_home / "runtime/releases"
            releases.mkdir(parents=True)
            (releases / ".DS_Store").write_bytes(b"finder metadata")
            stages = runtime_home / "plugins/stages"
            stages.mkdir(parents=True)
            (stages / "Thumbs.db").write_bytes(b"explorer metadata")
            pointer = runtime_home / "runtime/current.json"
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(json.dumps({
                "schema": "algorover-runtime-pointer-v1",
                "current_runtime_id": "sha256:" + "a" * 64,
                "previous_runtime_id": None,
            }), encoding="utf-8")
            with patch.dict(os.environ, {"ALGOROVER_LIVE_RUNTIME_HOME": str(runtime_home)}), patch("packaging.build_delivery.build"), patch("packaging.build_delivery.install_local", return_value=0), patch("packaging.build_delivery.subprocess.run"), patch.object(build_delivery, "platform_build_root", return_value=output / "staging-build"):
                self.assertEqual(local_product_delivery(args), 0)
            self.assertFalse((releases / ".DS_Store").exists())
            self.assertFalse((stages / "Thumbs.db").exists())

    def test_local_gc_migrates_legacy_runtime_pointer_before_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            bootstrap = output / "marketplace/plugins/algorover-live/bootstrap.mjs"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text("bootstrap", encoding="utf-8")
            runtime_home = output / ".installed-runtime"
            pointer = runtime_home / "runtime/current.json"
            pointer.parent.mkdir(parents=True)
            current = "sha256:" + "ab" * 32
            previous = "sha256:" + "cd" * 32
            pointer.write_text(json.dumps({
                "current_runtime_id": current,
                "previous_runtime_id": previous,
                "schema": "edgepilot-runtime-pointer-v1",
            }), encoding="utf-8")
            environment = {
                "live_dashboard_port": 19797,
                "marketplace_origin": "http://127.0.0.1:18080",
            }
            with patch.dict(os.environ, {"ALGOROVER_LIVE_RUNTIME_HOME": str(runtime_home)}), patch("packaging.build_delivery.subprocess.run") as run:
                build_delivery.garbage_collect_local_runtime(output, "live", environment)
            run.assert_called_once()
            migrated = json.loads(pointer.read_text(encoding="utf-8"))
            self.assertEqual(migrated, {
                "schema": "algorover-runtime-pointer-v1",
                "current_runtime_id": current,
                "previous_runtime_id": previous,
            })

    def test_local_gc_leaves_unrecognized_runtime_pointer_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            bootstrap = output / "marketplace/plugins/algorover-live/bootstrap.mjs"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text("bootstrap", encoding="utf-8")
            runtime_home = output / ".installed-runtime"
            pointer = runtime_home / "runtime/current.json"
            pointer.parent.mkdir(parents=True)
            original = json.dumps({
                "schema": "edgepilot-runtime-pointer-v1",
                "current_runtime_id": "not-a-digest",
                "previous_runtime_id": None,
            })
            pointer.write_text(original, encoding="utf-8")
            environment = {
                "live_dashboard_port": 19797,
                "marketplace_origin": "http://127.0.0.1:18080",
            }
            with patch.dict(os.environ, {"ALGOROVER_LIVE_RUNTIME_HOME": str(runtime_home)}), patch("packaging.build_delivery.subprocess.run"):
                build_delivery.garbage_collect_local_runtime(output, "live", environment)
            self.assertEqual(pointer.read_text(encoding="utf-8"), original)

    def test_local_gc_is_skipped_before_first_runtime_pointer_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            bootstrap = output / "marketplace/plugins/algorover-live/bootstrap.mjs"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text("bootstrap", encoding="utf-8")
            with patch.dict(os.environ, {"ALGOROVER_LIVE_RUNTIME_HOME": str(output / ".installed-runtime")}), patch("packaging.build_delivery.subprocess.run") as run:
                build_delivery.garbage_collect_local_runtime(output, "live", {
                    "live_dashboard_port": 19797,
                    "marketplace_origin": "http://127.0.0.1:18080",
                })
            run.assert_not_called()

    def test_prewarm_applies_explicit_local_environment_without_default_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "resolver.mjs").write_text("", encoding="utf-8")
            completed = subprocess.CompletedProcess(
                [],
                0,
                stdout=(
                    '{"result":{"serverInfo":{"runtimeId":"sha256:' + ('a' * 64) + '"}}}\n'
                    '{"result":{"tools":[' + ','.join('{}' for _ in range(18)) + ']}}\n'
                ),
                stderr="",
            )
            with patch.object(build_delivery.subprocess, "run", return_value=completed) as run:
                build_delivery.prewarm_plugin(
                    root,
                    "live",
                    plugin_state_root=root / "runtime" / "plugins",
                    environment_overrides={
                        "ALGOROVER_ENV": "local",
                        "ALGOROVER_LIVE_DASHBOARD_PORT": "19797",
                    },
                )
            environment = run.call_args.kwargs["env"]
            self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(environment["ALGOROVER_PLUGIN_STATE_ROOT"], str(root / "runtime" / "plugins"))
            self.assertEqual(environment["ALGOROVER_ENV"], "local")
            self.assertEqual(environment["ALGOROVER_LIVE_DASHBOARD_PORT"], "19797")
            self.assertEqual(run.call_args.args[0][-1], "live")

    def test_prewarm_accepts_current_live_cold_inventory_without_runtime_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "resolver.mjs").write_text("", encoding="utf-8")
            completed = subprocess.CompletedProcess(
                [],
                0,
                stdout=(
                    '{"result":{"serverInfo":{}}}\n'
                    '{"result":{"tools":[' + ','.join('{}' for _ in range(12)) + ']}}\n'
                ),
                stderr="",
            )
            with patch.object(build_delivery.subprocess, "run", return_value=completed):
                result = build_delivery.prewarm_plugin(
                    root,
                    "live",
                    expected_tools=12,
                )

            self.assertIsNone(result["runtime_id"])
            self.assertEqual(result["tools"], 12)

    def test_prewarm_accepts_current_live_ready_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "resolver.mjs").write_text("", encoding="utf-8")
            completed = subprocess.CompletedProcess(
                [],
                0,
                stdout=(
                    '{"result":{"serverInfo":{"runtimeId":"sha256:' + ('a' * 64) + '"}}}\n'
                    '{"result":{"tools":[' + ','.join('{}' for _ in range(18)) + ']}}\n'
                ),
                stderr="",
            )
            with patch.object(build_delivery.subprocess, "run", return_value=completed):
                result = build_delivery.prewarm_plugin(root, "live")

            self.assertEqual(result["runtime_id"], "sha256:" + "a" * 64)
            self.assertEqual(result["tools"], 18)

    def test_install_local_prewarms_current_live_cold_and_ready_inventories(self) -> None:
        class FakeServer:
            def serve_forever(self) -> None:
                return None

            def shutdown(self) -> None:
                return None

            def server_close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "marketplace/plugins/algorover-live"
            installed = root / "installed-plugin"
            runtime_home = root / "installed-runtime"
            staged.mkdir(parents=True)
            installed.mkdir()
            (installed / "bootstrap.mjs").write_text("", encoding="utf-8")
            (root / "repository").mkdir()
            marketplace_file = root / "marketplace/.agents/plugins/marketplace.json"
            marketplace_file.parent.mkdir(parents=True)
            marketplace_file.write_text(
                json.dumps({"name": "algorover-local-live"}),
                encoding="utf-8",
            )
            runtime_id = "sha256:" + "a" * 64
            (root / "build-report.json").write_text(json.dumps({
                "product": "live",
                "marketplace_name": "algorover-local-live",
                "channel_url": "http://127.0.0.1:8765/live/channels/local.json",
                "release_version": "1.2.20",
                "runtime_id": runtime_id,
            }), encoding="utf-8")
            updated = subprocess.CompletedProcess([], 0, stdout=json.dumps({
                "runtime_id": runtime_id,
                "host": {"runtimeId": runtime_id},
            }), stderr="")
            warmup_results = [
                {"profile": "live", "runtime_id": None, "tools": 12},
                {"profile": "live", "runtime_id": runtime_id, "tools": 18},
            ]
            with (
                patch.object(build_delivery, "ThreadingHTTPServer", return_value=FakeServer()),
                patch.object(build_delivery, "ensure_marketplace_registration", return_value={"alreadyConfigured": True}),
                patch.object(build_delivery, "run_codex", return_value={
                    "installedPath": str(installed),
                    "version": "1.2.20+codex.test",
                }),
                patch.object(build_delivery, "validate_installed_plugin"),
                patch.object(build_delivery, "check_codex_plugins", return_value={"valid": True}),
                patch.object(build_delivery, "local_runtime_home", return_value=runtime_home),
                patch.object(build_delivery, "prewarm_plugin", side_effect=warmup_results) as prewarm,
                patch.object(build_delivery.subprocess, "run", return_value=updated) as update_run,
                patch("builtins.print") as output,
            ):
                self.assertEqual(
                    build_delivery.install_local(type("Args", (), {"root": root})()),
                    0,
                )

            self.assertTrue(all(
                "stop_local_runtime.py" not in " ".join(map(str, call.args[0]))
                for call in update_run.call_args_list
            ))
            self.assertEqual(prewarm.call_count, 2)
            self.assertEqual(prewarm.call_args_list[0].args, (installed.resolve(), "live"))
            self.assertEqual(prewarm.call_args_list[0].kwargs["expected_tools"], 12)
            self.assertEqual(prewarm.call_args_list[1].args, (installed.resolve(), "live"))
            self.assertNotIn("expected_tools", prewarm.call_args_list[1].kwargs)
            report = json.loads(output.call_args.args[0])
            self.assertEqual(report["cold_ready_bridge"]["tools"], 12)
            self.assertEqual(report["profile"]["tools"], 18)

    def test_install_local_stops_the_previous_runtime_when_the_switch_is_blocked(self) -> None:
        class FakeServer:
            def serve_forever(self) -> None:
                return None

            def shutdown(self) -> None:
                return None

            def server_close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            installed = root / "installed-plugin"
            installed.mkdir()
            (installed / "bootstrap.mjs").write_text("", encoding="utf-8")
            (root / "repository").mkdir()
            marketplace_file = root / "marketplace/.agents/plugins/marketplace.json"
            marketplace_file.parent.mkdir(parents=True)
            marketplace_file.write_text(json.dumps({"name": "algorover-local-live"}), encoding="utf-8")
            runtime_id = "sha256:" + "a" * 64
            (root / "build-report.json").write_text(json.dumps({
                "product": "live",
                "marketplace_name": "algorover-local-live",
                "channel_url": "http://127.0.0.1:8765/live/channels/local.json",
                "release_version": "1.2.20",
                "runtime_id": runtime_id,
            }), encoding="utf-8")
            blocked = subprocess.CompletedProcess([], 0, stdout=json.dumps({
                "state": "awaiting_confirmation",
                "switch": {"runtime_id": "sha256:" + "b" * 64, "jobs": [{"kind": "trading", "job_ref": "trading_service"}]},
            }), stderr="")
            ready = subprocess.CompletedProcess([], 0, stdout=json.dumps({
                "runtime_id": runtime_id, "host": {"runtimeId": runtime_id},
            }), stderr="")
            calls: list[list[str]] = []

            def run_command(command, **kwargs):
                recorded = [str(part) for part in command]
                calls.append(recorded)
                if any(part.endswith("stop_local_runtime.py") for part in recorded):
                    return subprocess.CompletedProcess(command, 0)
                updates = [item for item in calls if not any(part.endswith("stop_local_runtime.py") for part in item)]
                return blocked if len(updates) == 1 else ready

            with (
                patch.object(build_delivery, "ThreadingHTTPServer", return_value=FakeServer()),
                patch.object(build_delivery, "ensure_marketplace_registration", return_value={"alreadyConfigured": True}),
                patch.object(build_delivery, "run_codex", return_value={"installedPath": str(installed), "version": "1.2.20+codex.test"}),
                patch.object(build_delivery, "validate_installed_plugin"),
                patch.object(build_delivery, "check_codex_plugins", return_value={"valid": True}),
                patch.object(build_delivery, "local_runtime_home", return_value=root / "installed-runtime"),
                patch.object(build_delivery, "prewarm_plugin", side_effect=[
                    {"profile": "live", "runtime_id": None, "tools": 9},
                    {"profile": "live", "runtime_id": runtime_id, "tools": 15},
                ]),
                patch.object(build_delivery.subprocess, "run", side_effect=run_command),
                patch("builtins.print"),
            ):
                self.assertEqual(build_delivery.install_local(type("Args", (), {"root": root, "force": True})()), 0)

            stop_calls = [call for call in calls if any(part.endswith("stop_local_runtime.py") for part in call)]
            self.assertEqual(len(stop_calls), 1)
            self.assertIn("--force", stop_calls[0])
            self.assertEqual(sum("update" in call for call in calls), 2)

    def test_prewarm_current_resolver_from_staged_local_plugin(self) -> None:
        from packaging.versioning import stage_plugin

        completed = subprocess.run(
            [sys.executable, "-S", "-c",
             "from algorover_runtime_host.mcp.adapter import _tool_manifest; print(len(_tool_manifest()))"],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(build_delivery.HOST_SOURCES)},
            capture_output=True, text=True, check=True, timeout=30,
        )
        host_tool_count = int(completed.stdout)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product, count = "live", 12
            self.assertEqual(build_delivery.COLD_RESOLVER_TOOLS, {product: count})
            self.assertEqual(build_delivery.READY_RESOLVER_TOOLS, {product: count + host_tool_count})
            plugin = stage_plugin(
                build_delivery.ROOT / "plugins" / f"algorover-{product}",
                root / product,
                product=product,
                version=product_version(product),
                channel_url=f"http://127.0.0.1:1/{product}/channels/local.json",
                marketplace_origin="http://127.0.0.1:18080",
                environment="local",
                runtime_bindings=[{"os": "linux", "arch": "amd64", "release_version": product_version(product), "runtime_id": "sha256:" + "a" * 64}],
            )
            result = build_delivery.prewarm_plugin(
                plugin, product,
                plugin_state_root=root / f"{product}-runtime" / "plugins",
                environment_overrides={
                    "ALGOROVER_ENV": "local",
                    "ALGOROVER_LIVE_STATE_ROOT": str(root / "live-state"),
                    "ALGOROVER_LIVE_DASHBOARD_PORT": "19797",
                    "ALGOROVER_MARKETPLACE_ORIGIN": "http://127.0.0.1:18080",
                },
                expected_tools=count,
            )
            self.assertEqual(result, {"profile": product, "runtime_id": None, "tools": count})

    def test_prewarm_ready_inventory_still_requires_runtime_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "resolver.mjs").write_text("", encoding="utf-8")
            completed = subprocess.CompletedProcess([], 0, stdout=(
                json.dumps({"result": {"serverInfo": {}}}) + "\n" +
                json.dumps({"result": {"tools": [{}] * 18}}) + "\n"
            ), stderr="")
            with patch.object(build_delivery.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(SystemExit, "did not initialize"):
                    build_delivery.prewarm_plugin(root, "live")

    def test_prewarm_rejects_wrong_tool_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "resolver.mjs").write_text("", encoding="utf-8")
            for count in (11, 13):
                with self.subTest(count=count):
                    completed = subprocess.CompletedProcess([], 0, stdout=(
                        json.dumps({"result": {"serverInfo": {}}}) + "\n" +
                        json.dumps({"result": {"tools": [{}] * count}}) + "\n"
                    ), stderr="")
                    with patch.object(build_delivery.subprocess, "run", return_value=completed):
                        with self.assertRaisesRegex(SystemExit, "tools instead of 12"):
                            build_delivery.prewarm_plugin(root, "live", expected_tools=12)

    def layout_archive(self, archive: Path, contents: bytes) -> list[dict[str, object]]:
        source = RESOLVER_SOURCE.read_bytes()
        member = "runtime/python/lib/python3.12/site-packages/" + RESOLVER_MODULE
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.write(RESOLVER_SOURCE, member)
            bundle.comment = contents
        return [{"path": member, "kind": "file", "size": len(source), "sha256": digest_bytes(source), "executable": False}]

    def candidate(self, root: Path, product: str, contents: bytes = b"runtime-archive") -> tuple[Path, Path]:
        archive = root / f"{product}-runtime.zip"
        files = self.layout_archive(archive, contents)
        payload = {
            "schema": "algorover-runtime-manifest-v1",
            "release_version": product_version(product),
            "archive_size": archive.stat().st_size,
            "archive_sha256": digest_bytes(archive.read_bytes()),
            "target": {"os": "macos", "arch": "arm64"},
            "python": {"version": "3.12.13", "abi": "cp312"},
            "profiles": [product],
            "files": files,
        }
        manifest = root / f"{product}-RUNTIME.json"
        manifest.write_text(json.dumps({"payload": payload}), encoding="utf-8")
        return manifest, archive

    def build_args(self, root: Path, product: str, manifest: Path, archive: Path):
        return type("Args", (), {
            "product": product,
            "output": root / "output",
            "manifest": manifest,
            "archive": archive,
            "version": product_version(product),
            "target_id": "macos-arm64-cp312",
            "base_url": "http://127.0.0.1:8765",
            "channel": "local",
            "plugin_cachebuster": "test-20260905-140000",
            "plugin_mode": "local",
            "marketplace_name": f"algorover-local-{product}",
            "marketplace_origin": "http://127.0.0.1:18080",
            "managed_python": None,
            "uv_cache": None,
            "reuse_dashboard_deps": False,
            "backtest_core_wheel": root / "algorover_backtest_core-0.1.0-py3-none-any.whl",
            "backtest_core_sha256": None,
            "backtest_core_source_identity": "git:" + "b" * 40,
        })()

    def staged_runtime_request(self, manifest: Path, archive: Path):
        def stage(command, **_kwargs):
            candidate = Path(command[command.index("--output") + 1])
            candidate.mkdir(parents=True)
            (candidate / "manifest-request.json").write_text(json.dumps({
                "payload": json.loads(manifest.read_text())["payload"],
                "archive_path": str(archive),
            }), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0)
        return stage

    def test_candidate_from_build_does_not_hide_source_changes_with_same_version_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live", b"cached-runtime")
            release = root / "output" / "repository" / "live" / "releases" / product_version("live") / "macos-arm64"
            release.mkdir(parents=True)
            (release / "RUNTIME.json").write_bytes(manifest.read_bytes())
            (release / "runtime.zip").write_bytes(archive.read_bytes())
            args = self.build_args(root, "live", manifest, archive)
            args.output = root / "output"
            candidate = args.output / ".build" / f"{args.target_id}-{args.version}"
            candidate.mkdir(parents=True)
            (candidate / "manifest-request.json").write_text(json.dumps({
                "payload": json.loads(manifest.read_text())["payload"], "archive_path": str(archive),
            }), encoding="utf-8")
            with patch.object(build_delivery.subprocess, "run", side_effect=self.staged_runtime_request(manifest, archive)) as run:
                _, reused_archive = build_delivery.candidate_from_build(args, args.output / ".build")
            run.assert_called_once()
            self.assertEqual(reused_archive, archive)
            command = run.call_args.args[0]
            self.assertNotEqual(Path(command[command.index("--output") + 1]), candidate)

    def test_failed_runtime_attempt_is_removed_without_touching_an_older_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live")
            args = self.build_args(root, "live", manifest, archive)
            build_root = root / "output" / ".build"
            older = build_root / f"{args.target_id}-{args.version}"
            older.mkdir(parents=True)
            (older / "stage").mkdir()

            def fail_stage(command, **_kwargs):
                candidate = Path(command[command.index("--output") + 1])
                candidate.mkdir(parents=True)
                (candidate / "stage").mkdir()
                raise subprocess.CalledProcessError(1, command)

            with patch.object(build_delivery.subprocess, "run", side_effect=fail_stage):
                with self.assertRaises(subprocess.CalledProcessError):
                    build_delivery.candidate_from_build(args, build_root)
            self.assertEqual(list(build_root.iterdir()), [older])
            self.assertTrue((older / "stage").is_dir())

    def test_candidate_forwards_explicit_backtest_core_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live", b"runtime")
            args = self.build_args(root, "live", manifest, archive)
            args.output = root / "output"
            args.backtest_core_wheel = root / "algorover_backtest_core-0.1.0-py3-none-any.whl"
            args.backtest_core_sha256 = "sha256:" + "a" * 64
            args.backtest_core_source_identity = "git:" + "b" * 40
            with patch.object(build_delivery.subprocess, "run", side_effect=self.staged_runtime_request(manifest, archive)) as run:
                build_delivery.candidate_from_build(args, args.output / ".build")
            command = run.call_args.args[0]
            for option, expected in (
                ("--backtest-core-wheel", str(args.backtest_core_wheel)),
                ("--backtest-core-sha256", args.backtest_core_sha256),
                ("--backtest-core-source-identity", args.backtest_core_source_identity),
            ):
                self.assertEqual(command[command.index(option) + 1], expected)

    def test_local_candidate_uses_submodule_wheel_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live", b"runtime")
            args = self.build_args(root, "live", manifest, archive)
            args.output = root / "output"
            args.backtest_core_wheel = None
            args.backtest_core_sha256 = None
            args.backtest_core_source_identity = None
            wheel = root / "auto.whl"
            wheel.write_bytes(b"wheel")
            resolved = (wheel, "sha256:" + "c" * 64, "git:" + "d" * 40)
            with (
                patch.dict(os.environ, {}, clear=False),
                patch.object(build_delivery, "resolve_local_backtest_core_wheel", return_value=resolved) as resolve,
                patch.object(build_delivery.subprocess, "run", side_effect=self.staged_runtime_request(manifest, archive)) as run,
            ):
                for key in (
                    "ALGOROVER_BACKTEST_CORE_WHEEL",
                    "ALGOROVER_BACKTEST_CORE_SHA256",
                    "ALGOROVER_BACKTEST_CORE_SOURCE_IDENTITY",
                ):
                    os.environ.pop(key, None)
                build_delivery.candidate_from_build(args, args.output / ".build")
            resolve.assert_called_once_with()
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("--backtest-core-wheel") + 1], str(wheel))
            self.assertEqual(command[command.index("--backtest-core-sha256") + 1], resolved[1])
            self.assertEqual(command[command.index("--backtest-core-source-identity") + 1], resolved[2])

    def test_resolve_local_backtest_core_rejects_missing_submodule(self) -> None:
        missing = Path(tempfile.mkdtemp()) / "missing-core"
        with patch.object(build_delivery, "BACKTEST_CORE_SUBMODULE", missing):
            with self.assertRaisesRegex(SystemExit, "vendor/algorover-backtest-core"):
                build_delivery.resolve_local_backtest_core_wheel()

    def test_resolve_local_backtest_core_rejects_dirty_submodule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            with (
                patch.object(build_delivery, "BACKTEST_CORE_SUBMODULE", source),
                patch.object(
                    build_delivery.subprocess,
                    "run",
                    return_value=type("Completed", (), {"stdout": " M pyproject.toml\n"})(),
                ),
            ):
                with self.assertRaisesRegex(SystemExit, "uncommitted changes"):
                    build_delivery.resolve_local_backtest_core_wheel()

    def test_platform_core_wheel_requires_the_product_gitlink(self) -> None:
        pinned = "f" * 40
        checkout = subprocess.CompletedProcess([], 0, f"160000 commit {pinned}\tvendor/algorover-backtest-core\n", "")
        submodule = subprocess.CompletedProcess([], 0, "b" * 40 + "\n", "")
        with patch.object(build_delivery.subprocess, "run", side_effect=[checkout, submodule]), patch.object(
            build_delivery, "resolve_local_backtest_core_wheel"
        ) as build_wheel:
            with self.assertRaisesRegex(SystemExit, "differs from product gitlink"):
                build_delivery.resolve_platform_backtest_core_wheel()
        build_wheel.assert_not_called()

    def test_platform_reuses_wheel_cached_for_the_pinned_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pinned = "f" * 40
            cached = root / ".local" / "wheels" / pinned / build_delivery.BACKTEST_CORE_WHEEL_NAME
            cached.parent.mkdir(parents=True)
            cached.write_bytes(b"reviewed wheel")
            (cached.parent / "source-identity").write_text(f"git:{pinned}\n", encoding="utf-8")
            completed = [
                subprocess.CompletedProcess([], 0, f"160000 commit {pinned}\tvendor/algorover-backtest-core\n", ""),
                subprocess.CompletedProcess([], 0, pinned + "\n", ""),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            with patch.object(build_delivery, "ROOT", root), patch.object(
                build_delivery.subprocess, "run", side_effect=completed
            ), patch.object(build_delivery, "resolve_local_backtest_core_wheel") as build_wheel:
                wheel, digest, identity = build_delivery.resolve_platform_backtest_core_wheel()
            self.assertEqual((wheel, digest, identity), (cached, build_delivery.digest_file(cached), f"git:{pinned}"))
            build_wheel.assert_not_called()

    def test_platform_without_core_flags_prepares_and_forwards_pinned_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live")
            args = self.build_args(root, "live", manifest, archive)
            args.manifest = args.archive = None
            args.backtest_core_wheel = args.backtest_core_sha256 = args.backtest_core_source_identity = None
            wheel = root / "algorover_backtest_core-0.1.0-py3-none-any.whl"
            identity = (wheel, "sha256:" + "a" * 64, "git:" + "b" * 40)
            candidate = build_delivery.functional_manifest(json.loads(manifest.read_text()), args.version)
            with patch.object(build_delivery, "current_target_id", return_value="macos-arm64-cp312"), patch.object(
                build_delivery, "resolve_platform_backtest_core_wheel", return_value=identity
            ) as prepare, patch("packaging.platform_build_home._directory_writable", return_value=True), patch.object(build_delivery, "candidate_from_build", return_value=(candidate, archive)) as stage:
                self.assertEqual(platform_artifact(args), 0)
            prepare.assert_called_once_with()
            forwarded = stage.call_args.args[0]
            self.assertEqual(
                (forwarded.backtest_core_wheel, forwarded.backtest_core_sha256, forwarded.backtest_core_source_identity),
                identity,
            )

    def test_platform_windows_stages_under_the_short_build_home(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live")
            args = self.build_args(root, "live", manifest, archive)
            args.manifest = args.archive = None
            args.backtest_core_wheel = args.backtest_core_sha256 = args.backtest_core_source_identity = None
            wheel = root / "algorover_backtest_core-0.1.0-py3-none-any.whl"
            identity = (wheel, "sha256:" + "a" * 64, "git:" + "b" * 40)
            candidate = build_delivery.functional_manifest(json.loads(manifest.read_text()), args.version)
            build_root = root / "short" / ".build"
            with patch.object(build_delivery, "current_target_id", return_value="macos-arm64-cp312"), patch.object(
                build_delivery, "resolve_platform_backtest_core_wheel", return_value=identity
            ), patch.object(build_delivery, "platform_build_root", return_value=build_root) as home, patch.object(
                build_delivery, "candidate_from_build", return_value=(candidate, archive)
            ) as stage:
                self.assertEqual(platform_artifact(args), 0)
            home.assert_called_once_with("live", args.output.resolve(), build_delivery.ROOT)
            self.assertEqual(stage.call_args.args[1], build_root)
            self.assertFalse(build_root.exists())

    def test_native_candidate_acceptance_does_not_relax_publication_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live", b"native-only-runtime")
            args = self.build_args(root, "live", manifest, archive)
            environment = build_delivery.delivery_environment("production")
            args.plugin_mode = "release"
            args.plugin_cachebuster = None
            args.channel = "production"
            args.base_url = environment["base_url"]
            args.marketplace_origin = environment["marketplace_origin"]
            self.assertEqual(build(args), 0)
            verify_args = type("VerifyArgs", (), {"root": args.output})()
            with patch.object(build_delivery, "current_target_id", return_value="macos-arm64-cp312"):
                self.assertEqual(verify_delivery(verify_args, native_candidate_target="macos-arm64-cp312"), 0)
                with self.assertRaisesRegex(SystemExit, "current platform"):
                    verify_delivery(verify_args, native_candidate_target="windows-amd64-cp312")
            plugin = args.output / "plugin-artifacts" / f"algorover-live-{args.version}.zip"
            # A single supported platform is a complete publication on its own.
            self.assertIn(args.target_id, environment["supported_runtime_targets"])
            self.assertEqual(verify_delivery(verify_args), 0)
            build_delivery.validate_plugin_release(plugin, "live")
            unsupported = {**environment, "supported_runtime_targets": ["windows-amd64-cp312"]}
            with patch.object(build_delivery, "delivery_environment", return_value=unsupported):
                with self.assertRaisesRegex(SystemExit, "outside supported_runtime_targets"):
                    verify_delivery(verify_args)

    def test_local_build_writes_the_live_repository_and_plugin(self) -> None:
        product, plugin_directory = "live", "algorover-live"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, product)
            args = self.build_args(root, product, manifest, archive)
            self.assertEqual(build(args), 0)
            channel = json.loads((args.output / f"repository/{product}/channels/local.json").read_text())
            self.assertEqual(channel["product"], product)
            self.assertEqual(channel["targets"][0]["release_version"], product_version(product))
            delivery = json.loads((args.output / f"marketplace/plugins/{plugin_directory}/delivery.json").read_text())
            self.assertEqual(delivery["product"], product)
            self.assertEqual(delivery["channel_url"], f"http://127.0.0.1:8765/{product}/channels/local.json")
            self.assertEqual(delivery["environment"], "local")
            mcp = json.loads((args.output / f"marketplace/plugins/{plugin_directory}/.mcp.json").read_text())
            self.assertEqual(set(mcp["mcpServers"]), {f"algorover-{product}-local"})
            self.assertEqual(next(iter(mcp["mcpServers"].values()))["env"]["ALGOROVER_ENV"], "local")
            self.assertEqual([path.name for path in (args.output / "marketplace/plugins").iterdir()], [plugin_directory])
            self.assertEqual([path.name for path in (args.output / "repository").iterdir()], [product])
            self.assertEqual(verify_delivery(type("VerifyArgs", (), {"root": args.output})()), 0)

    def test_manifest_of_another_profile_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, archive = self.candidate(root, "live")
            value = json.loads(manifest.read_text())
            value["payload"]["profiles"] = ["research"]
            manifest.write_text(json.dumps(value), encoding="utf-8")
            args = self.build_args(root, "live", manifest, archive)
            with self.assertRaisesRegex(SystemExit, "only the live profile"):
                build(args)

    def test_cachebuster_replaces_existing_build_metadata(self) -> None:
        self.assertEqual(local_plugin_version("1.1.0+codex.old", "local-20260904-105500"), "1.1.0+codex.local-20260904-105500")

    def test_existing_marketplace_registration_is_reused_without_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            marketplace = Path(temporary).resolve()
            with patch.dict(build_delivery.os.environ, {"CODEX_HOME": temporary}), patch("packaging.build_delivery.run_codex", return_value={"marketplaces": [{"name": "algorover-local-live", "root": str(marketplace)}]}) as run:
                result = ensure_marketplace_registration("algorover-local-live", marketplace)
            self.assertTrue(result["alreadyConfigured"])
            run.assert_called_once_with(["marketplace", "list"])

    def test_new_marketplace_registration_adds_without_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            marketplace = Path(temporary).resolve()
            with patch.dict(build_delivery.os.environ, {"CODEX_HOME": temporary}), patch("packaging.build_delivery.run_codex", side_effect=[{"marketplaces": []}, {"name": "algorover-local-live"}]) as run:
                result = ensure_marketplace_registration("algorover-local-live", marketplace)
            self.assertEqual(result["name"], "algorover-local-live")
            self.assertEqual(run.call_args_list[1].args[0], ["marketplace", "add", "./" + Path(build_delivery.os.path.relpath(marketplace, build_delivery.ROOT)).as_posix()])

    def test_run_codex_reports_invalid_explicit_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            environment = {
                **os.environ,
                "ALGOROVER_CODEX_BIN": str(Path(temporary) / "missing-codex"),
            }
            completed = subprocess.run(
                [sys.executable, "-S", "-c",
                 "from packaging.build_delivery import run_codex; run_codex(['marketplace', 'list'])"],
                cwd=build_delivery.ROOT, env=environment, text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("ALGOROVER_CODEX_BIN is not an executable file", completed.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS 的实际 ChatGPT 安装")
    def test_codex_executable_discovers_macos_desktop_cli_without_path(self) -> None:
        installed = [
            root / "ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
            for root in (Path("/Applications"), Path.home() / "Applications")
        ]
        if not any(path.is_file() and os.access(path, os.X_OK) for path in installed):
            self.skipTest("未安装带 Codex CLI 的 ChatGPT 应用")
        with tempfile.TemporaryDirectory() as temporary:
            environment = {
                **os.environ,
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "ALGOROVER_CODEX_BIN": "",
                "CODEX_MANAGED_PACKAGE_ROOT": "",
                "CODEX_HOME": temporary,
                "TMPDIR": temporary,
            }
            completed = subprocess.run(
                [sys.executable, "-S", "-c",
                 "import json; from packaging.build_delivery import run_codex; "
                 "print(json.dumps(run_codex(['marketplace', 'list'])))"],
                cwd=build_delivery.ROOT, env=environment, text=True, capture_output=True, check=False,
                timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIsInstance(json.loads(completed.stdout)["marketplaces"], list)

    def test_codex_executable_prefers_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "codex"
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)
            with patch.dict(build_delivery.os.environ, {"ALGOROVER_CODEX_BIN": str(executable)}):
                self.assertEqual(build_delivery.codex_executable(), str(executable))

    def test_codex_executable_skips_non_pe_path_entry_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shim = root / "codex"
            shim.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            alias = root / "Microsoft" / "WindowsApps" / "codex.exe"
            alias.parent.mkdir(parents=True)
            alias.write_bytes(b"MZ")
            cli = root / "OpenAI" / "Codex" / "bin" / "managed" / "codex.exe"
            cli.parent.mkdir(parents=True)
            cli.write_text("cli", encoding="utf-8")
            environment = {
                "ALGOROVER_CODEX_BIN": "",
                "LOCALAPPDATA": str(root),
                "CODEX_MANAGED_PACKAGE_ROOT": "",
            }
            with patch.dict(build_delivery.os.environ, environment), \
                    patch.object(build_delivery.os, "name", "nt"), \
                    patch("packaging.build_delivery.shutil.which", return_value=str(shim)):
                self.assertEqual(build_delivery.codex_executable(), str(cli))
            with patch.dict(build_delivery.os.environ, environment), \
                    patch.object(build_delivery.os, "name", "nt"), \
                    patch("packaging.build_delivery.shutil.which", return_value=str(alias)):
                self.assertEqual(build_delivery.codex_executable(), str(cli))

    def test_codex_executable_accepts_windows_pe_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            executable = Path(temporary) / "codex.exe"
            executable.write_bytes(b"MZ\x00\x00")
            environment = {
                "ALGOROVER_CODEX_BIN": "",
                "LOCALAPPDATA": str(Path(temporary) / "missing"),
                "CODEX_MANAGED_PACKAGE_ROOT": "",
            }
            with patch.dict(build_delivery.os.environ, environment), \
                    patch.object(build_delivery.os, "name", "nt"), \
                    patch("packaging.build_delivery.shutil.which", return_value=str(executable)):
                self.assertEqual(build_delivery.codex_executable(), str(executable))

    @unittest.skipUnless(os.name == "nt", "需要 Windows 的实际路径语义")
    def test_codex_executable_discovers_desktop_managed_cli_when_path_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cli = Path(temporary) / "OpenAI/Codex/bin/managed/codex.exe"
            cli.parent.mkdir(parents=True)
            cli.write_text("cli", encoding="utf-8")
            with patch.dict(build_delivery.os.environ, {"ALGOROVER_CODEX_BIN": "", "LOCALAPPDATA": temporary}), \
                    patch.object(build_delivery.os, "name", "nt"), \
                    patch("packaging.build_delivery.shutil.which", return_value=None):
                self.assertEqual(build_delivery.codex_executable(), str(cli))

    def test_local_rebuild_replaces_only_selected_product_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            runtime_ids = []
            for contents in (b"first-live", b"second-live"):
                manifest, archive = self.candidate(root, "live", contents)
                args = self.build_args(root, "live", manifest, archive)
                args.output = output
                self.assertEqual(build(args), 0)
                runtime_ids.append(json.loads((output / f"repository/live/releases/{product_version('live')}/macos-arm64/RUNTIME.json").read_text())["runtime_id"])
            self.assertNotEqual(runtime_ids[0], runtime_ids[1])
            self.assertEqual((output / f"repository/live/releases/{product_version('live')}/macos-arm64/runtime.zip").read_bytes(), archive.read_bytes())
            self.assertEqual([path.name for path in (output / "repository").iterdir()], ["live"])

    def release_artifacts(self, root: Path, product: str, version: str | None = None) -> list[Path]:
        artifacts = []
        version = version or product_version(product)
        for target_id, os_name, arch in TARGETS:
            artifact = root / product / target_id
            artifact.mkdir(parents=True)
            archive = artifact / "runtime.zip"
            files = self.layout_archive(archive, f"{product}-{target_id}".encode())
            payload = {
                "schema": "algorover-runtime-manifest-v1",
                "release_version": version,
                "archive_size": archive.stat().st_size,
                "archive_sha256": digest_bytes(archive.read_bytes()),
                "target": {"os": os_name, "arch": arch},
                "python": {"version": "3.12.13", "abi": "cp312"},
                "profiles": [product],
                "files": files,
            }
            runtime_id = digest_bytes(canonical(payload))
            manifest = {"runtime_id": runtime_id, "payload": payload}
            manifest_path = artifact / "RUNTIME.json"
            manifest_path.write_bytes(canonical(manifest) + b"\n")
            receipt = {
                "schema": "algorover-platform-artifact-v1",
                "product": product,
                "version": version,
                "target_id": target_id,
                "platform": f"{os_name}-{arch}",
                "runtime_id": runtime_id,
                "files": {
                    "RUNTIME.json": {"size": manifest_path.stat().st_size, "sha256": digest_bytes(manifest_path.read_bytes())},
                    "runtime.zip": {"size": archive.stat().st_size, "sha256": digest_bytes(archive.read_bytes())},
                },
            }
            (artifact / "build-receipt.json").write_bytes(canonical(receipt) + b"\n")
            artifacts.append(artifact)
        return artifacts

    def configured_release_artifacts(self, root: Path, product: str) -> list[Path]:
        supported = build_delivery.delivery_environment("production")["supported_runtime_targets"]
        return [path for path in self.release_artifacts(root, product) if path.name in supported]

    def test_first_release_accepts_any_subset_of_supported_platforms(self) -> None:
        product = "live"
        for count in (1, 2):
            with self.subTest(targets=count), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = dict(build_delivery.delivery_environment("production"))
                supported = [item[0] for item in TARGETS[:2]]
                environment["supported_runtime_targets"] = supported
                artifacts = self.release_artifacts(root, product)
                chosen = artifacts[:count]
                output = root / "delivery"
                args = type("Args", (), {"product": product, "version": product_version(product),
                    "artifacts": chosen, "environment": "production", "output": output})()
                with patch.object(build_delivery, "delivery_environment", return_value=environment):
                    self.assertEqual(release_delivery(args), 0)
                    self.assertEqual(verify_delivery(type("Args", (), {"root": output})()), 0)
                    build_delivery.validate_remote_delivery_policy(output)
                    deployment = json.loads((output / "deployment.json").read_text())
                    self.assertEqual(deployment["supported_targets"], sorted(supported))
                    report = json.loads((output / "build-report.json").read_text())
                    self.assertEqual(report["targets"], sorted(supported[:count]))
                    self.assertEqual(report["carried_targets"], [])
                    self.assertIsNone(report["published_channel_sha256"])
                    delivery = json.loads((output / f"marketplace/plugins/algorover-{product}/delivery.json").read_text())
                    self.assertEqual([f"{item['os']}-{item['arch']}" for item in delivery["runtime_bindings"]],
                                     sorted(f"{os_name}-{arch}" for _, os_name, arch in TARGETS[:count]))
                    for invalid in (artifacts[:1] + artifacts[:1], artifacts[:3]):
                        args.artifacts = invalid
                        with self.assertRaisesRegex(SystemExit, "one native artifact per supported platform"):
                            release_delivery(args)
                    # A delivery for a platform that is no longer supported cannot be uploaded.
                    environment["supported_runtime_targets"] = [TARGETS[3][0]]
                    with self.assertRaises(SystemExit):
                        build_delivery.validate_remote_delivery_policy(output)
                report = json.loads((output / "build-report.json").read_text())
                report["targets"] = []
                (output / "build-report.json").write_text(json.dumps(report), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    build_delivery.validate_remote_delivery_policy(output)

    def test_release_reads_unspecified_version_and_platform_from_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            linux = next(path for path in self.release_artifacts(root, "live", version="1.2.3") if path.name == "linux-amd64-glibc235-cp312")
            output = root / "delivery"
            args = type("Args", (), {"product": "live", "version": None, "artifacts": [linux], "environment": "production", "output": output})()
            self.assertEqual(release_delivery(args), 0)
            report = json.loads((output / "build-report.json").read_text())
            self.assertEqual(report["release_version"], "1.2.3")
            self.assertEqual(report["targets"], ["linux-amd64-glibc235-cp312"])
            deployment = json.loads((output / "deployment.json").read_text())
            self.assertEqual(deployment["supported_targets"], sorted(self.PRODUCTION["supported_runtime_targets"]))
            channel = json.loads((output / "repository/live/channels/production.json").read_text())
            self.assertEqual([(item["os"], item["arch"], item["release_version"]) for item in channel["targets"]], [("linux", "amd64", "1.2.3")])
            plugin = next((output / "plugin-artifacts").glob("*.zip"))
            build_delivery.validate_plugin_release(plugin, "live")
            build_delivery.validate_remote_delivery_policy(output)

    def test_release_specified_version_must_match_the_artifact_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = self.release_artifacts(root, "live", version="1.2.3")
            output = root / "delivery"
            args = type("Args", (), {"product": "live", "version": "9.9.9", "artifacts": [artifacts[0]], "environment": "production", "output": output})()
            with self.assertRaisesRegex(SystemExit, "differs from artifact receipt"):
                release_delivery(args)
            mismatched = json.loads((artifacts[1] / "build-receipt.json").read_text())
            mismatched["version"] = "1.2.4"
            (artifacts[1] / "build-receipt.json").write_text(json.dumps(mismatched), encoding="utf-8")
            args.version = None
            args.artifacts = artifacts[:2]
            with self.assertRaisesRegex(SystemExit, "different versions"):
                release_delivery(args)

    def test_release_selectors_keep_an_explicit_version_and_otherwise_leave_it_unset(self) -> None:
        version, paths = build_delivery.split_release_selectors(["1.2.3", "dist/runtime-artifacts/live/linux-amd64-glibc235-cp312"])
        self.assertEqual(version, "1.2.3")
        self.assertEqual(paths, [Path("dist/runtime-artifacts/live/linux-amd64-glibc235-cp312")])
        version, paths = build_delivery.split_release_selectors(["dist/runtime-artifacts/live/linux-amd64-glibc235-cp312"])
        self.assertIsNone(version)
        self.assertEqual(paths, [Path("dist/runtime-artifacts/live/linux-amd64-glibc235-cp312")])
        self.assertEqual(build_delivery.split_release_selectors([]), (None, []))

    def test_release_discovers_platform_artifacts_when_no_directory_is_specified(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = self.release_artifacts(root, "live", version="1.2.3")
            parent = artifacts[0].parent
            (parent / ".build").mkdir()
            found = build_delivery.resolve_release_artifacts("live", [], search_root=parent)
            self.assertEqual(found, sorted(path.resolve() for path in artifacts))
            self.assertEqual(build_delivery.resolve_release_artifacts("live", [parent]), sorted(path.resolve() for path in artifacts))
            self.assertEqual(build_delivery.resolve_release_artifacts("live", [artifacts[3]]), [artifacts[3].resolve()])

    PRODUCTION = build_delivery.delivery_environment("production")

    def published_runtime(self, product: str, target_id: str, os_name: str, arch: str, version: str, *, embedded: dict[str, bytes] | None = None, crlf: bool = False) -> dict[str, object]:
        """Publish an earlier platform Runtime whose manifest inventories its embedded plugin."""
        from packaging.versioning import stage_runtime_plugin

        with tempfile.TemporaryDirectory() as temporary:
            plugin = stage_runtime_plugin(Path(temporary) / "plugin", product, version)
            files = {path.relative_to(plugin).as_posix(): path.read_bytes() for path in plugin.rglob("*") if path.is_file()}
        files.update(embedded or {})
        if crlf:
            files = {name: data if name.endswith(".png") else data.replace(b"\n", b"\r\n") for name, data in files.items()}
        archive = f"{product}-{target_id}-{version}".encode()
        payload = {
            "schema": "algorover-runtime-manifest-v1", "release_version": version,
            "archive_size": len(archive), "archive_sha256": digest_bytes(archive),
            "target": {"os": os_name, "arch": arch}, "python": {"version": "3.12.13", "abi": target_id.rsplit("-", 1)[1]},
            "profiles": [product],
            "files": [{"path": f"plugins/algorover-{product}/{name}", "kind": "file", "size": len(data), "sha256": digest_bytes(data), "executable": False} for name, data in sorted(files.items())],
        }
        manifest = {"runtime_id": digest_bytes(canonical(payload)), "payload": payload}
        base = f"{self.PRODUCTION['base_url']}/{product}/releases/{version}/{os_name}-{arch}"
        self.published[f"{base}/RUNTIME.json"] = canonical(manifest) + b"\n"
        self.published[f"{base}/runtime.zip"] = archive
        return {"os": os_name, "arch": arch, "runtime_id": manifest["runtime_id"], "release_version": version,
                "manifest_url": f"{base}/RUNTIME.json", "archive_url": f"{base}/runtime.zip",
                "archive_size": len(archive), "archive_sha256": digest_bytes(archive)}

    def publish_channel(self, product: str, version: str, targets: list[dict[str, object]]) -> str:
        base_url = self.PRODUCTION["base_url"]
        channel = {"schema": "algorover-channel-v1", "product": product, "channel": "production",
                   "bootstrap": {"version": version, "url": f"{base_url}/{product}/bootstrap/{version}/bootstrap.mjs", "size": 1, "sha256": digest_bytes(b"b")},
                   "targets": sorted(targets, key=lambda item: (str(item["os"]), str(item["arch"])))}
        data = canonical(channel) + b"\n"
        self.published[f"{base_url}/{product}/channels/production.json"] = data
        return digest_bytes(data)

    def two_platform_release(self, root: Path, product: str, artifact_index: int = 0):
        environment = {**self.PRODUCTION, "supported_runtime_targets": [TARGETS[0][0], TARGETS[3][0]]}
        artifacts = self.release_artifacts(root / "artifacts", product)
        args = type("Args", (), {"product": product, "version": product_version(product),
            "artifacts": [artifacts[artifact_index]], "environment": "production", "output": root / "delivery"})()
        return environment, args

    def test_release_keeps_published_platforms_it_does_not_rebuild(self) -> None:
        product = "live"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            linux = self.published_runtime(product, TARGETS[3][0], "linux", "amd64", "0.0.1")
            old_mac = self.published_runtime(product, TARGETS[0][0], "macos", "arm64", "0.0.1")
            published = self.publish_channel(product, "0.0.1", [linux, old_mac])
            environment, args = self.two_platform_release(root, product)
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
                output = args.output
                channel = json.loads((output / f"repository/{product}/channels/production.json").read_text())
                self.assertEqual([(item["os"], item["release_version"]) for item in channel["targets"]], [("linux", "0.0.1"), ("macos", product_version(product))])
                self.assertEqual(channel["targets"][0], linux)
                self.assertEqual(channel["bootstrap"]["version"], product_version(product))
                report = json.loads((output / "build-report.json").read_text())
                self.assertEqual(report["targets"], [TARGETS[0][0]])
                self.assertEqual(report["carried_targets"], ["linux-amd64"])
                self.assertEqual(report["published_channel_sha256"], published)
                self.assertIn(linux["runtime_id"], report["runtime_ids"])
                delivery = json.loads((output / f"marketplace/plugins/algorover-{product}/delivery.json").read_text())
                self.assertEqual(delivery["product_version"], product_version(product))
                self.assertEqual(delivery["runtime_bindings"][0], {"os": "linux", "arch": "amd64", "release_version": "0.0.1", "runtime_id": linux["runtime_id"]})
                # The carried manifest is a byte mirror of the published one; its archive is not re-shipped.
                carried = output / f"repository/{product}/releases/0.0.1/linux-amd64"
                self.assertEqual((carried / "RUNTIME.json").read_bytes(), self.published[linux["manifest_url"]])
                self.assertFalse((carried / "runtime.zip").exists())
                plan = json.loads((output / "upload-plan.json").read_text())
                self.assertFalse(any("/releases/0.0.1/" in item["path"] for item in plan["objects"]))
                self.assertEqual({item["phase"] for item in plan["objects"]}, {1, 2, 4})
                build_delivery.validate_remote_delivery_policy(output)
                plugin = output / "plugin-artifacts" / f"algorover-{product}-{product_version(product)}.zip"
                build_delivery.validate_plugin_release(plugin, product)
                # The carried flag cannot be dropped from the report: verification then fails.
                report_path = output / "build-report.json"
                report["carried_targets"] = []
                report_path.write_text(json.dumps(report))
                with self.assertRaisesRegex(SystemExit, "version differs from its release"):
                    verify_delivery(type("Args", (), {"root": output})())

    def test_release_accepts_a_windows_rendered_embedded_plugin(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", crlf=True)])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)

    def test_release_rebuilds_instead_of_carrying_a_runtime_built_with_other_plugin_sources(self) -> None:
        cases = {
            "resolver.mjs": {"resolver.mjs": b"// an older resolver\n"},
            "skills/algorover/SKILL.md": {"skills/algorover/SKILL.md": b"older skill\n"},
            "removed.json": {"removed.json": b"{}"},
        }
        for changed, embedded in cases.items():
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", embedded=embedded)])
                environment, args = self.two_platform_release(root, "live")
                with patch.object(build_delivery, "delivery_environment", return_value=environment):
                    with self.assertRaisesRegex(SystemExit, rf"other plugin sources \({changed}\); rebuild {TARGETS[3][0]}"):
                        release_delivery(args)
                self.assertFalse((args.output / "plugin-artifacts").exists())
        # Rebuilding that platform in the same release is the way out.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", embedded=cases["resolver.mjs"])])
            environment, args = self.two_platform_release(root, "live")
            artifacts = self.release_artifacts(root / "both", "live")
            args.artifacts = [artifacts[0], artifacts[3]]
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
            report = json.loads((args.output / "build-report.json").read_text())
            self.assertEqual(report["carried_targets"], [])
            self.assertEqual(report["targets"], sorted([TARGETS[0][0], TARGETS[3][0]]))

    def test_release_withdraws_a_published_platform_only_when_named(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Built with other plugin sources, and not carried, so no compatibility check applies.
            linux = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", embedded={"resolver.mjs": b"old"})
            self.publish_channel("live", "0.0.1", [linux])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                with self.assertRaisesRegex(SystemExit, "--drop-platform linux-amd64"):
                    release_delivery(args)
                for invalid, message in ((["windows-amd64"], "has not published"), (["macos-arm64"], "has not published")):
                    args.drop_platform = invalid
                    with self.assertRaisesRegex(SystemExit, message):
                        release_delivery(args)
                args.drop_platform = ["linux-amd64"]
                self.assertEqual(release_delivery(args), 0)
                output = args.output
                channel = json.loads((output / "repository/live/channels/production.json").read_text())
                self.assertEqual([item["os"] for item in channel["targets"]], ["macos"])
                delivery = json.loads((output / "marketplace/plugins/algorover-live/delivery.json").read_text())
                self.assertEqual([item["os"] for item in delivery["runtime_bindings"]], ["macos"])
                report = json.loads((output / "build-report.json").read_text())
                self.assertEqual((report["dropped_targets"], report["carried_targets"]), (["linux-amd64"], []))
                self.assertFalse((output / "repository/live/releases/0.0.1").exists())
                # A dropped platform cannot quietly remain in what is uploaded.
                report["dropped_targets"] = ["macos-arm64"]
                (output / "build-report.json").write_text(json.dumps(report))
                with self.assertRaisesRegex(SystemExit, "dropped platform is still in the channel"):
                    verify_delivery(type("Args", (), {"root": output})())

    def test_release_cannot_both_rebuild_and_drop_a_platform(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[0][0], "macos", "arm64", "0.0.1")])
            environment, args = self.two_platform_release(Path(temporary), "live")
            args.drop_platform = ["macos-arm64"]
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                with self.assertRaisesRegex(SystemExit, "both rebuild and drop"):
                    release_delivery(args)

    def test_release_drops_a_published_platform_that_is_no_longer_supported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[2][0], "windows", "amd64", "0.0.1")])
            environment, args = self.two_platform_release(Path(temporary), "live")
            args.drop_platform = ["windows-amd64"]
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)

    def test_skill_text_differences_are_carried_only_when_accepted(self) -> None:
        skill = "skills/algorover/SKILL.md"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            linux = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", embedded={skill: b"older skill\n"})
            self.publish_channel("live", "0.0.1", [linux])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                with self.assertRaisesRegex(SystemExit, "--accept-skill-changes"):
                    release_delivery(args)
                args.accept_skill_changes = True
                self.assertEqual(release_delivery(args), 0)
            report = json.loads((args.output / "build-report.json").read_text())
            self.assertEqual(report["carried_targets"], ["linux-amd64"])
            self.assertEqual(report["accepted_skill_changes"], {"linux-amd64": [skill]})
            delivery = json.loads((args.output / "marketplace/plugins/algorover-live/delivery.json").read_text())
            self.assertIn(linux["runtime_id"], [item["runtime_id"] for item in delivery["runtime_bindings"]])
        # The acceptance never reaches executable or schema files, nor non-text under skills/.
        for embedded, shown in (
            ({"resolver.mjs": b"// older\n"}, "resolver.mjs"),
            ({"bootstrap.mjs": b"// older\n", skill: b"older\n"}, "bootstrap.mjs"),
            ({"strategy-discover-input.json": b"{}"}, "strategy-discover-input.json"),
            ({"skills/algorover/tool.mjs": b"// extra\n"}, "skills/algorover/tool.mjs"),
        ):
            with self.subTest(shown=shown), tempfile.TemporaryDirectory() as temporary:
                self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1", embedded=embedded)])
                environment, args = self.two_platform_release(Path(temporary), "live")
                args.accept_skill_changes = True
                with patch.object(build_delivery, "delivery_environment", return_value=environment), self.assertRaises(SystemExit) as error:
                    release_delivery(args)
                self.assertIn(shown, str(error.exception))
                self.assertNotIn("--accept-skill-changes", str(error.exception))
                self.assertIn("--drop-platform linux-amd64", str(error.exception))

    def test_release_command_accepts_the_operator_decisions(self) -> None:
        with patch.object(build_delivery, "release_delivery", return_value=0) as release:
            self.assertEqual(build_delivery.main(["release", "live", "0.0.4", "dist/x", "--drop-platform", "linux-amd64", "--drop-platform", "windows-amd64", "--accept-skill-changes"]), 0)
        args = release.call_args.args[0]
        self.assertEqual((args.version, args.artifacts), ("0.0.4", [Path("dist/x")]))
        self.assertEqual(args.drop_platform, ["linux-amd64", "windows-amd64"])
        self.assertTrue(args.accept_skill_changes)
        with patch.object(build_delivery, "release_delivery", return_value=0) as release:
            build_delivery.main(["release", "live"])
        self.assertIsNone(release.call_args.args[0].drop_platform)
        self.assertFalse(release.call_args.args[0].accept_skill_changes)
        for command in ("release", "platform"):
            with patch.object(build_delivery, "release_delivery") as release, self.assertRaises(SystemExit), \
                    redirect_stderr(io.StringIO()):
                build_delivery.main([command, "research"])
            release.assert_not_called()

    def test_release_refuses_an_unsafe_carry_over_before_writing_a_plugin(self) -> None:
        def unsupported():
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[2][0], "windows", "amd64", "0.0.1")])
        def not_newer():
            self.publish_channel("live", product_version("live"), [self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")])
        def missing_manifest():
            entry = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            del self.published[entry["manifest_url"]]
            self.publish_channel("live", "0.0.1", [entry])
        def missing_archive():
            entry = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            del self.published[entry["archive_url"]]
            self.publish_channel("live", "0.0.1", [entry])
        def other_runtime():
            entry = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            self.publish_channel("live", "0.0.1", [{**entry, "runtime_id": "sha256:" + "9" * 64}])
        def other_abi():
            entry = self.published_runtime("live", "linux-amd64-glibc235-cp314", "linux", "amd64", "0.0.1")
            self.publish_channel("live", "0.0.1", [entry])
        def foreign_url():
            entry = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            self.publish_channel("live", "0.0.1", [{**entry, "manifest_url": "https://elsewhere.test/RUNTIME.json"}])
        cases = (
            (unsupported, "cannot drop a published platform"),
            (not_newer, "must be newer than the published plugin"),
            (missing_manifest, "manifest is missing"),
            (missing_archive, "archive is missing"),
            (other_runtime, "differs from the channel"),
            (other_abi, "ABI differs"),
            (foreign_url, "URL is outside"),
        )
        for prepare, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temporary:
                self.published.clear()
                prepare()
                environment, args = self.two_platform_release(Path(temporary), "live")
                with patch.object(build_delivery, "delivery_environment", return_value=environment):
                    with self.assertRaisesRegex(SystemExit, message):
                        release_delivery(args)
                self.assertFalse((args.output / "plugin-artifacts").exists())

    def test_rebuilt_platform_replaces_its_published_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.publish_channel("live", "0.0.1", [self.published_runtime("live", TARGETS[0][0], "macos", "arm64", "0.0.1", embedded={"resolver.mjs": b"old"})])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
            channel = json.loads((args.output / "repository/live/channels/production.json").read_text())
            self.assertEqual([(item["os"], item["release_version"]) for item in channel["targets"]], [("macos", product_version("live"))])

    def test_upload_and_plugin_publication_follow_the_live_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            linux = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            channel_url = f"{self.PRODUCTION['base_url']}/live/channels/production.json"
            self.publish_channel("live", "0.0.1", [linux])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
            output = args.output
            build_delivery.require_published_channel(output, uploaded=False)
            with self.assertRaisesRegex(SystemExit, "does not serve this delivery"):
                build_delivery.require_published_channel(output, uploaded=True)
            # Another machine published in between: upload must stop and the release be rebuilt.
            previous = self.published[channel_url]
            self.publish_channel("live", "0.0.1", [linux, self.published_runtime("live", TARGETS[0][0], "macos", "arm64", "0.0.1")])
            with self.assertRaisesRegex(SystemExit, "changed after this release was prepared"):
                build_delivery.require_published_channel(output, uploaded=False)
            with patch("packaging.build_delivery.subprocess.run") as run, patch("packaging.build_delivery.shutil.which", return_value="/usr/bin/rclone"), patch.object(build_delivery, "delivery_environment", return_value=environment):
                with self.assertRaisesRegex(SystemExit, "changed after this release was prepared"):
                    r2_upload(output, "production")
                run.assert_not_called()
            self.published[channel_url] = previous
            # Once this delivery's channel is live, a resumed upload and plugin publication proceed.
            self.publish(output)
            build_delivery.require_published_channel(output, uploaded=False)
            build_delivery.require_published_channel(output, uploaded=True)

    def test_trial_branch_needs_the_uploaded_files_and_main_needs_the_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            linux = self.published_runtime("live", TARGETS[3][0], "linux", "amd64", "0.0.1")
            channel_url = f"{self.PRODUCTION['base_url']}/live/channels/production.json"
            self.publish_channel("live", "0.0.1", [linux])
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
            output = args.output
            # Nothing uploaded yet: no branch may publish this plugin.
            for branch in ("dev", "test", "main"):
                with self.assertRaises(SystemExit):
                    build_delivery.require_plugin_publication(output, branch)
            # r2-upload --files-only: the Runtime files are served, the channel is the previous one.
            previous = self.published[channel_url]
            self.publish(output)
            self.published[channel_url] = previous
            build_delivery.require_plugin_publication(output, "dev")
            build_delivery.require_plugin_publication(output, "test")
            with self.assertRaisesRegex(SystemExit, "does not serve this delivery"):
                build_delivery.require_plugin_publication(output, "main")
            # The channel still is the one the release was prepared against, so promotion proceeds.
            build_delivery.require_published_channel(output, uploaded=False)
            # A served manifest of another Runtime is not this delivery's upload.
            own = json.loads((output / "repository/live/channels/production.json").read_text())
            rebuilt = next(item for item in own["targets"] if item["os"] == "macos")
            served = self.published[rebuilt["manifest_url"]]
            self.published[rebuilt["manifest_url"]] = served.replace(rebuilt["runtime_id"].encode(), ("sha256:" + "0" * 64).encode())
            with self.assertRaisesRegex(SystemExit, "R2 does not serve the macos-arm64 Runtime"):
                build_delivery.require_plugin_publication(output, "dev")
            self.published[rebuilt["manifest_url"]] = served
            # Promotion: the full r2-upload replaces the channel, then main may publish.
            self.publish(output)
            build_delivery.require_plugin_publication(output, "main")
            build_delivery.require_plugin_publication(output, "dev")

    def test_trial_plugin_needs_a_production_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            environment, args = self.two_platform_release(root, "live")
            with patch.object(build_delivery, "delivery_environment", return_value=environment):
                self.assertEqual(release_delivery(args), 0)
            self.publish(args.output)
            del self.published[f"{self.PRODUCTION['base_url']}/live/channels/production.json"]
            with self.assertRaisesRegex(SystemExit, "no production channel yet"):
                build_delivery.require_plugin_publication(args.output, "dev")

    def test_files_only_r2_upload_leaves_the_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            bootstrap = root / "repository" / "live" / "bootstrap" / "1.2.6"
            bootstrap.mkdir(parents=True)
            releases = root / "repository" / "live" / "releases" / "1.2.6"
            releases.mkdir(parents=True)
            plan = {
                "remote_root": "r2file:edge-file", "product": "live", "version": "1.2.6",
                "phases": [
                    {"phase": 1, "source": "repository/live/bootstrap/1.2.6", "destination": "live/bootstrap/1.2.6", "cache_control": "public,max-age=31536000,immutable"},
                    {"phase": 2, "source": "repository/live/releases/1.2.6", "destination": "live/releases/1.2.6", "cache_control": "public,max-age=31536000,immutable"},
                    {"phase": 3, "action": "remote-verify", "source": "repository/live", "destination": "live"},
                    {"phase": 4, "source": "repository/live/channels/production.json", "destination": "live/channels/production.json", "cache_control": "no-cache"},
                ],
            }
            with patch("packaging.build_delivery.verify_delivery", return_value=0), patch("packaging.build_delivery.validate_remote_delivery_policy"), \
                    patch("packaging.build_delivery.require_published_channel") as guard, patch("packaging.build_delivery.write_upload_plan", return_value=plan), \
                    patch("packaging.build_delivery.shutil.which", return_value="/usr/bin/rclone"), patch("packaging.build_delivery.subprocess.run") as run, \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(r2_upload(root, "production", files_only=True), 0)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(guard.call_count, 1)
            self.assertEqual([command[1] for command in commands], ["copy", "copy", "check", "check"])
            self.assertFalse(any("channels" in part for command in commands for part in command))
            self.assertFalse(any(command[-2:] == ["r2file:edge-file", "--one-way"] for command in commands))

    def test_product_release_is_immutable_and_r2_scoped(self) -> None:
        product = "live"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = self.configured_release_artifacts(root, product)
            output = root / "delivery"
            args = type("Args", (), {"product": product, "version": product_version(product), "artifacts": artifacts, "environment": "production", "output": output})()
            self.assertEqual(release_delivery(args), 0)
            channel = json.loads((output / f"repository/{product}/channels/production.json").read_text())
            self.assertEqual(channel["product"], product)
            self.assertEqual(len(channel["targets"]), len(artifacts))
            plan = json.loads((output / "upload-plan.json").read_text())
            self.assertEqual(plan["product"], product)
            self.assertTrue(all(item["path"].startswith(f"{product}/") for item in plan["objects"]))
            artifacts[0].joinpath("runtime.zip").write_bytes(b"changed")
            with self.assertRaises(SystemExit):
                release_delivery(args)

    def test_platform_build_replaces_a_previous_version_in_the_canonical_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "artifact"
            output.mkdir()
            (output / "runtime.zip").write_bytes(b"old")
            (output / "RUNTIME.json").write_text("{}", encoding="utf-8")
            (output / "build-receipt.json").write_text(json.dumps({"product": "live", "target_id": "macos-arm64-cp312", "version": "0.0.1"}), encoding="utf-8")
            manifest, archive = self.candidate(root, "live", b"new-runtime")
            args = type("Args", (), {
                "product": "live", "version": product_version("live"), "target_id": "macos-arm64-cp312",
                "output": output, "manifest": manifest, "archive": archive, "managed_python": None,
                "uv_cache": None, "reuse_dashboard_deps": False,
            })()
            self.assertEqual(platform_artifact(args), 0)
            receipt = json.loads((output / "build-receipt.json").read_text())
            self.assertEqual(receipt["version"], product_version("live"))
            self.assertEqual(set(receipt), {"schema", "product", "version", "target_id", "platform", "runtime_id", "files"})
            self.assertEqual((output / "runtime.zip").read_bytes(), archive.read_bytes())
            newer_manifest, newer_archive = self.candidate(root, "live", b"different-same-version")
            args.manifest = newer_manifest
            args.archive = newer_archive
            self.assertEqual(platform_artifact(args), 0)
            replaced = json.loads((output / "build-receipt.json").read_text())
            self.assertEqual(replaced["version"], product_version("live"))
            self.assertNotEqual(replaced["runtime_id"], receipt["runtime_id"])
            self.assertEqual((output / "runtime.zip").read_bytes(), newer_archive.read_bytes())

    def test_single_r2_upload_verifies_complete_repository_after_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            channel = root / "repository" / "live" / "channels" / "production.json"
            channel.parent.mkdir(parents=True)
            channel.write_text("{}", encoding="utf-8")
            bootstrap = root / "repository" / "live" / "bootstrap" / "1.2.6"
            bootstrap.mkdir(parents=True)
            (bootstrap / "bootstrap.mjs").write_text("bootstrap", encoding="utf-8")
            plan = {
                "remote_root": "r2file:edge-file",
                "product": "live",
                "version": "1.2.6",
                "phases": [
                    {"phase": 1, "source": "repository/live/bootstrap/1.2.6", "destination": "live/bootstrap/1.2.6", "cache_control": "public,max-age=31536000,immutable"},
                    {"phase": 4, "source": "repository/live/channels/production.json", "destination": "live/channels/production.json", "cache_control": "no-cache"},
                ],
            }
            with patch("packaging.build_delivery.verify_delivery", return_value=0), patch("packaging.build_delivery.validate_remote_delivery_policy"), patch("packaging.build_delivery.require_published_channel") as guard, patch("packaging.build_delivery.write_upload_plan", return_value=plan), patch("packaging.build_delivery.shutil.which", return_value="/usr/bin/rclone"), patch("packaging.build_delivery.subprocess.run") as run:
                self.assertEqual(r2_upload(root, "production"), 0)
            # Checked before any upload and again right before the channel replacement.
            self.assertEqual(guard.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0], ["rclone", "copy", str(bootstrap), "r2file:edge-file/live/bootstrap/1.2.6", "--immutable", "--checksum", "--header-upload", "Cache-Control: public,max-age=31536000,immutable"])
            self.assertEqual(run.call_args_list[-1].args[0], ["rclone", "check", str(root / "repository"), "r2file:edge-file", "--one-way"])

    def test_github_upload_replaces_both_live_repositories_from_the_plugin_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archives: dict[str, Path] = {}
            repositories: dict[str, dict[str, str]] = {"live": {}}
            product = "live"
            output = root / f"delivery-{product}"
            artifacts = self.configured_release_artifacts(root / "artifacts", product)
            release_delivery(type("Args", (), {"product": product, "version": product_version(product), "artifacts": artifacts, "environment": "production", "output": output})())
            self.publish(output)
            archive = next((output / "plugin-artifacts").glob("*.zip"))
            archives[product] = archive
            for target in ("openai", "claude"):
                bare = root / f"{product}-{target}.git"
                seed = root / f"seed-{product}-{target}"
                subprocess.run(["git", "init", "--bare", str(bare)], check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["git", "init", "-b", "feat/refactoring", str(seed)], check=True, stdout=subprocess.DEVNULL)
                (seed / "stale.txt").write_text("stale", encoding="utf-8")
                subprocess.run(["git", "-C", str(seed), "add", "stale.txt"], check=True)
                subprocess.run(["git", "-C", str(seed), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "seed"], check=True, stdout=subprocess.DEVNULL)
                subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(bare)], check=True)
                subprocess.run(["git", "-C", str(seed), "push", "origin", "feat/refactoring"], check=True, stdout=subprocess.DEVNULL)
                repositories[product][target] = str(bare)
            args = type("Args", (), {"plugin_zips": [archives["live"]], "branch": "feat/refactoring"})()
            git_identity = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
            with patch.object(build_delivery, "GITHUB_PLUGIN_REPOSITORIES", repositories), patch.dict(build_delivery.os.environ, git_identity):
                self.assertEqual(github_upload(args), 0)
                self.assertEqual(github_upload(args), 0)
            for product_repositories in repositories.values():
                for repository in product_repositories.values():
                    listing = subprocess.run(["git", "--git-dir", repository, "ls-tree", "-r", "--name-only", "feat/refactoring"], check=True, text=True, stdout=subprocess.PIPE).stdout.splitlines()
                    self.assertNotIn("stale.txt", listing)
                    self.assertIn("delivery.json", listing)
                    commit_count = subprocess.run(["git", "--git-dir", repository, "rev-list", "--count", "feat/refactoring"], check=True, text=True, stdout=subprocess.PIPE).stdout.strip()
                    self.assertEqual(commit_count, "2")


if __name__ == "__main__":
    unittest.main()
