"""Build owner-private plugin copies without placing Runtime code in the plugin."""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import AbstractContextManager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import sys
import unicodedata
from urllib.parse import urlsplit
import uuid
import zipfile

from algorover_core.contracts.canonical import sha256_digest
from algorover_core.contracts.errors import ContractError
from algorover_core.contracts.runtime_manifest import RuntimeProfile


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_BINDING_OS = frozenset({"macos", "windows", "linux"})
_BINDING_ARCH = frozenset({"arm64", "amd64"})
_TOKEN = re.compile(r"^[A-Za-z0-9._~-]{40,512}$")
_MAX_TEMPLATE_FILES = 128
_MAX_TEMPLATE_BYTES = 4 * 1024 * 1024
_GENERATED = {".algorover-connection.json", "STAGED.json"}
_FORBIDDEN_SUFFIXES = {".py", ".pyc", ".pyd", ".so", ".dylib", ".dll", ".whl", ".a", ".lib", ".exe", ".html", ".css", ".map", ".wasm"}
_FORBIDDEN_SEGMENTS = {"src", "runtime", "wheelhouse", "dashboard", "node_modules", "contracts", "packaging"}
# (plugin name, router skill, post-install onboarding skill)
_PROFILE_NAMES = {
    RuntimeProfile.LIVE: ("algorover", "algorover", "algorover-setup"),
}


@dataclass(frozen=True)
class PluginStageResult:
    stage_root: Path
    stage_id: str
    plugin_content_digest: str
    previous_stage_id: str | None
    reused: bool


class PluginArchiveAuditor:
    """Fail closed if a public plugin candidate contains Runtime or private state."""

    def audit_directory(self, root: Path, profile: RuntimeProfile) -> str:
        files = _read_public_template(root, profile)
        _require_release_binding(files)
        return _content_digest(files)

    def audit_zip(self, archive_path: Path, profile: RuntimeProfile) -> str:
        if archive_path.is_symlink() or not archive_path.is_file():
            raise ContractError("plugin_archive_missing", "plugin archive is not a regular file")
        files: dict[str, bytes] = {}
        total = 0
        try:
            with zipfile.ZipFile(archive_path) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise ContractError("plugin_symlink", "plugin archive contains a symlink")
                    relative = info.filename
                    _validate_public_path(relative)
                    if relative in files:
                        raise ContractError("plugin_duplicate", "plugin archive contains duplicate paths")
                    total += info.file_size
                    if len(files) >= _MAX_TEMPLATE_FILES or total > _MAX_TEMPLATE_BYTES:
                        raise ContractError("plugin_too_large", "plugin archive exceeds lightweight limits")
                    files[relative] = archive.read(info)
        except ContractError:
            raise
        except (OSError, RuntimeError, zipfile.BadZipFile) as error:
            raise ContractError("plugin_archive_invalid", "plugin archive is invalid") from error
        _validate_template_files(files, profile)
        _require_release_binding(files)
        return _content_digest(files)


