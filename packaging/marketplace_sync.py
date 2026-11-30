"""Publish the reviewed Live plugin ZIP as one self-contained Git marketplace."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

try:
    from publication_git import commit_publication
except ModuleNotFoundError:
    from packaging.publication_git import commit_publication

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_NAME = "algorover/algorover-hub"
REPOSITORY = f"git@github.com:{REPOSITORY_NAME}.git"
BRANCHES = ("main", "dev", "feat/refactoring", "test")
# "codebuddy" is the plugin format of Tencent WorkBuddy and CodeBuddy Code: both read
# .codebuddy-plugin/ and expand ${CODEBUDDY_PLUGIN_ROOT}.
HOSTS = ("codex", "claude", "cursor", "codebuddy", "antigravity")
# How each assistant is named in the text it ships with. The plugin source is written for Codex.
HOST_LABELS = {"codex": "Codex", "claude": "Claude Code", "cursor": "Cursor", "codebuddy": "WorkBuddy",
               "antigravity": "Antigravity"}
# Hub files kept in this repository and published as they are: the hub is not edited by hand.
HUB = ROOT / "packaging/marketplace/hub"
HUB_PATHS = ("README.md", "README.zh-CN.md", "README.ko.md", "LICENSE", "LICENSE-SCOPE.md", "readme-assets",
             "scripts", "tests", ".github/workflows/check-plugins.yml")
MANAGED = (".agents", ".claude-plugin", ".cursor-plugin", ".codebuddy-plugin", "plugins", "release.json", *HUB_PATHS)
CATALOGS = (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json", ".cursor-plugin/marketplace.json",
            ".codebuddy-plugin/marketplace.json")
# Plugins this repository used to publish to the hub, by release product. The next
# publication removes them; nothing else in the hub is deleted.
RETIRED_PLUGINS = {"research": "algorover-research"}
DESCRIPTION = "Official AlgoRover Live plugin."


def _versioning():
    """Load SemVer rules by file path so PyPA's installed packaging cannot shadow them."""
    spec = importlib.util.spec_from_file_location(
        "algorover_versioning", Path(__file__).with_name("versioning.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PRODUCTS = _versioning().PRODUCTS


def production_plugin_candidates(root: Path | None = None, *, product: str) -> list[tuple[str, Path, list[str]]]:
    """Pick the highest stable SemVer ZIP for one product under its production delivery root."""
    if product not in PRODUCTS:
        raise ValueError(f"unknown product: {product}")
    root = ROOT if root is None else root
    versioning = _versioning()
    directory = root / "dist" / f"algorover-{product}-production" / "plugin-artifacts"
    prefix = f"algorover-{product}-"
    found: list[tuple[tuple[int, int, int], Path]] = []
    if not directory.is_symlink() and directory.is_dir():
        for path in directory.glob(f"{prefix}*.zip"):
            if path.is_symlink() or not path.is_file() or not path.name.endswith(".zip"):
                continue
            version = path.name[len(prefix):-len(".zip")]
            if versioning.SEMVER.fullmatch(version) is None:
                continue
            found.append((versioning.semver_key(version), path))
    if not found:
        raise ValueError(
            f"no production plugin ZIP for {product} under dist/algorover-{product}-production/plugin-artifacts"
        )
    found.sort()
    best = found[-1][1]
    older = [path.name for _, path in found[:-1]]
    return [(product, best, older)]


def resolve_publication_request(
    tokens: list[Path], root: Path | None = None,
) -> tuple[list[Path], list[tuple[str, Path, list[str]]] | None]:
    """Return explicit ZIP paths, or the highest ZIP when the product is named."""
    names: list[str] = []
    archives: list[Path] = []
    for token in tokens:
        text = token.as_posix()
        if len(token.parts) == 1 and text.lower() in PRODUCTS:
            names.append(text.lower())
        else:
            archives.append(token)
    if names and archives:
        raise ValueError("pass live, or a reviewed ZIP path, not both")
    if len(names) > 1:
        raise ValueError("name the product once")
    if not names and not archives:
        raise ValueError("specify live, or pass a reviewed ZIP")
    if names:
        chosen = production_plugin_candidates(root, product=names[0])
        return [chosen[0][1]], chosen
    return archives, None


def format_plugin_selection(chosen: list[tuple[str, Path, list[str]]]) -> str:
    lines = []
    for product, archive, older in chosen:
        lines.append(f"  {product}  {archive}")
        if older:
            lines.append("    未选较低版本: " + ", ".join(older))
    return "\n".join(lines)


def confirm_publication(chosen: list[tuple[str, Path, list[str]]], branch: str, *, destination: str = "官方 marketplace") -> None:
    """Require an exact yes from a terminal before publishing auto-selected ZIPs."""
    print(f"将发布以下最高版本插件到{destination}，分支 {branch}：", file=sys.stderr)
    print(format_plugin_selection(chosen), file=sys.stderr)
    if not sys.stdin.isatty():
        raise SystemExit("自动选择的插件包必须在终端输入 yes 才能发布")
    print("输入 yes 确认发布：", file=sys.stderr, end="", flush=True)
    if sys.stdin.readline().strip() != "yes":
        raise SystemExit("已取消发布")


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, encoding="utf-8",
                          stdout=subprocess.PIPE).stdout.strip()


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative == ".git" or relative.startswith(".git/"):
            continue
        if path.is_symlink():
            raise ValueError("marketplace must not contain symlinks")
        if path.is_file():
            digest.update(relative.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return "sha256:" + digest.hexdigest()


def host_mcp(product: str, root_variable: str, **environment: str) -> dict:
    return {"mcpServers": {f"algorover-{product}": {
        "type": "stdio", "command": "node",
        "args": [f"${{{root_variable}}}/resolver.mjs", product],
        "env": {"ALGOROVER_ENV": "production", **environment},
    }}}


def claude_mcp(product: str) -> dict:
    return host_mcp(product, "CLAUDE_PLUGIN_ROOT")


def render_cursor_plugin(plugin: Path, product: str, name: str, version: str, description: str, author: dict) -> None:
    """Cursor loads mcp.json and .cursor-plugin/plugin.json; drop the other hosts' MCP file."""
    packaged = plugin / ".mcp.json"
    if packaged.is_symlink() or not packaged.is_file():
        raise ValueError("cursor plugin is missing the packaged MCP file")
    packaged.unlink()
    write_json(plugin / "mcp.json", host_mcp(product, "CURSOR_PLUGIN_ROOT"))
    write_json(plugin / ".cursor-plugin/plugin.json", {
        "name": name, "version": version, "description": description, "author": author,
        "logo": "assets/icon.png", "skills": "./skills/", "mcpServers": "./mcp.json",
    })


def render_codebuddy_plugin(plugin: Path, product: str, name: str, version: str, description: str, author: dict) -> None:
    """WorkBuddy and CodeBuddy Code load .codebuddy-plugin/plugin.json and expand ${CODEBUDDY_PLUGIN_ROOT}."""
    # These assistants forward a card's call only for a tool that tools/list names, and hide tools
    # marked app-only from the model, so this copy lists the card tools (ADR 0020).
    write_json(plugin / ".mcp.json", host_mcp(product, "CODEBUDDY_PLUGIN_ROOT", ALGOROVER_LIST_CARD_TOOLS="1"))
    write_json(plugin / ".codebuddy-plugin/plugin.json", {
        "name": name, "version": version, "description": description, "author": author,
        "homepage": "https://www.algorover.ai/", "skills": "./skills/", "mcpServers": "./.mcp.json",
    })


def render_antigravity_plugin(plugin: Path, product: str, manifest: dict) -> None:
    (plugin / ".mcp.json").unlink()
    mcp = host_mcp(product, "PLUGIN_ROOT")
    del mcp["mcpServers"][f"algorover-{product}"]["type"]
    write_json(plugin / "mcp_config.json", mcp)
    interface = manifest["interface"]
    write_json(plugin / ".antigravity-plugin/plugin.json", {
        "$schema": "https://antigravity.google/schemas/v1/plugin.json",
        **{key: manifest[key] for key in ("name", "version", "description", "author")},
        "displayName": interface["displayName"],
        "logo": "assets/icon.png",
        "suggestedPrompts": interface["defaultPrompt"],
    })


def _foreign_host_pattern(host: str) -> re.Pattern[str]:
    """Text that names another assistant: its label, manifest directory, root variable or extension key."""
    parts = []
    for other in HOSTS:
        if other != host:
            label = HOST_LABELS[other].split()[0]
            vendor = "openai" if other == "codex" else other
            parts.append(rf"\b{label}\b|\.{other}-plugin|{other.upper()}_PLUGIN_ROOT|com\.{vendor}")
    return re.compile("|".join(parts))


def render_host_plugin(plugin: Path, host: str) -> None:
    """Make one extracted plugin copy serve only ``host``.

    The copy keeps only its own manifest, its resolver reads that manifest (also in the file list it
    sends to a VPS), and its skills name the assistant they ship with. Every rewrite must hit, and no
    text file may still name another assistant afterwards, so a source change cannot slip through.
    """
    for other in HOSTS:
        if other != host and (plugin / f".{other}-plugin").exists():
            shutil.rmtree(managed_path(plugin, f".{other}-plugin"))
    if not (plugin / f".{host}-plugin/plugin.json").is_file():
        raise ValueError(f"{host} plugin is missing its own manifest")
    if host != "codex":
        resolver = plugin / "resolver.mjs"
        source = resolver.read_text(encoding="utf-8")
        if source.count(".codex-plugin") != 2:
            raise ValueError("resolver manifest references differ from the expected two")
        resolver.write_text(source.replace(".codex-plugin", f".{host}-plugin"), encoding="utf-8", newline="\n")
        renamed = 0
        for skill in sorted((plugin / "skills").rglob("*.md")):
            text, count = re.subn(r"\bCodex\b", HOST_LABELS[host], skill.read_text(encoding="utf-8"))
            if count:
                skill.write_text(text, encoding="utf-8", newline="\n")
                renamed += count
        if not renamed:
            raise ValueError("skills no longer name the assistant; update the host rendering")
    foreign = _foreign_host_pattern(host)
    for path in sorted(plugin.rglob("*")):
        if path.is_file() and path.suffix in {".md", ".mjs", ".json"} and foreign.search(path.read_text(encoding="utf-8")):
            raise ValueError(f"{host} plugin names another assistant: {path.relative_to(plugin).as_posix()}")


def copy_hub_files(destination: Path) -> None:
    """Copy the hub's own files (README, licence, images, checks) into a candidate or a clone."""
    for relative in HUB_PATHS:
        source = managed_path(HUB, relative)
        target = managed_path(destination, relative)
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        elif source.is_file():
            shutil.copyfile(source, target)
        else:
            raise ValueError(f"hub file is missing: {relative}")


def build_candidate(plugin_zips: list[Path], destination: Path, branch: str, *, execute: bool = False) -> dict:
    """Audit before extraction, then render one self-contained copy per assistant."""
    if branch not in BRANCHES:
        raise ValueError("unsupported marketplace branch")
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("candidate destination must be empty")
    sys.path[:0] = [str(ROOT / "apps/algorover-host/src"), str(ROOT / "python/algorover-core/src")]
    from algorover_core.contracts.runtime_manifest import RuntimeProfile
    from algorover_runtime_host.plugin_staging import PluginArchiveAuditor
    # Resolve our script explicitly: PyPA's installed packaging is a different package.
    spec = importlib.util.spec_from_file_location(
        "algorover_build_delivery", Path(__file__).with_name("build_delivery.py")
    )
    assert spec is not None and spec.loader is not None
    delivery_tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(delivery_tools)
    validate_plugin_release = delivery_tools.validate_plugin_release
    archives = delivery_tools.selected_plugin_archives(plugin_zips)

    auditor = PluginArchiveAuditor()
    products = []
    codex_entries = []
    claude_entries = []
    config = json.loads((ROOT / "packaging/delivery-config.json").read_text())
    production = config["environments"]["production"]
    # Validate every selected product before creating the candidate.
    sources = []
    for product, archive in archives.items():
        if archive.is_symlink():
            raise ValueError("plugin ZIP must not be a symlink")
        archive = archive.resolve(strict=True)
        content_digest = auditor.audit_zip(archive, RuntimeProfile(product))
        with zipfile.ZipFile(archive) as package:
            delivery = json.loads(package.read("delivery.json"))
        version = (ROOT / f"packaging/{product}/VERSION").read_text().strip()
        expected_channel = f"{production['base_url']}/{product}/channels/production.json"
        if (delivery["environment"] != "production" or delivery["product"] != product
                or delivery["product_version"] != version
                or delivery["channel_url"] != expected_channel
                or delivery["marketplace_origin"] != production["marketplace_origin"]):
            raise ValueError(f"{product}: require current production ZIP with public channel")
        with zipfile.ZipFile(archive) as package:
            manifest = json.loads(package.read(".codex-plugin/plugin.json"))
        if manifest["version"] != version:
            raise ValueError(f"{product}: release ZIP must use pure product version")
        validate_plugin_release(archive, product)
        if execute:
            # Never list a plugin whose Runtimes R2 does not serve yet; main also needs the channel.
            delivery_tools.require_plugin_publication(archive.parent.parent, branch)
        sources.append((product, archive, content_digest, manifest))
    cursor_entries = []
    codebuddy_entries = []
    for product, archive, content_digest, manifest in sources:
        name, version, description, author = (manifest[key] for key in ("name", "version", "description", "author"))
        for host in HOSTS:
            plugin = destination / "plugins" / host / name
            plugin.mkdir(parents=True)
            with zipfile.ZipFile(archive) as package:
                package.extractall(plugin)
            if auditor.audit_directory(plugin, RuntimeProfile(product)) != content_digest:
                raise ValueError("extracted plugin differs from audited ZIP")
            if host == "claude":
                # Claude resolves package files through its documented root variable.
                # Business code and the product identity remain byte-for-byte unchanged.
                write_json(plugin / ".mcp.json", claude_mcp(product))
            elif host == "cursor":
                # Cursor discovers mcp.json and expands ${CURSOR_PLUGIN_ROOT}.
                render_cursor_plugin(plugin, product, name, version, description, author)
            elif host == "codebuddy":
                render_codebuddy_plugin(plugin, product, name, version, description, author)
            elif host == "antigravity":
                render_antigravity_plugin(plugin, product, manifest)
            render_host_plugin(plugin, host)
        codex_entries.append({"name": name, "source": {"source": "local", "path": f"./plugins/codex/{name}"},
                              "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                              "category": "Productivity"})
        claude_entries.append({"name": name, "source": f"./plugins/claude/{name}"})
        cursor_entries.append({"name": name, "source": f"plugins/cursor/{name}", "description": description})
        # WorkBuddy requires name, source and description on every entry.
        codebuddy_entries.append({"name": name, "source": f"./plugins/codebuddy/{name}",
                                  "description": description, "version": version})
        products.append({"product": product, "version": version, "name": name,
                         "archive_sha256": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest(),
                         "source_content_digest": content_digest,
                         **{f"{host}_content_digest": tree_digest(destination / "plugins" / host / name)
                            for host in HOSTS}})
    write_json(destination / ".agents/plugins/marketplace.json", {
        "name": "algorover", "interface": {"displayName": "AlgoRover"}, "plugins": codex_entries})
    write_json(destination / ".claude-plugin/marketplace.json", {
        "name": "algorover", "owner": {"name": "AlgoRover"},
        "metadata": {"description": DESCRIPTION}, "plugins": claude_entries})
    write_json(destination / ".cursor-plugin/marketplace.json", {
        "name": "algorover", "owner": {"name": "AlgoRover"},
        "metadata": {"description": DESCRIPTION},
        "plugins": cursor_entries})
    write_json(destination / ".codebuddy-plugin/marketplace.json", {
        "name": "algorover", "owner": {"name": "AlgoRover"},
        "description": DESCRIPTION, "metadata": {"description": DESCRIPTION},
        "plugins": codebuddy_entries})
    receipt = {"schema": "algorover-marketplace-release-v1", "marketplace": "algorover",
               "branch": branch, "products": products,
               "claude_adapter": "Claude-only manifest, resolver and skills; MCP uses ${CLAUDE_PLUGIN_ROOT}",
               "cursor_adapter": "Cursor-only manifest, resolver and skills; mcp.json uses ${CURSOR_PLUGIN_ROOT}",
               "codebuddy_adapter": "WorkBuddy/CodeBuddy-only manifest, resolver and skills; MCP uses ${CODEBUDDY_PLUGIN_ROOT}"}
    write_json(destination / "release.json", receipt)
    copy_hub_files(destination)
    return receipt


def managed_path(root: Path, relative: str) -> Path:
    parts = Path(relative)
    if parts.is_absolute() or ".." in parts.parts:
        raise ValueError("managed marketplace path must stay inside its repository")
    path = root
    for part in parts.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("managed marketplace path is a symlink")
    return path


def merge_records(previous: list, incoming: list, key: str) -> list[dict]:
    records: dict[str, dict] = {}
    for group in (previous, incoming):
        if not isinstance(group, list):
            raise ValueError("marketplace records must be a list")
        names: set[str] = set()
        for record in group:
            name = record.get(key) if isinstance(record, dict) else None
            if not isinstance(name, str) or not name or name in names:
                raise ValueError(f"invalid or duplicate marketplace record: {key}")
            names.add(name)
            records[name] = record
    return [records[name] for name in sorted(records)]


def merge_candidate(candidate: Path, repository: Path, branch: str) -> dict:
    incoming = json.loads(managed_path(candidate, "release.json").read_text(encoding="utf-8"))
    receipt_path = managed_path(repository, "release.json")
    previous = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else {"products": []}
    for receipt in (incoming, previous):
        if receipt is previous and not receipt_path.exists():
            continue
        if (receipt.get("schema") != "algorover-marketplace-release-v1"
                or receipt.get("marketplace") != "algorover"
                or (receipt is incoming and receipt.get("branch") != branch)):
            raise ValueError("marketplace release identity differs from selected branch")
    if not isinstance(previous.get("products"), list):
        raise ValueError("marketplace records must be a list")
    # A retired product is dropped only under the exact plugin name this repository published.
    published = [
        record for record in previous["products"]
        if not (isinstance(record, dict) and record.get("product") in RETIRED_PLUGINS
                and record.get("name") == RETIRED_PLUGINS[record["product"]])
    ]
    products = merge_records(published, incoming["products"], "product")
    config = json.loads((ROOT / "packaging/delivery-config.json").read_text(encoding="utf-8"))
    product_names = {product: value["production_plugin"] for product, value in config["products"].items()}
    for product in products:
        if product.get("name") != product_names.get(product["product"]):
            raise ValueError("marketplace release product name is invalid")

    retired = set(RETIRED_PLUGINS.values())
    catalogs = {}
    for relative in CATALOGS:
        current_path = managed_path(repository, relative)
        current = json.loads(current_path.read_text(encoding="utf-8")) if current_path.exists() else {"plugins": []}
        update = json.loads(managed_path(candidate, relative).read_text(encoding="utf-8"))
        if not isinstance(current.get("plugins"), list):
            raise ValueError("marketplace records must be a list")
        kept = [entry for entry in current["plugins"] if not (isinstance(entry, dict) and entry.get("name") in retired)]
        entries = merge_records(kept, update["plugins"], "name")
        names = {entry["name"] for entry in entries if entry["name"] in product_names.values()}
        if names != {product["name"] for product in products}:
            raise ValueError("marketplace catalog differs from release products")
        catalogs[relative] = {**current, **update, "plugins": entries}

    for name in sorted(retired):
        for host in HOSTS:
            target = managed_path(repository, f"plugins/{host}/{name}")
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                raise ValueError("marketplace plugin path must be a directory")
    for product in incoming["products"]:
        for host in HOSTS:
            relative = f"plugins/{host}/{product['name']}"
            source = managed_path(candidate, relative)
            target = managed_path(repository, relative)
            if not source.is_dir() or (target.exists() and not target.is_dir()):
                raise ValueError("marketplace plugin path must be a directory")
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target)
    for product in products:
        for host in HOSTS:
            if not managed_path(repository, f"plugins/{host}/{product['name']}").is_dir():
                raise ValueError("preserved marketplace plugin is missing")
    for relative, catalog in catalogs.items():
        write_json(repository / relative, catalog)
    copy_hub_files(repository)
    receipt = {**previous, **incoming, "products": products}
    write_json(receipt_path, receipt)
    return receipt


def publish(candidate: Path, branch: str, repository: str = REPOSITORY) -> dict:
    """Fast-forward only; preserve unmanaged remote files and make repeats no-ops."""
    if branch not in BRANCHES:
        raise ValueError("unsupported marketplace branch")
    with tempfile.TemporaryDirectory(prefix="algorover-marketplace-push-") as temporary:
        clone = Path(temporary) / "repository"
        git("clone", "--quiet", "--single-branch", "--branch", branch, repository, str(clone))
        for relative in MANAGED:
            managed_path(clone, relative)
        merge_candidate(candidate, clone, branch)
        git("add", "--", *MANAGED, cwd=clone)
        changed = bool(git("status", "--porcelain", cwd=clone))
        if changed:
            git("diff", "--cached", "--check", cwd=clone)
            receipt = json.loads((candidate / "release.json").read_text())
            versions = ", ".join(f"{p['product']} {p['version']}" for p in receipt["products"])
            commit_publication(clone, f"deploy(marketplace): 同步 {versions}")
            git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", cwd=clone)
        head = git("rev-parse", "HEAD", cwd=clone)
        remote = git("ls-remote", "--heads", repository, f"refs/heads/{branch}").split()
        if not remote or remote[0] != head:
            raise ValueError("remote marketplace head differs; inspect before retrying")
        return {"repository": repository, "branch": branch, "commit": head, "changed": changed}


def synchronize(args) -> int:
    archives, chosen = resolve_publication_request(list(args.plugin_zips))
    args.plugin_zips = archives
    if chosen is not None:
        if args.execute:
            confirm_publication(chosen, args.branch, destination="官方 marketplace")
        else:
            print(f"已选择 {chosen[0][0]} 的最高版本插件包：", file=sys.stderr)
            print(format_plugin_selection(chosen), file=sys.stderr)
    with tempfile.TemporaryDirectory(prefix="algorover-marketplace-build-") as temporary:
        candidate = Path(temporary) / "candidate"
        receipt = build_candidate(args.plugin_zips, candidate, args.branch, execute=args.execute)
        if args.output.is_symlink():
            raise ValueError("output must not be a symlink")
        output = args.output.resolve()
        if output.exists():
            if output.is_symlink() or output == ROOT or not output.is_relative_to(ROOT / "dist"):
                raise ValueError("existing output must be a generated directory under dist")
            marker = output / "release.json"
            if not marker.is_file() or json.loads(marker.read_text()).get("schema") != receipt["schema"]:
                raise ValueError("refusing to replace unrecognized output")
            shutil.rmtree(output)
        shutil.copytree(candidate, output)
        result = {"output": str(output), "release": receipt, "published": False}
        if args.execute:
            result.update(publish(candidate, args.branch))
            result["published"] = True
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0
