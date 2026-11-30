"""Deterministic ZIP Runtime builder; signing remains an external CI authority."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import stat
import uuid
import zipfile

from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.contracts.operation import first_operation_registry
from algorover_core.contracts.runtime_manifest import (
    ArchiveFormat,
    CapabilityAvailability,
    PythonRuntime,
    RUNTIME_MANIFEST_SCHEMA,
    RUNTIME_MANIFEST_VERSION,
    RuntimeComponent,
    RuntimeFile,
    RuntimeFileKind,
    RuntimeManifestEnvelope,
    RuntimeManifestPayload,
    RuntimeProfile,
    RuntimeTarget,
    SbomBinding,
    to_dict,
    validate_relative_path,
    validate_target_path,
)

from .verify import GENERATED_FILESYSTEM_METADATA, sha256_file


@dataclass(frozen=True)
class RuntimeBuildInput:
    release_version: str
    target: RuntimeTarget
    python: PythonRuntime
    profiles: tuple[RuntimeProfile, ...]
    components: tuple[RuntimeComponent, ...]
    capabilities: dict[str, CapabilityAvailability]
    sbom_path: str = "SBOM.spdx.json"
    operation_registry_digest: str | None = None
    executable_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuntimeBuildResult:
    archive_path: Path
    manifest_path: Path
    manifest: RuntimeManifestEnvelope


@dataclass(frozen=True)
class PreparedRuntimeBuild:
    archive_path: Path
    payload: RuntimeManifestPayload


class RuntimeArchiveBuilder:
    """Build one final-layout archive without Python or wheel resolution."""

    def build(
        self,
        source_root: Path,
        archive_path: Path,
        manifest_path: Path,
        build: RuntimeBuildInput,
    ) -> RuntimeBuildResult:
        return self.finalize(self.prepare(source_root, archive_path, build), manifest_path)

    def prepare(
        self,
        source_root: Path,
        archive_path: Path,
        build: RuntimeBuildInput,
    ) -> PreparedRuntimeBuild:
        if source_root.is_symlink() or source_root.is_junction() or not source_root.is_dir():
            raise ContractError("build_root_invalid", "Runtime build root is not a regular directory")
        root = source_root.resolve(strict=True)
        resolved_parent = archive_path.parent.resolve()
        if resolved_parent == root or root in resolved_parent.parents:
            raise ContractError("build_output_inside_root", "Runtime outputs must be outside the build root")
        if build.target.archive_format is not ArchiveFormat.ZIP:
            raise ContractError("archive_format_unsupported", "the dependency-free builder emits ZIP Runtime archives")
        executable_paths = set(build.executable_paths)
        executable_paths.add(build.python.executable)
        files = self._inventory(root, build.target, executable_paths)
        file_by_path = {item.path: item for item in files}
        sbom = file_by_path.get(build.sbom_path)
        if sbom is None:
            raise ContractError("sbom_missing", "Runtime build root has no declared SBOM")
        if build.python.executable not in file_by_path:
            raise ContractError("python_missing", "Runtime build root has no bundled Python executable")

        archive_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_archive = archive_path.with_name(f".{archive_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with zipfile.ZipFile(
                temporary_archive,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=9,
                strict_timestamps=True,
            ) as archive:
                for entry in files:
                    source = root / entry.path
                    info = zipfile.ZipInfo(entry.path, date_time=(1980, 1, 1, 0, 0, 0))
                    info.create_system = 3
                    info.compress_type = zipfile.ZIP_DEFLATED
                    mode = 0o100755 if entry.executable else 0o100644
                    info.external_attr = mode << 16
                    with source.open("rb") as reader, archive.open(info, "w", force_zip64=True) as writer:
                        shutil.copyfileobj(reader, writer, length=1024 * 1024)
            archive_size = temporary_archive.stat().st_size
            archive_digest = sha256_file(temporary_archive)
            payload = RuntimeManifestPayload(
                schema=RUNTIME_MANIFEST_SCHEMA,
                contract_version=RUNTIME_MANIFEST_VERSION,
                release_version=build.release_version,
                symlink_policy="dereference_and_forbid",
                archive_size=archive_size,
                archive_sha256=archive_digest,
                target=build.target,
                python=build.python,
                profiles=build.profiles,
                operation_registry_digest=build.operation_registry_digest or first_operation_registry().registry_digest,
                components=build.components,
                capabilities=dict(build.capabilities),
                files=files,
                sbom=SbomBinding("spdx_json", build.sbom_path, sbom.sha256),
            )
            os.replace(temporary_archive, archive_path)
            return PreparedRuntimeBuild(archive_path, payload)
        finally:
            temporary_archive.unlink(missing_ok=True)

    def finalize(
        self,
        prepared: PreparedRuntimeBuild,
        manifest_path: Path,
    ) -> RuntimeBuildResult:
        if manifest_path.resolve() == prepared.archive_path.resolve():
            raise ContractError("build_output_collision", "archive and manifest outputs must differ")
        if not prepared.archive_path.is_file() or prepared.archive_path.stat().st_size != prepared.payload.archive_size or sha256_file(prepared.archive_path) != prepared.payload.archive_sha256:
            raise ContractError("archive_digest_mismatch", "prepared Runtime archive changed before its manifest was written")
        manifest = RuntimeManifestEnvelope.new(prepared.payload)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_json(manifest_path, to_dict(manifest))
        return RuntimeBuildResult(prepared.archive_path, manifest_path, manifest)

    def _inventory(
        self,
        root: Path,
        target: RuntimeTarget,
        executable_paths: set[str],
    ) -> tuple[RuntimeFile, ...]:
        entries: list[RuntimeFile] = []
        normalized_executables: set[str] = set()
        for relative in executable_paths:
            validate_relative_path(relative)
            validate_target_path(relative, target.os)
            normalized_executables.add(relative)
        for path in sorted(root.rglob("*"), key=lambda value: value.relative_to(root).as_posix()):
            relative = path.relative_to(root).as_posix()
            validate_relative_path(relative)
            validate_target_path(relative, target.os)
            if path.is_symlink() or path.is_junction():
                raise ContractError("build_symlink", "Runtime build root contains a symlink")
            if path.name in GENERATED_FILESYSTEM_METADATA:
                if not path.is_file():
                    raise ContractError("build_file_type", "Runtime filesystem metadata is not a regular file")
                continue
            if path.is_dir():
                continue
            if not path.is_file():
                raise ContractError("build_file_type", "Runtime build root contains a special file")
            executable = relative in normalized_executables or bool(path.stat().st_mode & stat.S_IXUSR)
            entries.append(
                RuntimeFile(
                    relative,
                    RuntimeFileKind.FILE,
                    path.stat().st_size,
                    sha256_file(path),
                    executable,
                )
            )
        if normalized_executables - {item.path for item in entries}:
            raise ContractError("executable_missing", "declared Runtime executable is missing")
        return tuple(entries)


def _atomic_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