class PluginStager:
    def __init__(self, state_root: Path) -> None:
        self.state_root = state_root

    def stage(
        self,
        template_root: Path,
        profile: RuntimeProfile,
        *,
        endpoint: str,
        bearer_token: str,
        peer_token: str | None = None,
        runtime_id: str,
        runtime_platform: tuple[str, str] | None = None,
    ) -> PluginStageResult:
        _validate_connection(profile, endpoint, bearer_token, runtime_id)
        peer_token = bearer_token if peer_token is None else peer_token
        if not peer_token.isascii() or not _TOKEN.fullmatch(peer_token):
            raise ContractError("plugin_token_invalid", "peer token is invalid")
        template_files = _read_public_template(template_root, profile)
        plugin_digest = _content_digest(template_files)
        stage_id = sha256_digest(
            {
                "schema": "algorover-plugin-stage-v1",
                "profile": profile.value,
                "plugin_content_digest": plugin_digest,
                "runtime_id": runtime_id,
                "endpoint": endpoint,
                "token_digest": f"sha256:{hashlib.sha256(bearer_token.encode('ascii')).hexdigest()}",
            }
        )
        staged_files = _materialize_files(
            template_files,
            profile,
            endpoint,
            bearer_token,
            runtime_id,
            plugin_digest,
            stage_id,
            runtime_platform,
        )
        _prepare_state_root(self.state_root)
        with _StageLock(self.state_root / "stage.lock"):
            result = self._activate(stage_id, plugin_digest, profile, staged_files)
            self._activate_shared_connection(
                profile,
                endpoint=endpoint,
                bearer_token=bearer_token,
                runtime_id=runtime_id,
            )
            self._activate_peer_connection(
                profile,
                endpoint=endpoint,
                bearer_token=peer_token,
                runtime_id=runtime_id,
            )
            return result

    def _activate_peer_connection(
        self,
        profile: RuntimeProfile,
        *,
        endpoint: str,
        bearer_token: str,
        runtime_id: str,
    ) -> None:
        peers = self.state_root / "peers"
        if peers.is_symlink() or (peers.exists() and not peers.is_dir()):
            raise ContractError("plugin_state_invalid", "peer connection path is invalid")
        peers.mkdir(mode=0o700, exist_ok=True)
        if os.name != "nt":
            peers.chmod(0o700)
        _atomic_json(
            peers / f"{profile.value}.json",
            {
                "schema": "algorover-loopback-connection-v1",
                "profile": profile.value,
                "endpoint": endpoint,
                "bearer_token": bearer_token,
                "runtime_id": runtime_id,
            },
        )

    def _activate_shared_connection(
        self,
        profile: RuntimeProfile,
        *,
        endpoint: str,
        bearer_token: str,
        runtime_id: str,
    ) -> None:
        connections = self.state_root / "connections"
        if connections.is_symlink() or (connections.exists() and not connections.is_dir()):
            raise ContractError("plugin_state_invalid", "plugin connection path is invalid")
        connections.mkdir(mode=0o700, exist_ok=True)
        if os.name != "nt":
            connections.chmod(0o700)
        _atomic_json(
            connections / f"{profile.value}.json",
            {
                "schema": "algorover-loopback-connection-v1",
                "profile": profile.value,
                "endpoint": endpoint,
                "bearer_token": bearer_token,
                "runtime_id": runtime_id,
            },
        )

    def _activate(
        self,
        stage_id: str,
        plugin_digest: str,
        profile: RuntimeProfile,
        staged_files: dict[str, bytes],
    ) -> PluginStageResult:
        stages = self.state_root / "stages"
        if stages.is_symlink() or (stages.exists() and not stages.is_dir()):
            raise ContractError("plugin_state_invalid", "plugin stages path is invalid")
        stages.mkdir(mode=0o700, exist_ok=True)
        final = stages / stage_id.removeprefix("sha256:")
        pointer_path = self.state_root / f"current-{profile.value}.json"
        previous = _read_pointer(pointer_path, profile) if pointer_path.exists() else None
        reused = final.exists()
        if reused:
            _verify_staged_files(final, staged_files)
        else:
            candidate = stages / f".candidate-{uuid.uuid4().hex}"
            candidate.mkdir(mode=0o700)
            try:
                _write_staged_files(candidate, staged_files)
                _verify_staged_files(candidate, staged_files)
                os.replace(candidate, final)
            finally:
                if candidate.exists():
                    shutil.rmtree(candidate)
        previous_stage_id = None if previous is None else previous["current_stage_id"]
        _atomic_json(
            pointer_path,
            {
                "schema": "algorover-plugin-pointer-v1",
                "profile": profile.value,
                "current_stage_id": stage_id,
                "previous_stage_id": previous_stage_id if previous_stage_id != stage_id else previous["previous_stage_id"],
            },
        )
        return PluginStageResult(final, stage_id, plugin_digest, previous_stage_id, reused)

    def resolve_active(self, profile: RuntimeProfile) -> Path:
        pointer = _read_pointer(self.state_root / f"current-{profile.value}.json", profile)
        root = self.state_root / "stages" / pointer["current_stage_id"].removeprefix("sha256:")
        if root.is_symlink() or not root.is_dir():
            raise ContractError("plugin_stage_missing", "active staged plugin is missing")
        _verify_staged_self(root, profile)
        return root.resolve(strict=True)


