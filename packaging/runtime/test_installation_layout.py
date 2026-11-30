from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

from packaging.runtime.installation_layout import RESOLVER_MODULE, RESOLVER_SOURCE, validate_runtime_layout_owner


class InstallationLayoutTests(unittest.TestCase):
    def archive(self, root: Path, contents: bytes, prefix: str) -> tuple[dict, Path]:
        member = prefix + "/" + RESOLVER_MODULE
        archive = root / "runtime.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(member, contents)
        entry = {"path": member, "kind": "file", "size": len(contents),
                 "sha256": "sha256:" + hashlib.sha256(contents).hexdigest(), "executable": False}
        return {"payload": {"files": [entry]}}, archive

    def test_current_resolver_accepts_platform_paths_and_checkout_line_endings(self) -> None:
        source = RESOLVER_SOURCE.read_text(encoding="utf-8")
        for prefix in ("runtime/python/Lib/site-packages", "runtime/python/lib/python3.12/site-packages"):
            for newline in ("\n", "\r\n"):
                with self.subTest(prefix=prefix, newline=newline), tempfile.TemporaryDirectory() as temporary:
                    manifest, archive = self.archive(Path(temporary), source.replace("\n", newline).encode("utf-8"), prefix)
                    validate_runtime_layout_owner(manifest, archive)

    def test_other_source_cannot_claim_the_current_resolver_identity(self) -> None:
        contents = RESOLVER_SOURCE.with_name("verify.py").read_bytes()
        with tempfile.TemporaryDirectory() as temporary:
            manifest, archive = self.archive(Path(temporary), contents, "runtime/python/Lib/site-packages")
            with self.assertRaisesRegex(SystemExit, "incompatible.*rebuild"):
                validate_runtime_layout_owner(manifest, archive)

    def test_member_digest_is_verified_before_source_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manifest, archive = self.archive(Path(temporary), RESOLVER_SOURCE.read_bytes(), "runtime/python/Lib/site-packages")
            manifest["payload"]["files"][0]["sha256"] = "sha256:" + hashlib.sha256(b"").hexdigest()
            with self.assertRaisesRegex(SystemExit, "differs from its manifest"):
                validate_runtime_layout_owner(manifest, archive)

    def test_missing_and_ambiguous_owner_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manifest, archive = self.archive(Path(temporary), RESOLVER_SOURCE.read_bytes(), "runtime/python/Lib/site-packages")
            entry = manifest["payload"]["files"][0]
            for entries in ([], [entry, entry]):
                with self.subTest(count=len(entries)), self.assertRaisesRegex(SystemExit, "missing or ambiguous"):
                    validate_runtime_layout_owner({"payload": {"files": entries}}, archive)

    @unittest.skipUnless(os.environ.get("ALGOROVER_TEST_INCOMPATIBLE_RUNTIME_ARTIFACT"), "requires a real incompatible Runtime artifact")
    def test_real_incompatible_artifact_is_rejected_before_delivery_output(self) -> None:
        from packaging import build_delivery

        artifact = Path(os.environ["ALGOROVER_TEST_INCOMPATIBLE_RUNTIME_ARTIFACT"])
        receipt = json.loads((artifact / "build-receipt.json").read_text(encoding="utf-8"))
        with self.assertRaisesRegex(SystemExit, "incompatible.*rebuild"):
            build_delivery.validate_artifact(artifact, receipt["product"], receipt["version"])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "delivery"
            args = SimpleNamespace(product=receipt["product"], version=receipt["version"], output=output,
                                   manifest=artifact / "RUNTIME.json", archive=artifact / "runtime.zip",
                                   target_id=receipt["target_id"], plugin_mode="release", plugin_cachebuster=None)
            with self.assertRaisesRegex(SystemExit, "incompatible.*rebuild"):
                build_delivery.build(args)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
