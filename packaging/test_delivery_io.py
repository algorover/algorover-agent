from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from delivery_io import atomic_copy, atomic_json, canonical, digest_bytes, digest_file, load_json


class DeliveryIoTests(unittest.TestCase):
    def test_canonical_json_is_stable_and_rejects_nan(self) -> None:
        self.assertEqual(canonical({"b": 2, "a": 1}), b'{"a":1,"b":2}')
        with self.assertRaises(ValueError):
            canonical({"value": float("nan")})

    def test_atomic_json_and_copy_replace_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            destination = root / "nested" / "destination.bin"
            source.write_bytes(b"payload")
            atomic_copy(source, destination)
            self.assertEqual(destination.read_bytes(), b"payload")

            document = root / "nested" / "document.json"
            atomic_json(document, {"z": 2, "a": 1})
            self.assertEqual(json.loads(document.read_text()), {"a": 1, "z": 2})
            self.assertEqual(load_json(document), {"a": 1, "z": 2})
            self.assertEqual(digest_file(source), digest_bytes(b"payload"))
            self.assertFalse(any(path.name.endswith(".tmp") for path in root.rglob("*")))

    def test_load_json_requires_object_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "list.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(SystemExit):
                load_json(path)


if __name__ == "__main__":
    unittest.main()
