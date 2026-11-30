"""Archive, platform and installed-tree verification for immutable Runtime releases."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import stat

from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import (
    RuntimeFileKind,
    RuntimeManifestEnvelope,
    TargetArch,
    TargetOs,
)


_CHUNK_BYTES = 1024 * 1024
GENERATED_FILESYSTEM_METADATA = frozenset((".DS_Store", "Thumbs.db", "desktop.ini"))
_MACHINE_ALIASES = {
    "arm64": TargetArch.ARM64,
    "aarch64": TargetArch.ARM64,
    "x86_64": TargetArch.AMD64,
    "amd64": TargetArch.AMD64,
}
# https://learn.microsoft.com/windows/win32/api/sysinfoapi/ns-sysinfoapi-system_info
_WINDOWS_PROCESSOR_ARCHITECTURE = {
    9: "AMD64",   # PROCESSOR_ARCHITECTURE_AMD64
    12: "ARM64",  # PROCESSOR_ARCHITECTURE_ARM64
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _windows_native_machine() -> str:
    """Return the native CPU architecture via GetNativeSystemInfo.

    CPython's platform.machine() on Windows prefers WMI and only then falls back
    to PROCESSOR_* environment variables. Host starts with a cleaned environment,
    so a transient WMI failure previously surfaced as an empty machine string.
    """
    import ctypes
    from ctypes import wintypes

    class SYSTEM_INFO(ctypes.Structure):
        _fields_ = [
            ("wProcessorArchitecture", wintypes.WORD),
            ("wReserved", wintypes.WORD),
            ("dwPageSize", wintypes.DWORD),
            ("lpMinimumApplicationAddress", wintypes.LPVOID),
            ("lpMaximumApplicationAddress", wintypes.LPVOID),
            ("dwActiveProcessorMask", ctypes.c_size_t),
            ("dwNumberOfProcessors", wintypes.DWORD),
            ("dwProcessorType", wintypes.DWORD),
            ("dwAllocationGranularity", wintypes.DWORD),
            ("wProcessorLevel", wintypes.WORD),
            ("wProcessorRevision", wintypes.WORD),
        ]

    info = SYSTEM_INFO()
    ctypes.windll.kernel32.GetNativeSystemInfo(ctypes.byref(info))
    return _WINDOWS_PROCESSOR_ARCHITECTURE.get(int(info.wProcessorArchitecture), "")


def _detect_machine(system_platform: str) -> str:
    machine = platform.machine() or ""
    if machine:
        return machine
    if system_platform == "win32":
        return _windows_native_machine()
    try:
        return os.uname().machine or ""
    except AttributeError:
        return ""


@dataclass(frozen=True)
class RuntimePlatform:
    os: TargetOs
    arch: TargetArch
    os_version: str | None = None
    libc_family: str | None = None
    libc_version: str | None = None

    @classmethod
    def current(cls) -> "RuntimePlatform":
        system_platform = __import__("sys").platform
        os_name = {"darwin": TargetOs.MACOS, "win32": TargetOs.WINDOWS, "linux": TargetOs.LINUX}.get(system_platform)
        machine_value = _detect_machine(system_platform)
        architecture = _MACHINE_ALIASES.get(machine_value.lower())
        if os_name is None or architecture is None:
            raise ContractError(
                "unsupported_platform",
                f"current Runtime platform is unsupported (sys.platform={system_platform!r}, machine={machine_value!r})",
            )
        libc_name, libc_version = platform.libc_ver() if os_name is TargetOs.LINUX else (None, None)
        if os_name is TargetOs.MACOS:
            os_version = platform.mac_ver()[0] or None
        elif os_name is TargetOs.WINDOWS:
            os_version = platform.version() or None
        else:
            os_version = None
        return cls(os_name, architecture, os_version, libc_name or None, libc_version or None)

    def require_compatible(self, manifest: RuntimeManifestEnvelope) -> None:
        target = manifest.payload.target
        if target.os is not self.os or target.arch is not self.arch:
            raise ContractError("target_mismatch", "Runtime OS or architecture differs")
        if target.minimum_os_version is not None and self.os in {TargetOs.MACOS, TargetOs.WINDOWS}:
            if self.os_version is None or _version_tuple(self.os_version) < _version_tuple(target.minimum_os_version):
                raise ContractError("os_version_mismatch", "Runtime requires a newer operating system")
        if target.os is TargetOs.LINUX:
            if self.libc_family != target.libc_family or self.libc_version is None:
                raise ContractError("libc_mismatch", "Runtime libc family differs")
            if _version_tuple(self.libc_version) < _version_tuple(target.minimum_libc_version or ""):
                raise ContractError("libc_mismatch", "Runtime requires a newer glibc")


@dataclass(frozen=True)
class RuntimeArtifactVerifier:
    platform: RuntimePlatform

    def verify_archive(self, archive_path: Path, manifest: RuntimeManifestEnvelope) -> None:
        if archive_path.is_symlink() or not archive_path.is_file():
            raise ContractError("archive_missing", "Runtime archive is not a regular file")
        path = archive_path.resolve(strict=True)
        self.platform.require_compatible(manifest)
        if path.stat().st_size != manifest.payload.archive_size:
            raise ContractError("archive_size_mismatch", "Runtime archive size differs")
        if sha256_file(path) != manifest.payload.archive_sha256:
            raise ContractError("archive_digest_mismatch", "Runtime archive digest differs")

    def verify_tree(
        self,
        runtime_root: Path,
        manifest: RuntimeManifestEnvelope,
        *,
        allow_installed_manifest: bool = False,
        content: bool = True,
    ) -> None:
        """Compare the installed tree with the manifest.

        With ``content=False`` file bytes are not read: inventory, file type, size and
        executable mode are still checked. An ordinary Host start uses it, because hashing
        the whole tree took about a minute on Windows; installation, repair and the
        bootstrap's check after a failed start hash every file.
        """
        if runtime_root.is_symlink() or runtime_root.is_junction() or not runtime_root.is_dir():
            raise ContractError("runtime_missing", "Runtime root is not a regular directory")
        root = _extended_windows_path(runtime_root.resolve(strict=True))
        self.platform.require_compatible(manifest)
        expected = {item.path: item for item in manifest.payload.files}
        expected_files = {
            relative: entry
            for relative, entry in expected.items()
            if entry.kind is RuntimeFileKind.FILE
        }
        actual_files: dict[str, Path] = {}
        for path in root.rglob("*"):
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or path.is_junction():
                raise ContractError("runtime_symlink", "installed Runtime contains a symlink")
            if path.name in GENERATED_FILESYSTEM_METADATA:
                if not path.is_file():
                    raise ContractError("runtime_file_mismatch", "Runtime filesystem metadata is not a regular file")
                if relative not in expected:
                    continue
            if allow_installed_manifest and relative == "RUNTIME.json":
                continue
            if path.is_file():
                actual_files[relative] = path
            elif not path.is_dir():
                raise ContractError("runtime_file_mismatch", "Runtime contains a special file")
        if set(actual_files) != set(expected_files):
            raise ContractError("runtime_inventory_mismatch", "installed Runtime inventory differs")
        for relative, entry in expected.items():
            path = root / relative
            if entry.kind is RuntimeFileKind.DIRECTORY:
                if not path.is_dir():
                    raise ContractError("runtime_file_mismatch", "Runtime directory type differs")
                continue
            if not path.is_file() or path.stat().st_size != entry.size:
                raise ContractError("runtime_file_mismatch", "Runtime file type or size differs")
            if content and sha256_file(path) != entry.sha256:
                raise ContractError("runtime_file_digest_mismatch", "Runtime file digest differs")
            if os.name != "nt" and entry.executable != bool(path.stat().st_mode & stat.S_IXUSR):
                raise ContractError("runtime_mode_mismatch", "Runtime executable mode differs")


def _extended_windows_path(path: Path) -> Path:
    """Allow verification of Runtime members beyond MAX_PATH on Windows."""
    if os.name == "nt":
        value = str(path)
        if not value.startswith("\\\\?\\"):
            return Path("\\\\?\\" + value)
    return path


def _version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError as error:
        raise ContractError("libc_mismatch", "libc version is invalid") from error
