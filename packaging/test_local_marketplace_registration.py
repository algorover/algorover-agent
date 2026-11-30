"""Repository relocation must not destroy installed plugins or other sources."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from packaging import build_delivery


class LocalMarketplaceRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        environment = patch.dict(build_delivery.os.environ, {"CODEX_HOME": str(self.root)})
        environment.start()
        self.addCleanup(environment.stop)
        self.config = self.root / "config.toml"

    def write_sources(self, sources: dict[str, tuple[str, Path]]) -> bytes:
        text = '# preserve comments\nmodel = "fixture"\n'
        for name, (kind, source) in sources.items():
            text += f'[marketplaces.{name}]\nsource_type = {json.dumps(kind)}\nsource = {json.dumps(str(source))}\n'
        text += '[plugins."algorover-local@algorover-local-live"]\nenabled = true\n'
        self.config.write_text(text, encoding="utf-8")
        return self.config.read_bytes()

    def old_source(self, product: str) -> Path:
        return self.root / "old/.local/algorover-delivery" / product / "marketplace"

    def test_repairs_live_and_retired_research_sources_before_list_and_backs_up_original(self) -> None:
        original = self.write_sources({f"algorover-local-{product}": ("local", self.old_source(product)) for product in ("live", "research")})
        sentinel = self.root / "plugins/cache/sentinel"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("keep")
        marketplace = self.root / "current"
        with patch.object(build_delivery, "run_codex", side_effect=[{}, {}, {"marketplaces": []}, {"name": "algorover-local-live"}]) as run:
            build_delivery.ensure_marketplace_registration("algorover-local-live", marketplace)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["marketplace", "remove", "algorover-local-live"],
            ["marketplace", "remove", "algorover-local-research"],
            ["marketplace", "list"],
            ["marketplace", "add", "./" + Path(build_delivery.os.path.relpath(marketplace, build_delivery.ROOT)).as_posix()],
        ])
        backups = list(self.root.glob("config.algorover-backup-*.toml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertEqual(sentinel.read_text(), "keep")

    def test_other_names_git_sources_and_custom_paths_are_not_removed(self) -> None:
        self.write_sources({
            "unrelated": ("local", self.old_source("live")),
            "algorover-local-live": ("git", self.old_source("live")),
            "algorover-local-research": ("local", self.root / "custom-missing"),
        })
        with patch.object(build_delivery, "run_codex") as run:
            build_delivery.repair_stale_local_marketplaces()
        run.assert_not_called()
        self.assertEqual(list(self.root.glob("config.algorover-backup-*")), [])

    def test_relative_source_uses_current_checkout_not_callers_cwd(self) -> None:
        relative = Path(".local/algorover-delivery/live/marketplace")
        for checkout in (self.root / "first-checkout", self.root / "renamed-checkout"):
            with self.subTest(checkout=checkout), patch.object(build_delivery, "ROOT", checkout), patch.object(
                build_delivery, "run_codex", side_effect=[{"marketplaces": []}, {"name": "algorover-local-live"}],
            ) as run:
                build_delivery.ensure_marketplace_registration("algorover-local-live", relative)
                run.assert_called_with(["marketplace", "add", "./.local/algorover-delivery/live/marketplace"])

    def test_codex_subprocess_uses_repository_root_as_cwd(self) -> None:
        checkout = self.root / "renamed-checkout"
        with patch.object(build_delivery, "ROOT", checkout), patch.object(build_delivery, "codex_executable", return_value="codex"), patch.object(
            build_delivery.subprocess, "run", return_value=build_delivery.subprocess.CompletedProcess([], 0, '{"marketplaces": []}', ""),
        ) as run:
            build_delivery.run_codex(["marketplace", "list"])
        self.assertEqual(run.call_args.kwargs["cwd"], checkout)

    def test_existing_conflicting_root_is_preserved(self) -> None:
        source = self.old_source("live")
        source.mkdir(parents=True)
        self.write_sources({"algorover-local-live": ("local", source)})
        with patch.object(build_delivery, "run_codex", return_value={"marketplaces": [{"name": "algorover-local-live", "root": str(source)}]}) as run:
            with self.assertRaisesRegex(SystemExit, "another root"):
                build_delivery.ensure_marketplace_registration("algorover-local-live", self.root / "new")
        run.assert_called_once_with(["marketplace", "list"])

    def test_dangling_source_symlink_is_preserved(self) -> None:
        source = self.old_source("live")
        source.parent.mkdir(parents=True)
        source.symlink_to(self.root / "missing", target_is_directory=True)
        self.write_sources({"algorover-local-live": ("local", source)})
        with patch.object(build_delivery, "run_codex") as run:
            build_delivery.repair_stale_local_marketplaces()
        run.assert_not_called()

    def test_remove_failure_stops_registration_with_backup_available(self) -> None:
        original = self.write_sources({"algorover-local-live": ("local", self.old_source("live"))})
        with patch.object(build_delivery, "run_codex", side_effect=SystemExit("remove failed")) as run:
            with self.assertRaisesRegex(SystemExit, "remove failed"):
                build_delivery.ensure_marketplace_registration("algorover-local-live", self.root / "new")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(next(self.root.glob("config.algorover-backup-*.toml")).read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
