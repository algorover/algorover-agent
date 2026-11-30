from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from prepare_local_server_env import prepare


class LocalEnvironmentTests(unittest.TestCase):
    def test_server_and_publisher_read_one_isolated_environment(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            source, target = directory / "source.env", directory / "target.env"
            original = "MYSQL_HOST=remote.invalid\nMYSQL_DATABASE=existing\nPACKAGE_STORAGE_ROOT=../tmp/local-debug/server-storage\nPUBLIC_ORIGIN=https://remote.invalid\nPUBLISHER_SHARED_TOKEN=test-token\nPUBLISHER_EMAILS=old@example.test\n"
            source.write_text(original)
            prepare(source, target)
            result = target.read_text()
            self.assertIn('MYSQL_HOST="127.0.0.1"', result)
            self.assertIn("MYSQL_DATABASE=existing", result)
            self.assertIn(f'PACKAGE_STORAGE_ROOT="{(directory / "../tmp/local-debug/server-storage").resolve()}"', result)
            self.assertIn('PUBLIC_ORIGIN="http://127.0.0.1:18080"', result)
            self.assertIn("PUBLISHER_SHARED_TOKEN=test-token", result)
            self.assertNotIn("PUBLISHER_EMAILS", result)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(source.read_text(), original)

    def test_requires_storage_root_in_source_environment(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            source, target = directory / "source.env", directory / "target.env"
            source.write_text("MYSQL_DATABASE=algo_rover\n")
            with self.assertRaisesRegex(ValueError, "PACKAGE_STORAGE_ROOT"):
                prepare(source, target)
