"""Deterministic public plugin packages containing only audited router content."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import uuid
import zipfile

from algorover_core.contracts.runtime_manifest import RuntimeProfile

from .staging import PluginArchiveAuditor, _content_digest, _json_bytes, _read_public_template, _validate_template_files
from algorover_runtime_host.release.verify import sha256_file


@dataclass(frozen=True)
class PluginPackageResult:
    archive_path: Path
    plugin_content_digest: str
    archive_sha256: str
    archive_size: int


class PluginArchiveBuilder:
    def build(self, template_root: Path, archive_path: Path, profile: RuntimeProfile, *, version: str | None = None) -> PluginPackageResult:
        files = _read_public_template(template_root, profile)
        if version is not None:
            for relative in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
                manifest = json.loads(files[relative].decode("utf-8"))
                manifest["version"] = version
                files[relative] = _json_bytes(manifest)
            _validate_template_files(files, profile)
        content_digest = _content_digest(files)
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = archive_path.with_name(f".{archive_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
                for relative, data in sorted(files.items()):
                    info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                    info.create_system = 3
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100644 << 16
                    archive.writestr(info, data)
            PluginArchiveAuditor().audit_zip(temporary, profile)
            os.replace(temporary, archive_path)
            return PluginPackageResult(
                archive_path,
                content_digest,
                sha256_file(archive_path),
                archive_path.stat().st_size,
            )
        finally:
            temporary.unlink(missing_ok=True)
