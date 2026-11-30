from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from .runner import SOURCE_DIRECTORIES, container_environment, snapshot_sources


class DockerRuntimeSourceTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "Mac Docker dispatch")
    def test_partial_core_identity_fails_before_docker(self) -> None:
        root = Path(__file__).resolve().parents[3]
        result = subprocess.run([
            sys.executable, "-S", str(root / "packaging/build_delivery.py"), "platform", "live",
            "linux-arm64-glibc235-cp312", "--backtest-core-sha256", "sha256:" + "0" * 64,
        ], cwd=root.parent, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires --backtest-core-wheel", result.stderr)

    def test_snapshot_uses_current_sources_and_excludes_local_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "moved checkout with spaces"
            for name in SOURCE_DIRECTORIES:
                path = root / name
                path.mkdir(parents=True)
                (path / "current.py").write_text("VALUE = 42\n")
            (root / "build.sh").write_text("exit 0\n")
            for name in (".git", ".venv", "node_modules", ".local", "dist"):
                excluded = root / "apps" / name
                excluded.mkdir()
                (excluded / "private.txt").write_text("excluded\n")
            (root / "apps/.env").write_text("EXCLUDED=1\n")
            destination = Path(directory) / "snapshot"
            snapshot_sources(root, destination)
            for name in SOURCE_DIRECTORIES:
                self.assertEqual((destination / name / "current.py").read_bytes(), (root / name / "current.py").read_bytes())
            self.assertEqual(sorted(path.name for path in (destination / "apps").iterdir()), ["current.py"])

    def test_snapshot_rejects_source_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            (root / "apps").mkdir(parents=True)
            (root / "outside.py").write_text("VALUE = 1\n")
            (root / "apps/linked.py").symlink_to(root / "outside.py")
            with self.assertRaisesRegex(SystemExit, "symbolic links"):
                snapshot_sources(root, Path(directory) / "snapshot")

    def test_proxy_translation_keeps_credentials_and_loopback_bypass(self) -> None:
        arguments = container_environment({"https_proxy": "http://localhost-user:password@127.0.0.1:7890", "NO_PROXY": ""})
        self.assertEqual(arguments["https_proxy"], "http://localhost-user:password@host.docker.internal:7890")
        self.assertEqual(arguments["NO_PROXY"], "127.0.0.1,localhost")
        self.assertEqual(container_environment({"UNRELATED_SECRET": "excluded"}), {"NO_PROXY": "127.0.0.1,localhost"})
