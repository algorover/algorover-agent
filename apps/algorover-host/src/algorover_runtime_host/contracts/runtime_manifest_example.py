"""The example Runtime manifest written into ``contracts/runtime/v1/examples`` and used by contract tests."""

from __future__ import annotations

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
    TargetArch,
    TargetOs,
)

from .operation import first_operation_registry


def linux_example_manifest() -> RuntimeManifestEnvelope:
    digest = lambda character: f"sha256:{character * 64}"
    payload = RuntimeManifestPayload(
        schema=RUNTIME_MANIFEST_SCHEMA,
        contract_version=RUNTIME_MANIFEST_VERSION,
        release_version="0.1.0",
        symlink_policy="dereference_and_forbid",
        archive_size=65536,
        archive_sha256=digest("0"),
        target=RuntimeTarget(
            TargetOs.LINUX,
            TargetArch.AMD64,
            "ubuntu-22.04",
            "glibc",
            "2.35",
            ArchiveFormat.TAR_ZSTD,
        ),
        python=PythonRuntime(
            "cpython",
            "3.12.12",
            "cp312",
            "runtime/python/bin/python3",
            True,
            False,
        ),
        profiles=(RuntimeProfile.LIVE,),
        operation_registry_digest=first_operation_registry().registry_digest,
        components=(
            RuntimeComponent("algorover-host", "0.1.0", digest("2")),
            RuntimeComponent("python-runtime", "3.12.12", digest("3")),
        ),
        capabilities={
            "longbridge": CapabilityAvailability(False, "linux_initial_release_disabled"),
            "nautilus": CapabilityAvailability(True, None),
            "async_job_fixture": CapabilityAvailability(True, None),
            "catalog": CapabilityAvailability(True, None),
        },
        files=(
            RuntimeFile("SBOM.spdx.json", RuntimeFileKind.FILE, 1024, digest("4"), False),
            RuntimeFile("bin/algorover-host", RuntimeFileKind.FILE, 4096, digest("5"), True),
            RuntimeFile(
                "runtime/python/bin/python3", RuntimeFileKind.FILE, 8192, digest("6"), True
            ),
        ),
        sbom=SbomBinding("spdx_json", "SBOM.spdx.json", digest("4")),
    )
    return RuntimeManifestEnvelope.new(payload)
