"""Signed, content-addressed Runtime Manifest V1."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import re
import unicodedata

from .canonical import json_value, sha256_digest
from .errors import (
    ContractError,
    optional_string,
    require_bool,
    require_exact_keys,
    require_int,
    require_list,
    require_mapping,
    require_string,
)
from .version import ContractVersion, contract_version_schema


RUNTIME_MANIFEST_SCHEMA = "algorover-runtime-manifest-v1"
RUNTIME_MANIFEST_VERSION = ContractVersion(1, 0)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")


class RuntimeProfile(StrEnum):
    LIVE = "live"


class TargetOs(StrEnum):
    MACOS = "macos"
    WINDOWS = "windows"
    LINUX = "linux"


class TargetArch(StrEnum):
    ARM64 = "arm64"
    AMD64 = "amd64"


class ArchiveFormat(StrEnum):
    TAR_ZSTD = "tar_zstd"
    ZIP = "zip"
    PKG = "pkg"
    EXE = "exe"


class RuntimeFileKind(StrEnum):
    FILE = "file"
    DIRECTORY = "directory"


@dataclass(frozen=True)
class RuntimeTarget:
    os: TargetOs
    arch: TargetArch
    minimum_os_version: str | None
    libc_family: str | None
    minimum_libc_version: str | None
    archive_format: ArchiveFormat

    @classmethod
    def from_dict(cls, value: object) -> "RuntimeTarget":
        mapping = require_exact_keys(
            value,
            required={
                "os",
                "arch",
                "minimum_os_version",
                "libc_family",
                "minimum_libc_version",
                "archive_format",
            },
            context="runtime target",
        )
        try:
            target = cls(
                TargetOs(require_string(mapping["os"], "target.os")),
                TargetArch(require_string(mapping["arch"], "target.arch")),
                optional_string(mapping["minimum_os_version"], "target.minimum_os_version"),
                optional_string(mapping["libc_family"], "target.libc_family"),
                optional_string(mapping["minimum_libc_version"], "target.minimum_libc_version"),
                ArchiveFormat(require_string(mapping["archive_format"], "target.archive_format")),
            )
        except ValueError as error:
            raise ContractError("invalid_enum", "runtime target enum is invalid") from error
        target.validate()
        return target

    def validate(self) -> None:
        if self.os is TargetOs.LINUX:
            if self.libc_family != "glibc" or self.minimum_libc_version != "2.35":
                raise ContractError(
                    "unsupported_target", "initial Linux Runtime requires glibc 2.35"
                )
        elif self.libc_family is not None or self.minimum_libc_version is not None:
            raise ContractError("invalid_target", "non-Linux Runtime cannot declare libc")


@dataclass(frozen=True)
class PythonRuntime:
    implementation: str
    version: str
    abi: str
    executable: str
    isolated: bool
    user_site_enabled: bool

    @classmethod
    def from_dict(cls, value: object) -> "PythonRuntime":
        mapping = require_exact_keys(
            value,
            required={
                "implementation",
                "version",
                "abi",
                "executable",
                "isolated",
                "user_site_enabled",
            },
            context="python runtime",
        )
        runtime = cls(
            require_string(mapping["implementation"], "python.implementation"),
            require_string(mapping["version"], "python.version"),
            require_string(mapping["abi"], "python.abi"),
            require_string(mapping["executable"], "python.executable"),
            require_bool(mapping["isolated"], "python.isolated"),
            require_bool(mapping["user_site_enabled"], "python.user_site_enabled"),
        )
        runtime.validate()
        return runtime

    def validate(self) -> None:
        version = self.version.split(".")
        if (
            self.implementation != "cpython"
            or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", self.version)
            or tuple(map(int, version[:2])) < (3, 12)
            or self.abi != f"cp{version[0]}{version[1]}"
            or not self.isolated
            or self.user_site_enabled
        ):
            raise ContractError(
                "python_mismatch",
                "Runtime requires isolated CPython>=3.12 with matching ABI and user site disabled",
            )
        validate_relative_path(self.executable)


@dataclass(frozen=True)
class RuntimeComponent:
    name: str
    version: str
    tree_digest: str

    @classmethod
    def from_dict(cls, value: object) -> "RuntimeComponent":
        mapping = require_exact_keys(
            value, required={"name", "version", "tree_digest"}, context="component"
        )
        component = cls(
            require_string(mapping["name"], "component.name"),
            require_string(mapping["version"], "component.version"),
            require_string(mapping["tree_digest"], "component.tree_digest"),
        )
        if not _IDENTIFIER.fullmatch(component.name):
            raise ContractError("invalid_identifier", "component name is invalid")
        validate_digest(component.tree_digest, "component.tree_digest")
        return component


@dataclass(frozen=True)
class CapabilityAvailability:
    available: bool
    reason: str | None

    @classmethod
    def from_dict(cls, value: object) -> "CapabilityAvailability":
        mapping = require_exact_keys(
            value, required={"available", "reason"}, context="capability"
        )
        capability = cls(
            require_bool(mapping["available"], "capability.available"),
            optional_string(mapping["reason"], "capability.reason"),
        )
        if capability.available == (capability.reason is not None):
            raise ContractError(
                "invalid_capability",
                "available capability has no reason; disabled capability requires one",
            )
        return capability


@dataclass(frozen=True)
class RuntimeFile:
    path: str
    kind: RuntimeFileKind
    size: int
    sha256: str
    executable: bool

    @classmethod
    def from_dict(cls, value: object) -> "RuntimeFile":
        mapping = require_exact_keys(
            value,
            required={"path", "kind", "size", "sha256", "executable"},
            context="runtime file",
        )
        try:
            file = cls(
                require_string(mapping["path"], "file.path"),
                RuntimeFileKind(require_string(mapping["kind"], "file.kind")),
                require_int(mapping["size"], "file.size"),
                require_string(mapping["sha256"], "file.sha256"),
                require_bool(mapping["executable"], "file.executable"),
            )
        except ValueError as error:
            raise ContractError("invalid_enum", "runtime file kind is invalid") from error
        validate_relative_path(file.path)
        validate_digest(file.sha256, "file.sha256")
        if file.kind is RuntimeFileKind.DIRECTORY and (file.size != 0 or file.executable):
            raise ContractError(
                "invalid_file", "runtime directories have zero size and are not executable"
            )
        return file


@dataclass(frozen=True)
class SbomBinding:
    format: str
    path: str
    sha256: str

    @classmethod
    def from_dict(cls, value: object) -> "SbomBinding":
        mapping = require_exact_keys(
            value, required={"format", "path", "sha256"}, context="SBOM"
        )
        sbom = cls(
            require_string(mapping["format"], "sbom.format"),
            require_string(mapping["path"], "sbom.path"),
            require_string(mapping["sha256"], "sbom.sha256"),
        )
        if sbom.format != "spdx_json":
            raise ContractError("invalid_sbom", "SBOM format must be spdx_json")
        validate_relative_path(sbom.path)
        validate_digest(sbom.sha256, "sbom.sha256")
        return sbom


@dataclass(frozen=True)
class RuntimeManifestPayload:
    schema: str
    contract_version: ContractVersion
    release_version: str
    symlink_policy: str
    archive_size: int
    archive_sha256: str
    target: RuntimeTarget
    python: PythonRuntime
    profiles: tuple[RuntimeProfile, ...]
    operation_registry_digest: str
    components: tuple[RuntimeComponent, ...]
    capabilities: dict[str, CapabilityAvailability]
    files: tuple[RuntimeFile, ...]
    sbom: SbomBinding

    @classmethod
    def from_dict(cls, value: object) -> "RuntimeManifestPayload":
        mapping = require_exact_keys(
            value,
            required={
                "schema",
                "contract_version",
                "release_version",
                "symlink_policy",
                "archive_size",
                "archive_sha256",
                "target",
                "python",
                "profiles",
                "operation_registry_digest",
                "components",
                "capabilities",
                "files",
                "sbom",
            },
            context="runtime manifest payload",
        )
        try:
            profiles = tuple(
                RuntimeProfile(require_string(item, "profile"))
                for item in require_list(mapping["profiles"], "profiles")
            )
        except ValueError as error:
            raise ContractError("invalid_enum", "runtime profile is invalid") from error
        capabilities_value = require_mapping(mapping["capabilities"], "capabilities")
        payload = cls(
            require_string(mapping["schema"], "schema"),
            ContractVersion.from_dict(mapping["contract_version"]),
            require_string(mapping["release_version"], "release_version"),
            require_string(mapping["symlink_policy"], "symlink_policy"),
            require_int(mapping["archive_size"], "archive_size", minimum=1),
            require_string(mapping["archive_sha256"], "archive_sha256"),
            RuntimeTarget.from_dict(mapping["target"]),
            PythonRuntime.from_dict(mapping["python"]),
            profiles,
            require_string(mapping["operation_registry_digest"], "operation_registry_digest"),
            tuple(
                RuntimeComponent.from_dict(item)
                for item in require_list(mapping["components"], "components")
            ),
            {
                name: CapabilityAvailability.from_dict(item)
                for name, item in capabilities_value.items()
            },
            tuple(
                RuntimeFile.from_dict(item)
                for item in require_list(mapping["files"], "files")
            ),
            SbomBinding.from_dict(mapping["sbom"]),
        )
        payload.validate()
        return payload

    def validate(self) -> None:
        if self.schema != RUNTIME_MANIFEST_SCHEMA:
            raise ContractError("unsupported_schema", "Runtime Manifest schema is unsupported")
        self.contract_version.require_supported_by(RUNTIME_MANIFEST_VERSION)
        if not valid_semver(self.release_version):
            raise ContractError("invalid_semver", "release_version must be SemVer")
        if self.symlink_policy != "dereference_and_forbid":
            raise ContractError("invalid_symlink_policy", "Runtime trees must dereference and forbid symlinks")
        validate_digest(self.archive_sha256, "archive_sha256")
        self.target.validate()
        self.python.validate()
        validate_digest(self.operation_registry_digest, "operation_registry_digest")
        require_sorted_unique(self.components, "components", key=lambda value: value.name)
        require_sorted_unique(self.files, "files", key=lambda value: value.path)
        if not self.profiles or not self.components or not self.files or not self.capabilities:
            raise ContractError("empty_inventory", "Runtime inventories cannot be empty")
        if self.profiles != (RuntimeProfile.LIVE,):
            raise ContractError("invalid_profiles", "Runtime Manifest must contain exactly the Live profile")
        if any(not _IDENTIFIER.fullmatch(name) for name in self.capabilities):
            raise ContractError("invalid_identifier", "capability name is invalid")
        for file in self.files:
            validate_target_path(file.path, self.target.os)
        path_keys = [
            unicodedata.normalize("NFC", file.path).casefold()
            if self.target.os in {TargetOs.WINDOWS, TargetOs.MACOS}
            else file.path
            for file in self.files
        ]
        if len(path_keys) != len(set(path_keys)):
            raise ContractError("path_collision", "Runtime file paths collide on target platform")
        file_by_path = {file.path: file for file in self.files}
        sbom_file = file_by_path.get(self.sbom.path)
        if sbom_file is None or sbom_file.sha256 != self.sbom.sha256:
            raise ContractError("sbom_mismatch", "SBOM must bind an exact manifest file")
        python_file = file_by_path.get(self.python.executable)
        if python_file is None or not python_file.executable:
            raise ContractError(
                "python_missing", "bundled Python executable must be an executable file"
            )


@dataclass(frozen=True)
class RuntimeManifestEnvelope:
    runtime_id: str
    payload: RuntimeManifestPayload

    @classmethod
    def new(cls, payload: RuntimeManifestPayload) -> "RuntimeManifestEnvelope":
        payload.validate()
        envelope = cls(sha256_digest(payload), payload)
        envelope.validate()
        return envelope

    @classmethod
    def from_dict(cls, value: object) -> "RuntimeManifestEnvelope":
        mapping = require_exact_keys(value, required={"runtime_id", "payload"}, context="manifest")
        envelope = cls(
            require_string(mapping["runtime_id"], "runtime_id"),
            RuntimeManifestPayload.from_dict(mapping["payload"]),
        )
        envelope.validate()
        return envelope

    def validate(self) -> None:
        self.payload.validate()
        validate_digest(self.runtime_id, "runtime_id")
        if self.runtime_id != sha256_digest(self.payload):
            raise ContractError("runtime_mismatch", "runtime_id does not match payload")


def runtime_manifest_schema() -> dict[str, object]:
    digest = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}
    relative_path = {
        "type": "string",
        "minLength": 1,
        "pattern": "^(?!/)(?!.*(?:^|/)\\.\\.(?:/|$))(?!.*\\\\)(?!.*:).+$",
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://algorover.ai/contracts/runtime-manifest-v1.schema.json",
        "title": "AlgoRover Runtime Manifest V1",
        "type": "object",
        "properties": {
            "runtime_id": digest,
            "payload": {
                "type": "object",
                "properties": {
                    "schema": {"type": "string", "const": RUNTIME_MANIFEST_SCHEMA},
                    "contract_version": contract_version_schema(major=1, maximum_minor=0),
                    "release_version": {"type": "string", "pattern": _SEMVER.pattern},
                    "symlink_policy": {"const": "dereference_and_forbid"},
                    "archive_size": {"type": "integer", "minimum": 1},
                    "archive_sha256": digest,
                    "target": {
                        "type": "object",
                        "properties": {
                            "os": {"enum": [value.value for value in TargetOs]},
                            "arch": {"enum": [value.value for value in TargetArch]},
                            "minimum_os_version": {"type": ["string", "null"]},
                            "libc_family": {"type": ["string", "null"]},
                            "minimum_libc_version": {"type": ["string", "null"]},
                            "archive_format": {"enum": [value.value for value in ArchiveFormat]},
                        },
                        "required": [
                            "os", "arch", "minimum_os_version", "libc_family",
                            "minimum_libc_version", "archive_format",
                        ],
                        "additionalProperties": False,
                    },
                    "python": {
                        "type": "object",
                        "properties": {
                            "implementation": {"const": "cpython"},
                            "version": {"type": "string", "pattern": "^(3\\.(1[2-9]|[2-9][0-9]|[1-9][0-9]{2,})|[4-9][0-9]*\\.(0|[1-9][0-9]*))\\.(0|[1-9][0-9]*)$"},
                            "abi": {"type": "string", "pattern": "^cp[3-9][0-9]+$"},
                            "executable": relative_path,
                            "isolated": {"const": True},
                            "user_site_enabled": {"const": False},
                        },
                        "required": ["implementation", "version", "abi", "executable", "isolated", "user_site_enabled"],
                        "additionalProperties": False,
                    },
                    "profiles": {
                        "type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"enum": [value.value for value in RuntimeProfile]},
                    },
                    "operation_registry_digest": digest,
                    "components": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/component"}},
                    "capabilities": {"type": "object", "minProperties": 1, "additionalProperties": {"$ref": "#/$defs/capability"}},
                    "files": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/file"}},
                    "sbom": {"$ref": "#/$defs/sbom"},
                },
                "required": ["schema", "contract_version", "release_version", "symlink_policy", "archive_size", "archive_sha256", "target", "python", "profiles", "operation_registry_digest", "components", "capabilities", "files", "sbom"],
                "additionalProperties": False,
            },
        },
        "required": ["runtime_id", "payload"],
        "additionalProperties": False,
        "$defs": {
            "component": _object_schema({"name": {"type": "string", "pattern": _IDENTIFIER.pattern}, "version": {"type": "string"}, "tree_digest": digest}),
            "capability": _object_schema({"available": {"type": "boolean"}, "reason": {"type": ["string", "null"]}}),
            "file": _object_schema({"path": relative_path, "kind": {"enum": [value.value for value in RuntimeFileKind]}, "size": {"type": "integer", "minimum": 0}, "sha256": digest, "executable": {"type": "boolean"}}),
            "sbom": _object_schema({"format": {"const": "spdx_json"}, "path": relative_path, "sha256": digest}),
        },
    }


def validate_digest(value: str, context: str) -> None:
    if not _DIGEST.fullmatch(value):
        raise ContractError("invalid_digest", f"{context} must be sha256 lower-case hex")


def valid_semver(value: str) -> bool:
    match = _SEMVER.fullmatch(value)
    if match is None:
        return False
    prerelease = match.group(4)
    return prerelease is None or all(
        not (identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0"))
        for identifier in prerelease.split(".")
    )


def validate_relative_path(path: str) -> None:
    parts = path.split("/")
    if (
        not path
        or path.startswith(("/", "\\"))
        or "\\" in path
        or ":" in path
        or any(part in {"", ".", ".."} for part in parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
    ):
        raise ContractError("invalid_path", f"Runtime path is not normalized: {path}")


def validate_target_path(path: str, target_os: TargetOs) -> None:
    validate_relative_path(path)
    if target_os is not TargetOs.WINDOWS:
        return
    reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
    for part in path.split("/"):
        if part != part.rstrip(" .") or part.split(".", 1)[0].casefold() in reserved:
            raise ContractError("invalid_path", f"Windows Runtime path is reserved: {path}")


def require_sorted_unique(values: tuple[object, ...], context: str, *, key) -> None:
    keys = [key(value) for value in values]
    if keys != sorted(keys) or len(keys) != len(set(keys)):
        raise ContractError("noncanonical_order", f"{context} must be sorted and unique")


def _object_schema(properties: dict[str, object]) -> dict[str, object]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def to_dict(value: object) -> dict[str, object]:
    result = json_value(value)
    if not isinstance(result, dict):
        raise AssertionError("contract root must be an object")
    return result