# Codex starts stdio MCP servers with a short default environment; the resolver's ssh
# (Runtime on the user's VPS, ADR 0031) needs the user's key agent. Names only, no values.
PASSED_THROUGH_ENVIRONMENT = ("SSH_AUTH_SOCK",)


def _read_public_template(root: Path, profile: RuntimeProfile) -> dict[str, bytes]:
    if root.is_symlink() or not root.is_dir():
        raise ContractError("plugin_template_missing", "plugin template is not a regular directory")
    resolved = root.resolve(strict=True)
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(resolved.rglob("*"), key=lambda item: item.relative_to(resolved).as_posix()):
        relative = path.relative_to(resolved).as_posix()
        if path.is_symlink():
            raise ContractError("plugin_symlink", "plugin template contains a symlink")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ContractError("plugin_file_type", "plugin template contains a special file")
        _validate_public_path(relative)
        data = path.read_bytes()
        total += len(data)
        if len(files) >= _MAX_TEMPLATE_FILES or total > _MAX_TEMPLATE_BYTES:
            raise ContractError("plugin_too_large", "plugin template exceeds lightweight limits")
        files[relative] = data
    _validate_template_files(files, profile)
    return files


def _validate_public_path(relative: str) -> None:
    if not relative or relative.startswith(("/", "\\")) or "\\" in relative:
        raise ContractError("plugin_path_invalid", "plugin path is not normalized")
    parts = relative.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ContractError("plugin_path_invalid", "plugin path is not normalized")
    folded = {part.casefold() for part in parts}
    if relative in _GENERATED or folded & _FORBIDDEN_SEGMENTS:
        raise ContractError("plugin_runtime_content", "public plugin contains generated or Runtime-owned content")
    if Path(relative).suffix.casefold() in _FORBIDDEN_SUFFIXES:
        raise ContractError("plugin_runtime_content", "public plugin contains executable or Python content")
    if Path(relative).suffix.casefold() in {".js", ".cjs", ".ts", ".tsx", ".jsx"}:
        raise ContractError("plugin_runtime_content", "public plugin contains an unapproved script")
    if Path(relative).suffix.casefold() == ".mjs" and relative not in {"resolver.mjs", "bootstrap.mjs"}:
        raise ContractError("plugin_runtime_content", "public plugin contains an unapproved Node script")


