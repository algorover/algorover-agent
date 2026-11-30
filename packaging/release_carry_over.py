"""Admit already published platform Runtimes into a new product release.

A release rebuilds only the platforms it has native artifacts for. Every other platform in
the public production channel keeps its immutable Runtime, but only when the plugin that the
new release publishes is the plugin that Runtime was built and accepted with: the Runtime's
manifest inventories its embedded plugin, and current sources must render the same files for
that Runtime's version. Any executable or schema difference (resolver, Bootstrap, schemas)
requires that platform to be rebuilt; a difference only in Skill text is admitted when the
operator accepts it for this release. A published platform leaves the release only when the
operator names it: its users then get ``runtime_platform_unsupported`` from the new plugin.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:  # Works both as a script sibling and as ``packaging.release_carry_over`` in tests.
    from delivery_io import atomic_bytes, canonical, digest_bytes
    from versioning import semver_key, stage_runtime_plugin
except ModuleNotFoundError:  # pragma: no cover - exercised by package imports
    from packaging.delivery_io import atomic_bytes, canonical, digest_bytes
    from packaging.versioning import semver_key, stage_runtime_plugin


# Bootstrap's own limits for the same objects (bootstrap.mjs MAX_CHANNEL_BYTES/MAX_MANIFEST_BYTES).
MAX_CHANNEL_BYTES = 512 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
READ_TIMEOUT_SECONDS = 30
CHANNEL_TARGET_KEYS = frozenset({"os", "arch", "runtime_id", "release_version", "manifest_url", "archive_url", "archive_size", "archive_sha256"})
# delivery.json carries the bindings of each publication, so it differs by construction.
BINDING_FILES = frozenset({"delivery.json"})


def read_published(url: str, limit: int) -> bytes | None:
    """Return a public object's bytes, or ``None`` when it does not exist (HTTP 404)."""
    request = Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "algorover-release"})
    try:
        with urlopen(request, timeout=READ_TIMEOUT_SECONDS) as response:
            data = response.read(limit + 1)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise SystemExit(f"published object is unreadable (HTTP {error.code}): {url}") from error
    except (URLError, OSError) as error:
        raise SystemExit(f"published object is unreachable: {url}: {error}") from error
    if len(data) > limit:
        raise SystemExit(f"published object exceeds {limit} bytes: {url}")
    return data


def published_archive_size(url: str) -> int | None:
    request = Request(url, method="HEAD", headers={"User-Agent": "algorover-release"})
    try:
        with urlopen(request, timeout=READ_TIMEOUT_SECONDS) as response:
            length = response.headers.get("Content-Length")
    except HTTPError as error:
        if error.code == 404:
            return None
        raise SystemExit(f"published Runtime archive is unreadable (HTTP {error.code}): {url}") from error
    except (URLError, OSError) as error:
        raise SystemExit(f"published Runtime archive is unreachable: {url}: {error}") from error
    return int(length) if length is not None and length.isdigit() else None


def published_channel(base_url: str, product: str, channel_name: str) -> tuple[dict[str, object] | None, str | None]:
    """Read the live channel; ``(None, None)`` means the product was never published."""
    url = f"{base_url}/{product}/channels/{channel_name}.json"
    data = read_published(url, MAX_CHANNEL_BYTES)
    if data is None:
        return None, None
    try:
        channel = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SystemExit(f"published channel is not JSON: {url}") from error
    bootstrap = channel.get("bootstrap") if isinstance(channel, dict) else None
    targets = channel.get("targets") if isinstance(channel, dict) else None
    if (not isinstance(channel, dict) or channel.get("schema") != "algorover-channel-v1" or channel.get("product") != product
            or channel.get("channel") != channel_name or not isinstance(bootstrap, dict) or not isinstance(bootstrap.get("version"), str)
            or not isinstance(targets, list) or not targets):
        raise SystemExit(f"published channel identity is invalid: {url}")
    semver_or_exit(bootstrap["version"], url)
    platforms = set()
    for target in targets:
        if not isinstance(target, dict) or set(target) != CHANNEL_TARGET_KEYS or not isinstance(target.get("release_version"), str):
            raise SystemExit(f"published channel target is invalid: {url}")
        semver_or_exit(target["release_version"], url)
        platforms.add((target["os"], target["arch"]))
    if len(platforms) != len(targets):
        raise SystemExit(f"published channel repeats a platform: {url}")
    return channel, digest_bytes(data)


def semver_or_exit(value: str, source: str) -> tuple[int, int, int]:
    try:
        return semver_key(value)
    except ValueError as error:
        raise SystemExit(f"{error}: {source}") from error


def require_newer_publication(product: str, version: str, channel: dict[str, object]) -> None:
    # Plugin hosts update by version; each publication must order after the live one.
    published = str(channel["bootstrap"]["version"])  # type: ignore[index]
    if semver_key(version) <= semver_key(published):
        raise SystemExit(f"{product} release {version} must be newer than the published plugin {published}; raise packaging/{product}/VERSION")


def newline_variants(data: bytes) -> tuple[bytes, ...]:
    # Text templates may be rendered on Windows with CRLF; binary files compare exactly.
    if b"\0" in data:
        return (data,)
    lf = data.replace(b"\r\n", b"\n")
    return (data, lf, lf.replace(b"\n", b"\r\n"))


def is_skill_text(name: str) -> bool:
    # Model-facing instructions: they run nothing, but may name what an old Runtime lacks.
    return name.startswith("skills/") and name.endswith(".md")


