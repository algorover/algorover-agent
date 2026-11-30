from pathlib import Path
import tempfile
import unittest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_runtime_metadata import remove_local_runtime_metadata


class LocalRuntimeMetadataTests(unittest.TestCase):
    def test_removes_only_known_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".installed-runtime"
            releases = root / "runtime/releases"
            stages = root / "plugins/stages"
            releases.mkdir(parents=True)
            stages.mkdir(parents=True)
            (releases / ".DS_Store").write_bytes(b"x")
            (releases / "keep.txt").write_bytes(b"x")
            (stages / "desktop.ini").write_bytes(b"x")
            remove_local_runtime_metadata(root)
            self.assertFalse((releases / ".DS_Store").exists())
            self.assertFalse((stages / "desktop.ini").exists())
            self.assertTrue((releases / "keep.txt").exists())


if __name__ == "__main__":
    unittest.main()