def _validate_template_files(files: dict[str, bytes], profile: RuntimeProfile) -> None:
    base_plugin_name, skill_name, setup_skill_name = _PROFILE_NAMES[profile]
    required = {
        ".codex-plugin/plugin.json",
        ".claude-plugin/plugin.json",
        f"skills/{skill_name}/SKILL.md",
        f"skills/{setup_skill_name}/SKILL.md",
        "resolver.mjs",
        "delivery.json",
        ".mcp.json",
        "assets/icon.png",
    }
    if not required.issubset(files):
        raise ContractError("plugin_inventory_missing", "public plugin template is incomplete")
    icon = files["assets/icon.png"]
    if not 128 <= len(icon) <= 64 * 1024 or not icon.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ContractError("plugin_icon_invalid", "public plugin icon must be a small PNG")
    portable_paths = [unicodedata.normalize("NFC", path).casefold() for path in files]
    if len(portable_paths) != len(set(portable_paths)):
        raise ContractError("plugin_path_collision", "plugin paths collide on a supported platform")
    for path, data in files.items():
        if b"Bearer " in data or b"ALGOROVER_TOKEN" in data:
            raise ContractError("plugin_secret", "public plugin contains private connection material")
    try:
        delivery = json.loads(files["delivery.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ContractError("plugin_manifest_invalid", "public delivery config is invalid") from error
    environment = delivery.get("environment") if isinstance(delivery, dict) else None
    plugin_name = f"{base_plugin_name}-local" if environment == "local" else base_plugin_name
    mcp_name = f"algorover-{profile.value}-local" if environment == "local" else f"algorover-{profile.value}"
    manifest_versions: set[str] = set()
    for manifest_path in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
        try:
            manifest = json.loads(files[manifest_path].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ContractError("plugin_manifest_invalid", "plugin manifest is not UTF-8 JSON") from error
        if not isinstance(manifest, dict) or manifest.get("name") != plugin_name or manifest.get("mcpServers") != "./.mcp.json":
            raise ContractError("plugin_manifest_invalid", "plugin manifest identity or MCP owner differs")
        if manifest_path == ".codex-plugin/plugin.json":
            interface = manifest.get("interface")
            prompts = interface.get("defaultPrompt") if isinstance(interface, dict) else None
            if manifest.get("extensions") != {"com.openai": {"onboardingSkill": f"./skills/{setup_skill_name}/SKILL.md"}}:
                raise ContractError("plugin_manifest_invalid", "public plugin onboarding skill differs")
            if (
                not isinstance(interface, dict)
                or interface.get("logo") != "./assets/icon.png"
                or interface.get("composerIcon") != "./assets/icon.png"
                or interface.get("brandColor") != "#00E599"
                or not isinstance(prompts, list)
                or not 1 <= len(prompts) <= 3
                or any(not isinstance(prompt, str) or not prompt or len(prompt) > 128 for prompt in prompts)
            ):
                raise ContractError("plugin_manifest_invalid", "public plugin interface identity or onboarding differs")
        manifest_versions.add(str(manifest.get("version", "")))
    try:
        mcp = json.loads(files[".mcp.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ContractError("plugin_manifest_invalid", "public MCP config is invalid") from error
    servers = mcp.get("mcpServers") if isinstance(mcp, dict) else None
    server = servers.get(mcp_name) if isinstance(servers, dict) and set(servers) == {mcp_name} else None
    if not isinstance(server, dict) or server.get("type") != "stdio" or server.get("command") != "node" or server.get("args") != ["./resolver.mjs", profile.value] or server.get("cwd") != "." or server.get("enabled") is not True or server.get("env_vars") != list(PASSED_THROUGH_ENVIRONMENT) or server.get("startup_timeout_sec") != 180 or server.get("tool_timeout_sec") != 1260:
        raise ContractError("plugin_manifest_invalid", "public MCP config is not the secret-free resolver contract")
    mcp_environment = server.get("env", {})
    if environment == "local":
        required_environment = {"ALGOROVER_ENV", "ALGOROVER_PLUGIN_STATE_ROOT", "ALGOROVER_LIVE_STATE_ROOT", "ALGOROVER_LIVE_DASHBOARD_PORT", "ALGOROVER_MARKETPLACE_ORIGIN"}
        if not isinstance(mcp_environment, dict) or set(mcp_environment) != required_environment or mcp_environment.get("ALGOROVER_ENV") != "local" or any(not isinstance(mcp_environment[key], str) or not mcp_environment[key] for key in required_environment):
            raise ContractError("plugin_manifest_invalid", "Local MCP environment binding is incomplete")
        if any(not Path(mcp_environment[key]).is_absolute() for key in ("ALGOROVER_PLUGIN_STATE_ROOT", "ALGOROVER_LIVE_STATE_ROOT")):
            raise ContractError("plugin_manifest_invalid", "Local MCP state roots must be absolute")
    elif mcp_environment not in ({}, {"ALGOROVER_ENV": "production"}):
        raise ContractError("plugin_manifest_invalid", "production MCP environment is invalid")
    product_version = delivery.get("product_version") if isinstance(delivery, dict) else None
    if (
        not isinstance(delivery, dict)
        or set(delivery) != {"schema", "product", "environment", "channel_url", "marketplace_origin", "product_version", "runtime_bindings", "compatibility"}
        or delivery.get("schema") != "algorover-delivery-v1"
        or environment not in {"local", "production"}
        or delivery.get("product") != profile.value
        or not isinstance(delivery.get("marketplace_origin"), str)
        or urlsplit(str(delivery.get("marketplace_origin"))).scheme not in {"http", "https"}
        or delivery.get("compatibility") != "release"
        or not isinstance(product_version, str)
        or not _SEMVER.fullmatch(product_version)
        or not _valid_runtime_bindings(delivery.get("runtime_bindings"), product_version)
        or len(manifest_versions) != 1
        or next(iter(manifest_versions)).split("+", 1)[0] != product_version
        or not isinstance(delivery.get("channel_url"), str)
        or urlsplit(delivery["channel_url"]).scheme not in {"http", "https"}
    ):
        raise ContractError("plugin_manifest_invalid", "public delivery config differs")


def _semver_key(value: str) -> tuple[int, int, int]:
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def _valid_runtime_bindings(value: object, product_version: str) -> bool:
    # One immutable Runtime per platform, sorted, never newer than the plugin release.
    if not isinstance(value, list):
        return False
    platforms: list[tuple[str, str]] = []
    for binding in value:
        if (
            not isinstance(binding, dict)
            or set(binding) != {"os", "arch", "release_version", "runtime_id"}
            or binding["os"] not in _BINDING_OS
            or binding["arch"] not in _BINDING_ARCH
            or not isinstance(binding["release_version"], str)
            or not _SEMVER.fullmatch(binding["release_version"])
            or _semver_key(binding["release_version"]) > _semver_key(product_version)
            or not isinstance(binding["runtime_id"], str)
            or not _DIGEST.fullmatch(binding["runtime_id"])
        ):
            return False
        platforms.append((binding["os"], binding["arch"]))
    runtime_ids = [binding["runtime_id"] for binding in value]
    return platforms == sorted(set(platforms)) and len(set(runtime_ids)) == len(runtime_ids)


def _require_release_binding(files: dict[str, bytes]) -> None:
    delivery = json.loads(files["delivery.json"])
    if delivery["product_version"] != "0.0.0" and not delivery["runtime_bindings"]:
        raise ContractError("runtime_binding_missing", "public release plugin must bind Runtime identities")


def plugin_delivery_schema() -> dict[str, object]:
    semver = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
    binding = {
        "type": "object",
        "required": ["os", "arch", "release_version", "runtime_id"],
        "additionalProperties": False,
        "properties": {
            "os": {"enum": sorted(_BINDING_OS)},
            "arch": {"enum": sorted(_BINDING_ARCH)},
            "release_version": {"type": "string", "pattern": semver},
            "runtime_id": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
        },
    }
    properties = {
        "schema": {"const": "algorover-delivery-v1"},
        "product": {"const": "live"},
        "environment": {"enum": ["local", "production"]},
        "channel_url": {"type": "string", "pattern": "^https?://"},
        "marketplace_origin": {"type": "string", "pattern": "^https?://"},
        "product_version": {"type": "string", "pattern": semver},
        "compatibility": {"const": "release"},
        "runtime_bindings": {"type": "array", "uniqueItems": True, "items": binding},
    }
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": "https://algorover.ai/contracts/runtime-delivery-v1.schema.json", "title": "AlgoRover Plugin Delivery V1", "type": "object", "required": list(properties), "additionalProperties": False, "properties": properties}


def _content_digest(files: dict[str, bytes]) -> str:
    return sha256_digest(
        {
            "schema": "algorover-public-plugin-v1",
            "files": [
                {
                    "path": path,
                    "size": len(data),
                    "sha256": f"sha256:{hashlib.sha256(data).hexdigest()}",
                }
                for path, data in sorted(files.items())
            ],
        }
    )


def _materialize_files(
    template_files: dict[str, bytes],
    profile: RuntimeProfile,
    endpoint: str,
    token: str,
    runtime_id: str,
    plugin_digest: str,
    stage_id: str,
    runtime_platform: tuple[str, str] | None = None,
) -> dict[str, bytes]:
    files = dict(template_files)
    delivery = json.loads(files["delivery.json"].decode("utf-8"))
    bound = [binding for binding in delivery["runtime_bindings"] if binding["runtime_id"] == runtime_id]
    if delivery["runtime_bindings"] and not bound:
        raise ContractError("runtime_mismatch", "staged Runtime differs from plugin binding")
    # A staged copy belongs to the Host running here, so it binds this Runtime's platform only.
    operating_system, architecture = runtime_platform or _host_platform()
    delivery["runtime_bindings"] = bound or [{
        "os": operating_system, "arch": architecture, "release_version": delivery["product_version"], "runtime_id": runtime_id,
    }]
    files["delivery.json"] = _json_bytes(delivery)
    for path in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
        manifest = json.loads(files[path].decode("utf-8"))
        base_version = str(manifest.get("version", "0.0.0")).split("+", 1)[0]
        manifest["version"] = f"{base_version}+stage.{stage_id[-12:]}"
        files[path] = _json_bytes(manifest)
    staged_template_digest = _content_digest(files)
    token_digest = f"sha256:{hashlib.sha256(token.encode('ascii')).hexdigest()}"
    files[".algorover-connection.json"] = _json_bytes(
        {
            "schema": "algorover-loopback-connection-v1",
            "profile": profile.value,
            "endpoint": endpoint,
            "bearer_token": token,
            "runtime_id": runtime_id,
        }
    )
    files["STAGED.json"] = _json_bytes(
        {
            "schema": "algorover-staged-plugin-v1",
            "profile": profile.value,
            "plugin_content_digest": plugin_digest,
            "staged_template_digest": staged_template_digest,
            "runtime_id": runtime_id,
            "endpoint": endpoint,
            "token_digest": token_digest,
        }
    )
    return files


def _host_platform() -> tuple[str, str]:
    # Same names as the resolver's process.platform/process.arch mapping.
    operating_system = {"darwin": "macos", "win32": "windows", "linux": "linux"}.get(sys.platform)
    architecture = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}.get(platform.machine().lower())
    if operating_system is None or architecture is None:
        raise ContractError("platform_unsupported", "this platform has no Runtime binding name")
    return operating_system, architecture


def _validate_connection(profile: RuntimeProfile, endpoint: str, token: str, runtime_id: str) -> None:
    if not _DIGEST.fullmatch(runtime_id):
        raise ContractError("runtime_mismatch", "staged plugin Runtime ID is invalid")
    if not token.isascii() or not _TOKEN.fullmatch(token):
        raise ContractError("plugin_token_invalid", "staged plugin bearer token is invalid")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or parsed.query
        or parsed.fragment
        or parsed.path != f"/mcp/{profile.value}"
    ):
        raise ContractError("plugin_endpoint_invalid", "staged plugin endpoint is not the exact loopback profile route")


def _write_staged_files(root: Path, files: dict[str, bytes]) -> None:
    for relative, data in sorted(files.items()):
        path = root / relative
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
    if os.name != "nt":
        for directory in [root, *(path for path in root.rglob("*") if path.is_dir())]:
            directory.chmod(0o700)


def _verify_staged_files(root: Path, files: dict[str, bytes]) -> None:
    if root.is_symlink() or not root.is_dir():
        raise ContractError("plugin_stage_invalid", "staged plugin root is invalid")
    actual: dict[str, Path] = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ContractError("plugin_stage_invalid", "staged plugin contains a symlink")
        if path.is_file():
            actual[path.relative_to(root).as_posix()] = path
    if set(actual) != set(files):
        raise ContractError("plugin_stage_invalid", "staged plugin inventory differs")
    for relative, data in files.items():
        if actual[relative].read_bytes() != data:
            raise ContractError("plugin_stage_invalid", "staged plugin bytes differ")


def _verify_staged_self(root: Path, profile: RuntimeProfile) -> None:
    actual: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ContractError("plugin_stage_invalid", "staged plugin contains a symlink")
        if path.is_file():
            actual[path.relative_to(root).as_posix()] = path.read_bytes()
    if not _GENERATED.issubset(actual):
        raise ContractError("plugin_stage_invalid", "staged plugin generated files are missing")
    try:
        staged = json.loads(actual["STAGED.json"].decode("utf-8"))
        connection = json.loads(actual[".algorover-connection.json"].decode("utf-8"))
        mcp = json.loads(actual[".mcp.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ContractError("plugin_stage_invalid", "staged plugin metadata is invalid") from error
    expected_staged_keys = {
        "schema", "profile", "plugin_content_digest", "staged_template_digest",
        "runtime_id", "endpoint", "token_digest",
    }
    if not isinstance(staged, dict) or set(staged) != expected_staged_keys or staged["schema"] != "algorover-staged-plugin-v1" or staged["profile"] != profile.value:
        raise ContractError("plugin_stage_invalid", "staged plugin identity differs")
    if not isinstance(connection, dict) or set(connection) != {"schema", "profile", "endpoint", "bearer_token", "runtime_id"}:
        raise ContractError("plugin_stage_invalid", "staged connection fields differ")
    _validate_connection(profile, connection["endpoint"], connection["bearer_token"], connection["runtime_id"])
    token_digest = f"sha256:{hashlib.sha256(connection['bearer_token'].encode('ascii')).hexdigest()}"
    if staged["runtime_id"] != connection["runtime_id"] or staged["endpoint"] != connection["endpoint"] or staged["token_digest"] != token_digest:
        raise ContractError("plugin_stage_invalid", "staged connection identity differs")
    template_files = {path: data for path, data in actual.items() if path not in _GENERATED}
    if staged["staged_template_digest"] != _content_digest(template_files):
        raise ContractError("plugin_stage_invalid", "staged template digest differs")
    try:
        _validate_template_files(template_files, profile)
    except ContractError as error:
        raise ContractError("plugin_stage_invalid", "staged public contract differs") from error
    computed_stage_id = sha256_digest(
        {
            "schema": "algorover-plugin-stage-v1",
            "profile": profile.value,
            "plugin_content_digest": staged["plugin_content_digest"],
            "runtime_id": staged["runtime_id"],
            "endpoint": staged["endpoint"],
            "token_digest": staged["token_digest"],
        }
    )
    if computed_stage_id != f"sha256:{root.name}":
        raise ContractError("plugin_stage_invalid", "staged directory identity differs")


def _prepare_state_root(root: Path) -> None:
    if root.exists() and (root.is_symlink() or not root.is_dir()):
        raise ContractError("plugin_state_invalid", "plugin staging root is invalid")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)


class _StageLock(AbstractContextManager["_StageLock"]):
    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> "_StageLock":
        self.handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                if self.handle.read(1) == b"":
                    self.handle.write(b"0")
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.handle.close()
            self.handle = None
            raise ContractError("plugin_stage_busy", "another plugin stage is active") from error
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


def _read_pointer(path: Path, profile: RuntimeProfile) -> dict[str, str | None]:
    if path.is_symlink() or not path.is_file():
        raise ContractError("plugin_pointer_missing", "staged plugin pointer is missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ContractError("plugin_pointer_invalid", "staged plugin pointer is invalid") from error
    if not isinstance(value, dict) or set(value) != {"schema", "profile", "current_stage_id", "previous_stage_id"}:
        raise ContractError("plugin_pointer_invalid", "staged plugin pointer fields differ")
    if value["schema"] != "algorover-plugin-pointer-v1" or value["profile"] != profile.value:
        raise ContractError("plugin_pointer_invalid", "staged plugin pointer identity differs")
    current, previous = value["current_stage_id"], value["previous_stage_id"]
    if not isinstance(current, str) or not _DIGEST.fullmatch(current):
        raise ContractError("plugin_pointer_invalid", "staged plugin pointer digest is invalid")
    if previous is not None and (not isinstance(previous, str) or not _DIGEST.fullmatch(previous)):
        raise ContractError("plugin_pointer_invalid", "previous staged plugin digest is invalid")
    return {"schema": value["schema"], "profile": value["profile"], "current_stage_id": current, "previous_stage_id": previous}


def _atomic_json(path: Path, value: object) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(_json_bytes(value))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