def embedded_plugin_differences(payload: dict[str, object], product: str, release_version: str) -> list[str]:
    """Plugin files whose current rendering differs from the copy the Runtime embeds."""
    prefix = f"plugins/algorover-{product}/"
    files = payload.get("files")
    published = {
        str(entry["path"])[len(prefix):]: entry
        for entry in files if isinstance(entry, dict) and entry.get("kind") == "file" and str(entry.get("path", "")).startswith(prefix)
    } if isinstance(files, list) else {}
    with tempfile.TemporaryDirectory(prefix="algorover-carry-over-") as temporary:
        plugin = stage_runtime_plugin(Path(temporary) / "plugin", product, release_version)
        rendered = {path.relative_to(plugin).as_posix(): path.read_bytes() for path in plugin.rglob("*") if path.is_file()}
    differences = []
    for name in sorted((set(published) | set(rendered)) - BINDING_FILES):
        entry, data = published.get(name), rendered.get(name)
        if entry is None or data is None or not any(
            entry.get("size") == len(variant) and entry.get("sha256") == digest_bytes(variant) for variant in newline_variants(data)
        ):
            differences.append(name)
    return differences


def carry_over(
    *,
    product: str,
    version: str,
    channel: dict[str, object] | None,
    base_url: str,
    platforms: dict[str, str],
    rebuilt: set[str],
    repository: Path,
    dropped: frozenset[str] = frozenset(),
    accept_skill_changes: bool = False,
) -> tuple[list[dict[str, object]], dict[str, list[str]]]:
    """Return the published channel targets kept by this release and their accepted Skill changes.

    ``platforms`` maps each supported ``<os>-<arch>`` to its configured target ID, ``rebuilt``
    names the platforms this release brings new artifacts for and ``dropped`` the published
    platforms the operator withdraws from it. Kept targets' manifests are mirrored locally.
    """
    targets = [] if channel is None else channel["targets"]
    published_platforms = {f"{target['os']}-{target['arch']}" for target in targets}  # type: ignore[union-attr]
    if not dropped.issubset(published_platforms):
        raise SystemExit(f"--drop-platform names a platform {product} has not published: {sorted(dropped - published_platforms)}")
    if dropped & rebuilt:
        raise SystemExit(f"a release cannot both rebuild and drop a platform: {sorted(dropped & rebuilt)}")
    carried: list[dict[str, object]] = []
    accepted: dict[str, list[str]] = {}
    for target in targets:  # type: ignore[union-attr]
        platform = f"{target['os']}-{target['arch']}"
        if platform in dropped or platform in rebuilt:
            continue
        if platform not in platforms:
            raise SystemExit(f"published {product} platform {platform} is not in supported_runtime_targets; a release cannot drop a published platform without --drop-platform {platform}")
        target_id = platforms[platform]
        release_version = str(target["release_version"])
        rebuild = f"rebuild {target_id} at {version} and pass it to this release"
        if semver_key(release_version) >= semver_key(version):
            raise SystemExit(f"published {platform} Runtime {release_version} is not older than release {version}")
        base = f"{base_url}/{product}/releases/{release_version}/{platform}"
        if target["manifest_url"] != f"{base}/RUNTIME.json" or target["archive_url"] != f"{base}/runtime.zip":
            raise SystemExit(f"published {platform} Runtime URL is outside {base}")
        data = read_published(str(target["manifest_url"]), MAX_MANIFEST_BYTES)
        if data is None:
            raise SystemExit(f"published {platform} Runtime manifest is missing: {target['manifest_url']}")
        try:
            manifest = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise SystemExit(f"published {platform} Runtime manifest is not JSON") from error
        payload = manifest.get("payload") if isinstance(manifest, dict) else None
        if (not isinstance(payload, dict) or manifest.get("runtime_id") != target["runtime_id"]
                or digest_bytes(canonical(payload)) != target["runtime_id"]
                or payload.get("release_version") != release_version or payload.get("profiles") != [product]
                or payload.get("archive_size") != target["archive_size"] or payload.get("archive_sha256") != target["archive_sha256"]
                or not isinstance(payload.get("target"), dict) or (payload["target"].get("os"), payload["target"].get("arch")) != (target["os"], target["arch"])):
            raise SystemExit(f"published {platform} Runtime manifest differs from the channel")
        python = payload.get("python")
        if not isinstance(python, dict) or python.get("abi") != target_id.rsplit("-", 1)[1]:
            raise SystemExit(f"published {platform} Runtime ABI differs from configured {target_id}; {rebuild}")
        differences = embedded_plugin_differences(payload, product, release_version)
        only_skills = all(is_skill_text(name) for name in differences)
        if differences and not (only_skills and accept_skill_changes):
            shown = ", ".join(differences[:8]) + (", ..." if len(differences) > 8 else "")
            ways_out = f"{rebuild}, or pass --drop-platform {platform} to withdraw it from this release"
            if only_skills:
                ways_out += ", or pass --accept-skill-changes after checking these Skills need nothing that Runtime lacks"
            raise SystemExit(f"published {platform} Runtime {release_version} was built with other plugin sources ({shown}); {ways_out}")
        if published_archive_size(str(target["archive_url"])) != target["archive_size"]:
            raise SystemExit(f"published {platform} Runtime archive is missing or has another size: {target['archive_url']}")
        atomic_bytes(repository / product / "releases" / release_version / platform / "RUNTIME.json", data)
        carried.append(dict(target))
        if differences:
            accepted[platform] = differences
    return carried, accepted
