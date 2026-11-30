from __future__ import annotations

import json
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from packaging.marketplace_sync import (
    CATALOGS, HOST_LABELS, HUB, HUB_PATHS, ROOT, build_candidate, confirm_publication, format_plugin_selection, git, production_plugin_candidates,
    publish, resolve_publication_request, synchronize, tree_digest,
)
from packaging.versioning import product_version
from packaging.build_delivery import github_upload, release_delivery
from packaging import release_carry_over
from packaging import test_build_delivery as delivery_fixtures


class MarketplaceSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        output = self.root / "delivery-live"
        artifacts = delivery_fixtures.BuildDeliveryTests().configured_release_artifacts(self.root / "artifacts", "live")
        args = type("Args", (), {"product": "live", "version": product_version("live"), "artifacts": artifacts, "environment": "production", "output": output})()
        # First publication: nothing is live yet, so the release reads no channel.
        with redirect_stdout(io.StringIO()), patch.object(release_carry_over, "read_published", return_value=None):
            release_delivery(args)
        self.archives = [next((output / "plugin-artifacts").glob("*.zip"))]
        # Mutable source copy for rejection tests, not a substitute release receipt.
        with zipfile.ZipFile(self.archives[0]) as package:
            package.extractall(self.root / "live")

    @staticmethod
    def pack(source: Path, archive: Path) -> None:
        with zipfile.ZipFile(archive, "w") as package:
            for path in source.rglob("*"):
                if path.is_file():
                    package.write(path, path.relative_to(source).as_posix())

    def candidate(self, name: str = "candidate") -> Path:
        target = self.root / name
        build_candidate(self.archives, target, "feat/refactoring")
        return target

    def test_every_host_gets_its_own_copy_and_has_portable_product_paths(self) -> None:
        candidate = self.candidate()
        product, name = "live", "algorover"
        original = self.root / product
        hosts = ("codex", "claude", "cursor", "codebuddy", "antigravity")
        for host in hosts:
            plugin = candidate / "plugins" / host / name
            # Each copy keeps only its own manifest.
            self.assertTrue((plugin / f".{host}-plugin/plugin.json").is_file())
            for other in hosts:
                if other != host:
                    self.assertFalse((plugin / f".{other}-plugin").exists())
            manifest = json.loads((plugin / f".{host}-plugin/plugin.json").read_text())
            self.assertEqual(manifest["author"]["name"], "AlgoRover")
            # Host-rendered text: the resolver reads the copy's own manifest, the skills name the assistant.
            rendered = {"resolver.mjs"} | {path.relative_to(original).as_posix() for path in (original / "skills").rglob("*.md")}
            for path in original.rglob("*"):
                relative = path.relative_to(original).as_posix()
                if not path.is_file() or relative.split("/")[0] in {f".{other}-plugin" for other in hosts}:
                    continue
                if (host != "codex" and (path.name == ".mcp.json" or relative in rendered)):
                    continue
                self.assertEqual(path.read_bytes(), (plugin / relative).read_bytes(), relative)
            resolver = (plugin / "resolver.mjs").read_text()
            self.assertEqual(resolver.count(f".{host}-plugin"), 2)
            skills = "".join(path.read_text() for path in sorted((plugin / "skills").rglob("*.md")))
            self.assertIn(f"restart {HOST_LABELS[host]}", skills)
            for other in hosts:
                if other != host:
                    self.assertNotIn(f".{other}-plugin", resolver)
                    self.assertNotRegex(skills, rf"\b{HOST_LABELS[other].split()[0]}\b")
            if host == "cursor":
                self.assertFalse((plugin / ".mcp.json").exists())
                mcp_path = plugin / "mcp.json"
                manifest = json.loads((plugin / ".cursor-plugin/plugin.json").read_text())
                self.assertEqual(manifest["name"], name)
                self.assertEqual(manifest["mcpServers"], "./mcp.json")
                self.assertTrue((plugin / manifest["logo"]).is_file())
            elif host == "antigravity":
                self.assertFalse((plugin / ".mcp.json").exists())
                mcp_path = plugin / "mcp_config.json"
                codex = json.loads((original / ".codex-plugin/plugin.json").read_text())
                self.assertEqual(manifest["displayName"], codex["interface"]["displayName"])
                self.assertEqual(manifest["suggestedPrompts"], codex["interface"]["defaultPrompt"])
                self.assertTrue((plugin / manifest["logo"]).is_file())
                receipt = json.loads((candidate / "release.json").read_text())
                self.assertEqual(receipt["products"][0]["antigravity_content_digest"], tree_digest(plugin))
            else:
                mcp_path = plugin / ".mcp.json"
            mcp = json.loads(mcp_path.read_text())["mcpServers"][f"algorover-{product}"]
            expected = {"claude": "${CLAUDE_PLUGIN_ROOT}/resolver.mjs", "cursor": "${CURSOR_PLUGIN_ROOT}/resolver.mjs",
                        "codebuddy": "${CODEBUDDY_PLUGIN_ROOT}/resolver.mjs",
                        "antigravity": "${PLUGIN_ROOT}/resolver.mjs"}.get(host, "./resolver.mjs")
            self.assertEqual(mcp["args"], [expected, product])
            if host != "codex":
                self.assertNotIn("startup_timeout_sec", mcp)
            # Only the copy for assistants that need the card tools listed asks the resolver for them.
            self.assertEqual(mcp["env"].get("ALGOROVER_LIST_CARD_TOOLS"), "1" if host == "codebuddy" else None)
            if host == "antigravity":
                self.assertNotIn("type", mcp)
            if host == "codebuddy":
                manifest = json.loads((plugin / ".codebuddy-plugin/plugin.json").read_text())
                self.assertEqual((manifest["name"], manifest["skills"], manifest["mcpServers"]),
                                 (name, "./skills/", "./.mcp.json"))
        # WorkBuddy refuses a catalog entry without a description.
        workbuddy = json.loads((candidate / ".codebuddy-plugin/marketplace.json").read_text())
        self.assertEqual(workbuddy["owner"], {"name": "AlgoRover"})
        self.assertEqual(workbuddy["plugins"][0]["source"], "./plugins/codebuddy/algorover")
        self.assertTrue(workbuddy["plugins"][0]["description"])
        self.assertEqual(workbuddy["plugins"][0]["version"], product_version("live"))
        for relative in CATALOGS:
            catalog = json.loads((candidate / relative).read_text())
            self.assertEqual(catalog["name"], "algorover")
            self.assertEqual([p["name"] for p in catalog["plugins"]], ["algorover"])
            if relative != ".agents/plugins/marketplace.json":
                self.assertEqual(catalog["metadata"]["description"], "Official AlgoRover Live plugin.")
            for entry in catalog["plugins"]:
                source = entry["source"]
                self.assertTrue((candidate / (source if isinstance(source, str) else source["path"])).is_dir())
        self.assertEqual(tree_digest(candidate), tree_digest(self.candidate("repeat")))

    def test_rejects_local_channel_before_any_candidate_is_written(self) -> None:
        delivery_path = self.root / "live/delivery.json"
        delivery = json.loads(delivery_path.read_text())
        delivery["channel_url"] = "http://127.0.0.1:8765/live/channels/local.json"
        delivery_path.write_text(json.dumps(delivery))
        self.pack(self.root / "live", self.archives[0])
        with self.assertRaisesRegex(ValueError, "public channel"):
            self.candidate()
        self.assertFalse((self.root / "candidate").exists())

    def test_rejects_stale_release(self) -> None:
        with patch("packaging.marketplace_sync.ROOT", self.root):
            (self.root / "packaging/live").mkdir(parents=True)
            (self.root / "packaging/live/VERSION").write_text("0.0.0")
            (self.root / "packaging/delivery-config.json").write_bytes((ROOT / "packaging/delivery-config.json").read_bytes())
            with self.assertRaisesRegex(ValueError, "current production"):
                self.candidate()

    def test_rejects_wrong_runtime_binding_even_with_updated_zip_receipt(self) -> None:
        archive = self.archives[0]
        source = self.root / "live"
        path = source / "delivery.json"
        value = json.loads(path.read_text())
        value["runtime_bindings"][0]["runtime_id"] = "sha256:" + "0" * 64
        path.write_text(json.dumps(value))
        self.pack(source, archive)
        import hashlib
        report_path = archive.parent.parent / "build-report.json"
        report = json.loads(report_path.read_text())
        report["plugins"][0].update(size=archive.stat().st_size, sha256="sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest())
        report_path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "binding differs"):
            self.candidate()
        self.assertFalse((self.root / "candidate").exists())
        args = type("Args", (), {"plugin_zips": self.archives, "branch": "feat/refactoring"})()
        with patch("packaging.build_delivery.subprocess.run") as remote:
            with self.assertRaisesRegex(ValueError, "binding differs"):
                github_upload(args)
            remote.assert_not_called()

    def test_rejects_archive_path_traversal(self) -> None:
        with zipfile.ZipFile(self.archives[0], "a") as archive:
            archive.writestr("../escape.txt", "bad")
        with self.assertRaises(Exception):
            self.candidate()
        self.assertFalse((self.root / "escape.txt").exists())

    def test_publish_is_idempotent_and_does_not_touch_other_branches_or_files(self) -> None:
        candidate = self.candidate()
        bare = self.root / "remote.git"
        seed = self.root / "seed"
        git("init", "--bare", str(bare))
        git("init", "-b", "main", str(seed))
        (seed / "NOTICE").write_text("preserve\n")
        (seed / "README.md").write_text("# Maintained in GitHub\n")
        with patch.dict(os.environ, {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                                     "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}):
            git("add", "NOTICE", "README.md", cwd=seed)
            git("commit", "-m", "seed", cwd=seed)
            head = git("rev-parse", "HEAD", cwd=seed)
            git("remote", "add", "origin", str(bare), cwd=seed)
            git("push", "origin", "main", "HEAD:refs/heads/dev", "HEAD:refs/heads/feat/refactoring", cwd=seed)
            first = publish(candidate, "feat/refactoring", str(bare))
            second = publish(candidate, "feat/refactoring", str(bare))
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertEqual(first["commit"], second["commit"])
        self.assertEqual(git("--git-dir", str(bare), "rev-parse", "main"), head)
        self.assertEqual(git("--git-dir", str(bare), "rev-parse", "dev"), head)
        self.assertEqual(git("--git-dir", str(bare), "show", "feat/refactoring:NOTICE"), "preserve")
        # The hub's own files come from this repository and replace what the hub had.
        self.assertEqual(git("--git-dir", str(bare), "show", "feat/refactoring:README.md"),
                         (HUB / "README.md").read_text(encoding="utf-8").strip())
        listing = git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "feat/refactoring").splitlines()
        for relative in HUB_PATHS:
            self.assertTrue(any(path == relative or path.startswith(relative + "/") for path in listing), relative)
        manifest = git("--git-dir", str(bare), "show",
                       "feat/refactoring:plugins/antigravity/algorover/.antigravity-plugin/plugin.json")
        self.assertEqual(json.loads(manifest)["name"], "algorover")
        catalog = json.loads(git("--git-dir", str(bare), "show", "feat/refactoring:.cursor-plugin/marketplace.json"))
        self.assertEqual([item["source"] for item in catalog["plugins"]], ["plugins/cursor/algorover"])

    def test_hub_files_point_at_the_official_repository_and_state_the_licence(self) -> None:
        candidate = self.candidate()
        for name in ("README.md", "README.zh-CN.md", "README.ko.md"):
            text = (candidate / name).read_text(encoding="utf-8")
            self.assertIn("AlgoRover/algorover-hub", text)
            self.assertNotRegex(text, r"marketplace add (?!AlgoRover/algorover-hub)")
            self.assertIn("Apache", text)
            # The one-message install asks for the next step, and the README tells an
            # installing assistant what its reply must contain.
            self.assertIn("give me the exact first message to send", text)
            self.assertIn("/reload-plugins", text)
        self.assertIn("Apache License", (candidate / "LICENSE").read_text(encoding="utf-8"))
        self.assertTrue((candidate / "scripts/check-plugins.mjs").is_file())
        self.assertTrue((candidate / ".github/workflows/check-plugins.yml").is_file())

    def test_a_copy_that_still_names_another_assistant_is_rejected(self) -> None:
        skill = next((self.root / "live" / "skills").rglob("SKILL.md"))
        skill.write_text(skill.read_text(encoding="utf-8") + "\nRestart Cursor afterwards.\n", encoding="utf-8")
        changed = self.root / "named.zip"
        self.pack(self.root / "live", changed)
        with self.assertRaises(Exception):
            build_candidate([changed], self.root / "named", "feat/refactoring")

    def seeded_hub(self, files: dict[str, str]) -> Path:
        """A bare hub whose feat/refactoring branch already holds ``files``."""
        bare = self.root / "hub.git"
        seed = self.root / "hub-seed"
        git("init", "--bare", str(bare))
        git("init", "-b", "feat/refactoring", str(seed))
        for relative, text in files.items():
            path = seed / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-m", "seed", cwd=seed)
        git("remote", "add", "origin", str(bare), cwd=seed)
        git("push", "origin", "feat/refactoring", cwd=seed)
        return bare

    def test_publishing_live_removes_the_retired_research_plugin_and_nothing_else(self) -> None:
        retired = {"name": "algorover-research", "source": "./plugins/x/algorover-research"}
        community = {"name": "community-plugin", "source": "./plugins/x/community-plugin"}
        files = {
            "README.md": "# Maintained in GitHub\n",
            "release.json": json.dumps({
                "schema": "algorover-marketplace-release-v1", "marketplace": "algorover", "branch": "feat/refactoring",
                "products": [{"product": "research", "name": "algorover-research", "version": "0.0.17"}],
            }),
            "plugins/codex/community-plugin/keep.txt": "keep\n",
        }
        for host in ("codex", "claude", "cursor", "codebuddy"):
            files[f"plugins/{host}/algorover-research/resolver.mjs"] = "retired\n"
        for relative in CATALOGS:
            files[relative] = json.dumps({"name": "algorover", "plugins": [retired, community]})
        identity = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        with patch.dict(os.environ, identity):
            bare = self.seeded_hub(files)
            first = publish(self.candidate(), "feat/refactoring", str(bare))
            second = publish(self.candidate("repeat"), "feat/refactoring", str(bare))
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        listing = git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "feat/refactoring").splitlines()
        self.assertFalse([path for path in listing if "algorover-research" in path])
        self.assertIn("plugins/codex/community-plugin/keep.txt", listing)
        self.assertIn("README.md", listing)
        for host in ("codex", "claude", "cursor", "codebuddy"):
            self.assertIn(f"plugins/{host}/algorover/resolver.mjs", listing)
        for relative in CATALOGS:
            catalog = json.loads(git("--git-dir", str(bare), "show", f"feat/refactoring:{relative}"))
            self.assertEqual([item["name"] for item in catalog["plugins"]], ["algorover", "community-plugin"])
        receipt = json.loads(git("--git-dir", str(bare), "show", "feat/refactoring:release.json"))
        self.assertEqual([(item["product"], item["name"]) for item in receipt["products"]], [("live", "algorover")])

    def test_a_retired_product_under_another_plugin_name_is_not_removed(self) -> None:
        files = {"release.json": json.dumps({
            "schema": "algorover-marketplace-release-v1", "marketplace": "algorover", "branch": "feat/refactoring",
            "products": [{"product": "research", "name": "someone-elses-research", "version": "1.0.0"}],
        })}
        identity = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        with patch.dict(os.environ, identity):
            bare = self.seeded_hub(files)
            with self.assertRaisesRegex(ValueError, "product name is invalid"):
                publish(self.candidate(), "feat/refactoring", str(bare))
        self.assertEqual(git("--git-dir", str(bare), "rev-list", "--count", "feat/refactoring"), "1")

    def test_cli_requires_branch_and_does_not_publish_without_execute(self) -> None:
        result = subprocess.run([str(ROOT / "build.sh"), "marketplace-sync", *map(str, self.archives)],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--branch", result.stderr)
        result = subprocess.run([str(ROOT / "build.sh"), "marketplace-sync", *map(str, self.archives),
                                 "--branch", "test", "--output", str(self.root / "cli")],
                                capture_output=True, text=True, check=True)
        self.assertFalse(json.loads(result.stdout)["published"])

    def test_cli_ignores_unrelated_installed_packaging(self) -> None:
        site = self.root / "site"
        package = site / "packaging"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("raise RuntimeError('unrelated packaging imported')\n")
        result = subprocess.run(
            [sys.executable, str(ROOT / "packaging/build_delivery.py"), "marketplace-sync",
             *map(str, self.archives), "--branch", "main", "--output", str(self.root / "shadow-cli")],
            env={**os.environ, "PYTHONPATH": str(site)}, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["published"])


class MarketplaceArchiveSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write_zip(self, product: str, name: str) -> Path:
        directory = self.root / "dist" / f"algorover-{product}-production" / "plugin-artifacts"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_bytes(b"zip")
        return path

    def test_selects_highest_stable_version_per_product(self) -> None:
        self.write_zip("live", "algorover-live-0.0.9.zip")
        highest = self.write_zip("live", "algorover-live-0.0.10.zip")
        self.write_zip("live", "algorover-live-0.0.7+codex.local.zip")
        self.write_zip("live", "notes.zip")
        chosen = production_plugin_candidates(self.root, product="live")
        self.assertEqual([(product, path) for product, path, _ in chosen], [("live", highest)])
        self.assertEqual(chosen[0][2], ["algorover-live-0.0.9.zip"])
        self.assertIn("algorover-live-0.0.10.zip", format_plugin_selection(chosen))
        self.assertIn("未选较低版本: algorover-live-0.0.9.zip", format_plugin_selection(chosen))
        archives, auto = resolve_publication_request([Path("live")], self.root)
        self.assertEqual(archives, [highest])
        self.assertEqual(auto[0][0], "live")
        with self.assertRaisesRegex(ValueError, "once"):
            resolve_publication_request([Path("live"), Path("live")], self.root)
        with self.assertRaisesRegex(ValueError, "specify live"):
            resolve_publication_request([], self.root)
        # A retired product name is not a product any more; it is read as a ZIP path.
        self.assertEqual(resolve_publication_request([Path("research")], self.root), ([Path("research")], None))
        with self.assertRaisesRegex(ValueError, "unknown product"):
            production_plugin_candidates(self.root, product="research")

    def test_ignores_symlink_directory_and_rejects_empty_dist(self) -> None:
        link = self.root / "dist" / "algorover-live-production" / "plugin-artifacts"
        link.parent.mkdir(parents=True)
        target = self.root / "elsewhere"
        target.mkdir()
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation is unavailable")
        (target / "algorover-live-9.9.9.zip").write_bytes(b"zip")
        with self.assertRaisesRegex(ValueError, "no production plugin ZIP"):
            production_plugin_candidates(self.root, product="live")

    def test_confirmation_accepts_only_exact_yes_from_a_terminal(self) -> None:
        chosen = [("live", self.root / "algorover-live-0.0.7.zip", [])]
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdin.readline", return_value="yes\n"):
            confirm_publication(chosen, "dev")
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdin.readline", return_value="y\n"):
            with self.assertRaises(SystemExit):
                confirm_publication(chosen, "dev")
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(SystemExit):
                confirm_publication(chosen, "dev")

    def test_auto_execute_confirms_before_building(self) -> None:
        archive = self.root / "algorover-live-0.0.7.zip"
        args = type("Args", (), {"plugin_zips": [Path("live")], "branch": "dev", "execute": True, "output": self.root / "out"})()
        with patch("packaging.marketplace_sync.production_plugin_candidates", return_value=[("live", archive, [])]), \
             patch("packaging.marketplace_sync.confirm_publication", side_effect=SystemExit("已取消发布")), \
             patch("packaging.marketplace_sync.build_candidate") as build:
            with self.assertRaises(SystemExit):
                synchronize(args)
        build.assert_not_called()

    def test_auto_without_execute_uses_discovered_archives(self) -> None:
        archive = self.root / "algorover-live-0.0.7.zip"
        args = type("Args", (), {"plugin_zips": [Path("live")], "branch": "dev", "execute": False, "output": self.root / "out"})()
        with patch("packaging.marketplace_sync.production_plugin_candidates", return_value=[("live", archive, [])]), \
             patch("packaging.marketplace_sync.confirm_publication") as confirm, \
             patch("packaging.marketplace_sync.build_candidate", side_effect=RuntimeError("built")) as build:
            with self.assertRaisesRegex(RuntimeError, "built"):
                synchronize(args)
        confirm.assert_not_called()
        self.assertEqual(build.call_args.args[0], [archive])
        self.assertFalse(build.call_args.kwargs["execute"])

    def test_github_upload_confirms_before_touching_archives(self) -> None:
        archive = self.root / "algorover-live-0.0.7.zip"
        args = type("Args", (), {"plugin_zips": [Path("live")], "branch": "dev"})()
        with patch("packaging.marketplace_sync.production_plugin_candidates", return_value=[("live", archive, [])]), \
             patch("packaging.marketplace_sync.confirm_publication", side_effect=SystemExit("已取消发布")) as confirm, \
             patch("packaging.build_delivery.selected_plugin_archives") as selected:
            with self.assertRaises(SystemExit):
                github_upload(args)
        selected.assert_not_called()
        self.assertEqual(confirm.call_args.args[1], "dev")
        self.assertEqual(confirm.call_args.kwargs["destination"], "公开插件仓库")

    def test_github_upload_explicit_zip_does_not_prompt(self) -> None:
        args = type("Args", (), {"plugin_zips": [Path("given.zip")], "branch": "dev"})()
        with patch("packaging.build_delivery.selected_plugin_archives", side_effect=RuntimeError("selected")), \
             patch("packaging.marketplace_sync.confirm_publication") as confirm:
            with self.assertRaisesRegex(RuntimeError, "selected"):
                github_upload(args)
        confirm.assert_not_called()

    def test_explicit_zip_does_not_prompt(self) -> None:
        args = type("Args", (), {"plugin_zips": [Path("given.zip")], "branch": "dev", "execute": True, "output": self.root / "out"})()
        with patch("packaging.marketplace_sync.confirm_publication") as confirm, \
             patch("packaging.marketplace_sync.build_candidate", side_effect=RuntimeError("built")):
            with self.assertRaisesRegex(RuntimeError, "built"):
                synchronize(args)
        confirm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
