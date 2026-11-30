from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import (
    ArchiveFormat,
    CapabilityAvailability,
    PythonRuntime,
    RuntimeComponent,
    RuntimeFile,
    RuntimeFileKind,
    RuntimeManifestEnvelope,
    RuntimeProfile,
    RuntimeTarget,
    TargetOs,
)
from algorover_runtime_host.release import (
    RuntimeArchiveBuilder,
    RuntimeArtifactVerifier,
    RuntimeBuildInput,
    RuntimePlatform,
)
from algorover_runtime_host.release.verify import GENERATED_FILESYSTEM_METADATA, sha256_file


class RuntimeReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.platform = RuntimePlatform.current()
        self.verifier = RuntimeArtifactVerifier(self.platform)

    def _target(self) -> RuntimeTarget:
        if self.platform.os is TargetOs.LINUX:
            return RuntimeTarget(self.platform.os, self.platform.arch, "ubuntu-22.04", "glibc", "2.35", ArchiveFormat.ZIP)
        return RuntimeTarget(self.platform.os, self.platform.arch, "13.0" if self.platform.os is TargetOs.MACOS else "10.0", None, None, ArchiveFormat.ZIP)

    def test_current_reports_detected_values_for_unsupported_platform(self) -> None:
        with patch("sys.platform", "mystery"), patch("platform.machine", return_value="odd-cpu"):
            with self.assertRaisesRegex(
                ContractError,
                r"sys\.platform='mystery'.*machine='odd-cpu'",
            ):
                RuntimePlatform.current()

    def _source(self, parent: Path, marker: str) -> Path:
        root = parent / f"source-{marker}"
        python = root / "runtime" / "python" / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.write_bytes(f"#!/bin/sh\n# {marker}\nexit 0\n".encode("ascii"))
        python.chmod(0o755)
        (root / "app").mkdir()
        (root / "app" / "host.whl").write_text(f"host-{marker}", encoding="utf-8")
        (root / "SBOM.spdx.json").write_text(
            json.dumps({"spdxVersion": "SPDX-2.3", "name": f"runtime-{marker}"}),
            encoding="utf-8",
        )
        return root

    def _build(self, parent: Path, marker: str):
        root = self._source(parent, marker)
        archive = parent / f"runtime-{marker}.zip"
        manifest_path = parent / f"runtime-{marker}.manifest.json"
        build = RuntimeBuildInput(
            release_version=f"1.0.{int(marker)}",
            target=self._target(),
            python=PythonRuntime("cpython", "3.12.14", "cp312", "runtime/python/bin/python3", True, False),
            profiles=(RuntimeProfile.LIVE,),
            components=(
                RuntimeComponent("algorover-host", "1.0.0", f"sha256:{'a' * 64}"),
                RuntimeComponent("python-runtime", "3.12.14", f"sha256:{'c' * 64}"),
            ),
            capabilities={
                "longbridge": CapabilityAvailability(False, "test_disabled"),
                "nautilus": CapabilityAvailability(True, None),
            },
        )
        return RuntimeArchiveBuilder().build(root, archive, manifest_path, build)

    def test_nested_os_metadata_does_not_change_build_or_installed_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._build(parent, "1")
            root = parent / "source-1"
            for directory in (root, root / "runtime/python/bin", root / "app"):
                for name in GENERATED_FILESYSTEM_METADATA:
                    (directory / name).write_text("OS generated")
            payload = first.manifest.payload
            build = RuntimeBuildInput(payload.release_version, payload.target, payload.python,
                                      payload.profiles, payload.components, payload.capabilities)
            second = RuntimeArchiveBuilder().build(root, parent / "second.zip", parent / "second.json", build)
            self.assertEqual(first.manifest.runtime_id, second.manifest.runtime_id)
            self.assertEqual(first.archive_path.read_bytes(), second.archive_path.read_bytes())
            self.verifier.verify_tree(root, first.manifest)
            (root / "app/.DS_Store").write_text("regenerated while installed")
            self.verifier.verify_tree(root, first.manifest)
            self.assertTrue((root / "app/.DS_Store").exists())
            (root / "app/unknown.py").write_text("not declared")
            with self.assertRaisesRegex(ContractError, "inventory differs"):
                self.verifier.verify_tree(root, first.manifest)

    def test_declared_legacy_metadata_still_requires_exact_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._build(parent, "1")
            root = parent / "source-1"
            metadata = root / "app/.DS_Store"
            metadata.write_bytes(b"original")
            entry = RuntimeFile("app/.DS_Store", RuntimeFileKind.FILE, 8, sha256_file(metadata), False)
            payload = replace(first.manifest.payload, files=tuple(sorted((*first.manifest.payload.files, entry), key=lambda item: item.path)))
            manifest = RuntimeManifestEnvelope.new(payload)
            self.verifier.verify_tree(root, manifest)
            metadata.write_bytes(b"tampered")
            with self.assertRaisesRegex(ContractError, "digest differs"):
                self.verifier.verify_tree(root, manifest)
            # A Host start reads metadata only: same size passes, another size does not.
            self.verifier.verify_tree(root, manifest, content=False)
            metadata.write_bytes(b"truncated")
            with self.assertRaisesRegex(ContractError, "size differs"):
                self.verifier.verify_tree(root, manifest, content=False)
            metadata.write_bytes(b"tampered")
            metadata.unlink()
            with self.assertRaisesRegex(ContractError, "inventory differs"):
                self.verifier.verify_tree(root, manifest)

    def test_os_metadata_directories_and_links_are_not_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._build(parent, "1")
            root = parent / "source-1"
            metadata = root / "app/.DS_Store"
            metadata.mkdir()
            with self.assertRaisesRegex(ContractError, "not a regular file"):
                self.verifier.verify_tree(root, first.manifest)
            with self.assertRaisesRegex(ContractError, "not a regular file"):
                RuntimeArchiveBuilder()._inventory(root, self._target(), set())
            metadata.rmdir()
            try:
                metadata.symlink_to(root / "SBOM.spdx.json")
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaisesRegex(ContractError, "symlink"):
                self.verifier.verify_tree(root, first.manifest)
            with self.assertRaisesRegex(ContractError, "symlink"):
                RuntimeArchiveBuilder()._inventory(root, self._target(), set())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFO check")
    def test_special_files_are_rejected_without_opening_them(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._build(parent, "1")
            root = parent / "source-1"
            for name in (".DS_Store", "unexpected.pipe"):
                with self.subTest(name=name):
                    path = root / "app" / name
                    os.mkfifo(path)
                    try:
                        with self.assertRaises(ContractError):
                            self.verifier.verify_tree(root, first.manifest)
                        with self.assertRaises(ContractError):
                            RuntimeArchiveBuilder()._inventory(root, self._target(), set())
                    finally:
                        path.unlink()

    def test_build_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first = self._build(parent, "1")
            duplicate_archive = parent / "duplicate.zip"
            duplicate_manifest = parent / "duplicate.json"
            duplicate = RuntimeArchiveBuilder().build(
                parent / "source-1",
                duplicate_archive,
                duplicate_manifest,
                RuntimeBuildInput(
                    "1.0.1",
                    self._target(),
                    first.manifest.payload.python,
                    first.manifest.payload.profiles,
                    first.manifest.payload.components,
                    first.manifest.payload.capabilities,
                ),
            )
            self.assertEqual(first.archive_path.read_bytes(), duplicate.archive_path.read_bytes())
            self.assertEqual(first.manifest.runtime_id, duplicate.manifest.runtime_id)


if __name__ == "__main__":
    unittest.main()
