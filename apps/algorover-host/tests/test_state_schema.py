import json
from pathlib import Path
import tempfile
import unittest

from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.state_schema import admit_state


class StateSchemaTests(unittest.TestCase):
    def test_baseline_admission_preserves_data_and_retries_without_rewrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "account-data"
            data.write_bytes(b"preserve")
            admit_state(root, "live")
            marker = root / "runtime-state-format.json"
            stamp = marker.stat().st_mtime_ns
            admit_state(root, "live")
            self.assertEqual(marker.stat().st_mtime_ns, stamp)
            self.assertEqual(data.read_bytes(), b"preserve")

    def test_newer_or_other_product_state_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            admit_state(root, "live")
            path = root / "runtime-state-format.json"
            before = path.read_bytes()
            # A root another product marked is refused and left as it is.
            foreign = json.dumps({**json.loads(before), "product": "other"}).encode()
            path.write_bytes(foreign)
            with self.assertRaises(ContractError) as other:
                admit_state(root, "live")
            self.assertEqual(other.exception.code, "product_state_incompatible")
            self.assertEqual(path.read_bytes(), foreign)
            with self.assertRaises(ContractError) as unknown:
                admit_state(root, "other")
            self.assertEqual(unknown.exception.code, "product_state_invalid")
            self.assertEqual(path.read_bytes(), foreign)
            value = json.loads(before)
            value["version"] = 2
            path.write_text(json.dumps(value))
            with self.assertRaises(ContractError) as failure:
                admit_state(root, "live")
            self.assertEqual(failure.exception.code, "product_state_incompatible")
            self.assertEqual(json.loads(path.read_text())["version"], 2)
