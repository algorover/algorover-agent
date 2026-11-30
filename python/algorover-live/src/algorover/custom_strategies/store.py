"""Local state of an account's custom strategies.

    <account>/custom-strategies/<id>/strategy.json   label, source, revisions
    <account>/custom-strategies/<id>/draft/          the editable copy
    <account>/strategies/custom_<id>_r<N>/           committed revision N (immutable)
    <account>/strategy-configurations/custom_<id>_r<N>/  its panel settings

Every change runs under one account lock. A revision directory appears by renaming a
fully checked staging directory, and ``strategy.json`` is written atomically after it,
so an interrupted commit leaves at most an unreferenced directory that the next commit of
the same revision number replaces.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import secrets
import shutil
from typing import Any, Callable, Iterator, Mapping
from algorover.custom_strategies import markets as market_rules, naming
from algorover.custom_strategies.package import REQUIRED_FILES, REVISION_RECORD, MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES, PackageFileError, content_digests, copy_package, custom_manifest, file_digests, ignored_files, manifest_names, package_files, package_path, read_json_object, replace_package_files, rewrite_package_imports, write_file_atomic, write_json_atomic
from algorover.platform.file_lock import FileLock
from algorover.packages.installed import PackageError, installed_package_digest, legacy_package_digest, strategy_directory
from algorover.custom_strategies import revision_changes
from algorover.packages import listing


RECORD_SCHEMA = "algorover-custom-strategy-v2"


LEGACY_RECORD_SCHEMA = "algorover-custom-strategy-v1"


MAX_RECORD_BYTES = 1024 * 1024


MAX_LEGACY_RECORD_BYTES = 64 * MAX_RECORD_BYTES


REVISION_SCHEMA = "algorover-custom-revision-v1"


MARKER_SOURCE = "custom"


MAX_CUSTOM_STRATEGIES = 500


MAX_PROBLEMS = 100


_REQUEST_LOG_LIMIT = 200


# check(staging directory, module name, package digest, presets) -> {"problems": [...], "descriptor": {...} | None}
PackageCheck = Callable[[Path, str, str, list[str]], dict[str, Any]]


# validate(staging directory, descriptor, presets) -> problems
ParameterCheck = Callable[[Path, dict[str, Any], list[str]], list[dict[str, Any]]]


# Rebases one saved configuration of the previous package on the new revision's package (the workspace's
# ``inherit_workspace_configuration``): (new directory, stored value, previous directory, changes list).
ConfigurationInherit = Callable[[Path, dict[str, Any], Path, list[dict[str, Any]]], dict[str, Any]]


class CustomStrategyError(Exception):
    """A refusal with a product failure code (``custom_*`` or a shared one)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class CustomStrategyStore:
    """One account's custom strategies (``account_root`` = ``<state>/accounts/<key>``)."""

    def __init__(self, account_root: Path, *, owner_id: str) -> None:
        self.account_root = account_root
        self.owner_id = owner_id
        self.root = account_root / "custom-strategies"
        self.strategies = account_root / "strategies"
        self.configurations = account_root / "strategy-configurations"

    # -- paths and records -------------------------------------------------------------

    def directory(self, custom_id: str) -> Path:
        if not naming.valid_custom_id(custom_id):
            raise CustomStrategyError("custom_strategy_not_found")
        return self.root / custom_id

    def draft_directory(self, custom_id: str) -> Path:
        return self.directory(custom_id) / "draft"

    def revision_directory(self, custom_id: str, revision: int) -> Path:
        return self.strategies / naming.revision_directory(custom_id, revision)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with FileLock(str(self.root / ".lock")):
            yield

    def ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(path.name for path in self.root.iterdir()
                      if path.is_dir() and not path.is_symlink() and naming.valid_custom_id(path.name)
                      and (path / "strategy.json").is_file())

    def load(self, custom_id: str) -> dict[str, Any]:
        # The workspace may already hold the strategy lock; a read takes no account lock and
        # migrates no state.
        return self._read_record(custom_id)

    def _load_for_write(self, custom_id: str) -> dict[str, Any]:
        record = self._read_record(custom_id)
        if record["schema"] == LEGACY_RECORD_SCHEMA:
            with self.locked():
                record = self._read_record(custom_id)
                if record["schema"] == LEGACY_RECORD_SCHEMA:
                    self._migrate_record(record)
        return record

    def _read_record(self, custom_id: str) -> dict[str, Any]:
        path = self.directory(custom_id) / "strategy.json"
        record = self._read_object(path, MAX_LEGACY_RECORD_BYTES, "custom_strategy_not_found")
        if not _valid_record(record, custom_id):
            raise CustomStrategyError("custom_strategy_corrupt", "strategy.json fields are invalid")
        if record["schema"] == RECORD_SCHEMA and path.stat().st_size > MAX_RECORD_BYTES:
            raise CustomStrategyError("custom_strategy_corrupt", "strategy.json exceeds the index capacity")
        return record

    @staticmethod
    def _read_object(path: Path, maximum: int, missing_code: str) -> dict[str, Any]:
        try:
            return read_json_object(path, maximum=maximum)
        except FileNotFoundError as error:
            raise CustomStrategyError(missing_code) from error
        except (OSError, ValueError) as error:
            raise CustomStrategyError("custom_strategy_corrupt", str(error)[:200]) from error

    def _migrate_record(self, record: dict[str, Any]) -> None:
        # Revision packages keep their original bytes; the embedded history of a missing revision
        # stays in the index.
        entries = []
        for entry in record["revisions"]:
            directory = self.revision_directory(record["id"], entry["revision"])
            if directory.is_dir():
                revision = self._read_revision(record["id"], entry)
                if revision.get("changes") != entry.get("changes"):
                    raise CustomStrategyError("custom_strategy_corrupt", "revision history does not match the index")
                entry = {key: value for key, value in entry.items() if key != "changes"}
            entries.append(entry)
        migrated = {**record, "schema": RECORD_SCHEMA, "revisions": entries}
        payload = self._record_payload(migrated)
        write_file_atomic(self.directory(record["id"]) / "strategy.json", payload)
        record.update(migrated)

    def _read_revision(self, custom_id: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        directory = self.revision_directory(custom_id, entry["revision"])
        if directory.is_symlink():
            raise CustomStrategyError("custom_strategy_corrupt", "revision directory is a symbolic link")
        revision = self._read_object(directory / REVISION_RECORD, MAX_TOTAL_BYTES, "custom_strategy_corrupt")
        if (revision.get("schema") != REVISION_SCHEMA or revision.get("custom_id") != custom_id
                or any(revision.get(key) != value for key, value in entry.items() if key != "package_digest")):
            raise CustomStrategyError("custom_strategy_corrupt", "revision identity does not match the index")
        changes = revision.get("changes")
        if not isinstance(changes, dict) or not isinstance(changes.get("parameters"), list) or not isinstance(changes.get("files"), list):
            raise CustomStrategyError("custom_strategy_corrupt", "revision history is invalid")
        return revision

    def revision_changes(self, custom_id: str, entry: Mapping[str, Any]) -> dict[str, Any] | None:
        if "changes" in entry:
            return entry["changes"]
        if not self.revision_directory(custom_id, entry["revision"]).is_dir():
            return None
        return self._read_revision(custom_id, entry)["changes"]

    def records(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Every readable record and the ids that could not be read."""
        records, unreadable = [], []
        for custom_id in self.ids():
            try:
                records.append(self.load(custom_id))
            except CustomStrategyError as error:
                unreadable.append({"custom_id": custom_id, "code": error.code})
        return records, unreadable

    def _save(self, record: dict[str, Any]) -> None:
        record["updated_at"] = _now()
        write_file_atomic(self.directory(record["id"]) / "strategy.json", self._record_payload(record))

    @staticmethod
    def _record_payload(record: Mapping[str, Any]) -> bytes:
        payload = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > MAX_RECORD_BYTES:
            raise CustomStrategyError("custom_strategy_limit", "strategy revision index exceeds its capacity")
        return payload

    # -- idempotent requests -------------------------------------------------------------

    def _replayed(self, operation: str, key: str | None, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
        if not key:
            return None
        for entry in self._request_log():
            if entry.get("key") == revision_changes._digest(key):
                if entry.get("operation") != operation or entry.get("arguments") != revision_changes._digest(arguments):
                    raise CustomStrategyError("idempotency_conflict")
                return entry.get("result")
        return None

    def _remember(self, operation: str, key: str | None, arguments: Mapping[str, Any], result: dict[str, Any]) -> None:
        if not key:
            return
        entries = [entry for entry in self._request_log() if entry.get("key") != revision_changes._digest(key)]
        entries.append({"key": revision_changes._digest(key), "operation": operation, "arguments": revision_changes._digest(arguments),
                        "result": result, "at": _now()})
        write_json_atomic(self.root / ".requests.json", entries[-_REQUEST_LOG_LIMIT:])

    def _request_log(self) -> list[dict[str, Any]]:
        path = self.root / ".requests.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

    # -- create ----------------------------------------------------------------------------

    def create(self, *, source_slug: str, source_version: str, label: str | None,
               idempotency_key: str | None) -> dict[str, Any]:
        """Copy an installed strategy (Marketplace or a custom revision) into a new draft."""
        arguments = {"source_slug": source_slug, "source_version": source_version, "label": label}
        with self.locked():
            replayed = self._replayed("create", idempotency_key, arguments)
            if replayed is not None:
                return replayed
            source_directory = strategy_directory(self.strategies, source_slug)
            try:
                installed_package_digest(self.strategies, source_slug, source_version)
            except (PackageError, OSError, ValueError) as error:
                raise CustomStrategyError("custom_source_not_installed") from error
            records, _ = self.records()
            if len(records) >= MAX_CUSTOM_STRATEGIES:
                raise CustomStrategyError("custom_strategy_limit")
            parsed = naming.parse_revision_slug(source_slug)
            if parsed is not None:
                parent = self.load(parsed[0])
                source = {"kind": "custom", "custom_id": parsed[0], "revision": parsed[1],
                          "slug": source_slug, "version": source_version}
                root = dict(parent["root"])
            else:
                try:
                    manifest = read_json_object(source_directory / "marketplace.json")
                except (OSError, ValueError) as error:
                    raise CustomStrategyError("custom_source_not_installed", "marketplace.json is unreadable") from error
                source = {"kind": "marketplace", "slug": source_slug, "version": source_version}
                root = {"slug": source_slug, "version": source_version,
                        "names": manifest_names(listing.listed(source_directory, manifest), source_slug)}
            siblings = [record for record in records if record["root"]["slug"] == root["slug"]]
            label_record, adjusted = self._label(label, root, siblings)
            custom_id = naming.new_custom_id(self.ids())
            directory = self.root / custom_id
            draft = directory / "draft"
            try:
                copy_package(source_directory, draft)
            except PackageFileError as error:
                shutil.rmtree(directory, ignore_errors=True)
                raise CustomStrategyError("custom_source_not_installed", error.code) from error
            (draft / REVISION_RECORD).unlink(missing_ok=True)
            notices = [_import_notice(problem) for problem in rewrite_package_imports(draft)]
            manifest_path = draft / "marketplace.json"
            if manifest_path.is_file():
                write_json_atomic(manifest_path, custom_manifest(read_json_object(manifest_path)))
            now = _now()
            record = {
                "schema": RECORD_SCHEMA, "id": custom_id, "owner_id": self.owner_id,
                "label": label_record, "source": source, "root": root,
                "current_revision": 0, "revisions": [],
                "source_configurations": source_directory.name,
                # What the draft held right after the copy: the first revision's changes are
                # measured against it (import rewriting is not the user's change).
                "fork_files": file_digests(draft),
                "fork_markets": revision_changes.preset_markets_signature(draft),
                "created_at": now, "updated_at": now,
            }
            self._save(record)
            result = {"custom_id": custom_id, "label_adjusted": adjusted, "notices": notices}
            self._remember("create", idempotency_key, arguments, result)
            return result

    def _label(self, value: str | None, root: Mapping[str, Any], siblings: list[dict[str, Any]],
               *, exclude: str | None = None) -> tuple[dict[str, Any], bool]:
        others = [record for record in siblings if record["id"] != exclude]
        if value is None or (isinstance(value, str) and not value.strip()):
            return naming.auto_label(naming.next_auto_seq(record["label"] for record in others)), False
        try:
            text = naming.validate_label(value, root["names"].values())
            text, adjusted = naming.unique_label(text, [item for record in others
                                                        for item in naming.label_texts(record["label"])])
        except naming.LabelError as error:
            raise CustomStrategyError("custom_label_invalid", error.reason) from error
        return naming.user_label(text), adjusted

    # -- label ----------------------------------------------------------------------------

    def update_label(self, custom_id: str, label: str | None) -> dict[str, Any]:
        with self.locked():
            record = self._load_for_write(custom_id)
            records, _ = self.records()
            siblings = [item for item in records if item["root"]["slug"] == record["root"]["slug"]]
            if label is None and record["label"].get("kind") == "auto":
                return {"custom_id": custom_id, "label_adjusted": False}
            record["label"], adjusted = self._label(label, record["root"], siblings, exclude=custom_id)
            self._save(record)
            return {"custom_id": custom_id, "label_adjusted": adjusted}

    # -- submission -----------------------------------------------------------------------

    def mark_submitted(self, custom_id: str, revision: int, submitted_at: str | None) -> None:
        """Remember on this machine that a revision was uploaded for review (ADR 0026).
        ``submitted_at`` is when the service received it; without one, now."""
        with self.locked():
            record = self._load_for_write(custom_id)
            if not any(item["revision"] == revision for item in record["revisions"]):
                raise CustomStrategyError("custom_revision_not_found")
            # Kept beside the revision index, not in it: an index entry must equal the revision's own record.
            entries = {**submissions(record), revision: submitted_at or _now()}
            record["submissions"] = [{"revision": number, "submitted_at": at} for number, at in sorted(entries.items())]
            self._save(record)

    # -- draft ----------------------------------------------------------------------------

    def draft_status(self, record: Mapping[str, Any]) -> dict[str, Any]:
        draft = self.draft_directory(record["id"])
        current = int(record["current_revision"])
        try:
            files = file_digests(draft)
            fingerprint = content_digests(draft)["content_digest"] if files else None
        except PackageFileError:
            # A link in the draft: it cannot be saved until the user removes it.
            files, fingerprint = {"<link>": ""}, None
        digests = {item["revision"]: item["content_digest"] for item in record["revisions"]}
        matches = next((revision for revision, digest in sorted(digests.items(), reverse=True)
                        if digest == fingerprint), None)
        changed: list[str] = []
        if current:
            try:
                committed = file_digests(self.revision_directory(record["id"], current))
            except PackageFileError:
                committed = {}
            changed = sorted(name for name in set(files) | set(committed) if files.get(name) != committed.get(name))
        state = "new" if not current else "clean" if matches == current else "modified"
        return {"state": state, "path": str(draft), "matches_revision": matches,
                "changed_files": changed[:50], "ignored_files": ignored_files(draft)}

    def draft_files(self, custom_id: str) -> dict[str, Any]:
        record = self.load(custom_id)
        draft = self.draft_directory(custom_id)
        try:
            files = package_files(draft)
        except PackageFileError as error:
            raise CustomStrategyError(error.code, error.path) from error
        return {"custom_id": custom_id, "files": [
            {"path": relative, "bytes": path.stat().st_size,
             "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for relative, path in files.items()],
            "draft": self.draft_status(record)}

    def draft_read(self, custom_id: str, path: str) -> dict[str, Any]:
        self.load(custom_id)
        relative = self._draft_path(path)
        target = self.draft_directory(custom_id) / relative
        if target.is_symlink() or not target.is_file():
            raise CustomStrategyError("custom_draft_path_invalid", path)
        payload = target.read_bytes()
        if len(payload) > MAX_FILE_BYTES:
            raise CustomStrategyError("custom_draft_too_large", path)
        try:
            content = payload.decode("utf-8")
        except UnicodeDecodeError as error:
            raise CustomStrategyError("custom_draft_path_invalid", f"{path} is not UTF-8 text") from error
        return {"custom_id": custom_id, "path": relative.as_posix(), "content": content,
                "sha256": hashlib.sha256(payload).hexdigest(), "bytes": len(payload)}

    def draft_write(self, custom_id: str, path: str, content: str | None, *,
                    expected_sha256: str | None = None) -> dict[str, Any]:
        """Write (``content``) or delete (``None``) one draft file."""
        relative = self._draft_path(path)
        with self.locked():
            record = self._load_for_write(custom_id)
            draft = self.draft_directory(custom_id)
            target = draft / relative
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise CustomStrategyError("custom_draft_path_invalid", path)
            if expected_sha256 is not None:
                current = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
                if current != expected_sha256:
                    raise CustomStrategyError("custom_draft_changed", path)
            if content is None:
                if relative.as_posix() in REQUIRED_FILES:
                    raise CustomStrategyError("custom_draft_path_invalid", f"{path} is required")
                target.unlink(missing_ok=True)
                payload = b""
            else:
                payload = content.encode("utf-8")
                if len(payload) > MAX_FILE_BYTES:
                    raise CustomStrategyError("custom_draft_too_large", path)
                others = [item for name, item in package_files(draft).items() if name != relative.as_posix()]
                if len(others) + 1 > MAX_FILES or sum(item.stat().st_size for item in others) + len(payload) > MAX_TOTAL_BYTES:
                    raise CustomStrategyError("custom_draft_too_large", path)
                write_file_atomic(target, payload)
            return {"custom_id": custom_id, "path": relative.as_posix(), "deleted": content is None,
                    "sha256": hashlib.sha256(payload).hexdigest() if content is not None else None,
                    "bytes": len(payload), "draft": self.draft_status(record)}

    def draft_reset(self, custom_id: str, revision: int | None) -> dict[str, Any]:
        """Make the draft equal a revision (default: the current one; with no revision yet,
        a fresh copy of the source)."""
        with self.locked():
            record = self._load_for_write(custom_id)
            target = revision if revision is not None else int(record["current_revision"])
            draft = self.draft_directory(custom_id)
            if target:
                if target not in {item["revision"] for item in record["revisions"]}:
                    raise CustomStrategyError("custom_revision_not_found")
                source = self.revision_directory(custom_id, target)
                if not source.is_dir():
                    raise CustomStrategyError("custom_revision_not_found")
                replace_package_files(source, draft)
            else:
                source = record["source"]
                try:
                    installed_package_digest(self.strategies, source["slug"], source["version"])
                except (PackageError, OSError, ValueError) as error:
                    raise CustomStrategyError("custom_source_not_installed") from error
                fresh = self.directory(custom_id) / f".reset-{secrets.token_hex(4)}"
                try:
                    copy_package(strategy_directory(self.strategies, source["slug"]), fresh)
                    (fresh / REVISION_RECORD).unlink(missing_ok=True)
                    rewrite_package_imports(fresh)
                    manifest = fresh / "marketplace.json"
                    if manifest.is_file():
                        write_json_atomic(manifest, custom_manifest(read_json_object(manifest)))
                    replace_package_files(fresh, draft)
                finally:
                    shutil.rmtree(fresh, ignore_errors=True)
            return {"custom_id": custom_id, "draft": self.draft_status(record)}

    def draft_market(self, custom_id: str, *, preset: str, symbol: str | None, timeframe: str | None, apply: bool,
                     remove_venues: list[str] | None, expected_sha256: str | None,
                     replacements: dict[str, str] | None = None, add_symbols: list[str] | None = None,
                     remove_symbols: list[str] | None = None) -> dict[str, Any]:
        """Change what ``configs/<preset>.json`` of the draft trades: the strategy's market, the
        backtest data and every venue variant together (``markets.retarget``). The draft's other
        presets that trade the same symbol take the change with it (``markets.retarget_followers``):
        each is a configuration the user can deploy, and it would otherwise keep the old market.
        Without ``apply`` only the plan is answered; applying needs the plan's ``preset_sha256``
        (over every preset file the plan read) and its removed venues confirmed in ``remove_venues``.

        ``replacements`` (``{"BTC": "SOL"}``), ``add_symbols`` and ``remove_symbols`` are the change of a
        basket instead: each named symbol is replaced everywhere, then the removed slots are taken out
        and the added symbols appended (``markets.retarget_basket``)."""
        basket = replacements is not None or bool(add_symbols) or bool(remove_symbols)
        with self.locked():
            record = self._load_for_write(custom_id)
            configs = self.draft_directory(custom_id) / "configs"
            path = configs / f"{preset}.json"
            if path.is_symlink() or not path.is_file():
                raise CustomStrategyError("custom_market_unsupported", f"configs/{preset}.json does not exist")
            payload = path.read_bytes()
            try:
                value = json.loads(payload)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise CustomStrategyError("custom_market_unsupported", f"configs/{preset}.json is not valid JSON") from error
            if not isinstance(value, dict):
                raise CustomStrategyError("custom_market_unsupported", f"configs/{preset}.json is not a JSON object")
            payloads = {preset: payload}
            others: dict[str, Any] = {}
            for other in sorted(configs.glob("*.json")):
                if other.stem == preset or other.is_symlink() or not other.is_file():
                    continue
                payloads[other.stem] = other.read_bytes() if other.stat().st_size <= MAX_FILE_BYTES else b""
                try:
                    others[other.stem] = json.loads(payloads[other.stem])
                except (UnicodeDecodeError, json.JSONDecodeError):
                    others[other.stem] = None
            try:
                if basket:
                    resize = {"add": list(add_symbols or []), "remove": list(remove_symbols or [])}
                    changed, changes = market_rules.retarget_basket(value, replacements or {}, **resize)
                    followers, presets = market_rules.retarget_followers(value, others, replacements=replacements or {}, **resize)
                else:
                    changed, changes = market_rules.retarget(value, str(symbol), str(timeframe))
                    followers, presets = market_rules.retarget_followers(value, others, symbol=str(symbol), timeframe=str(timeframe))
            except market_rules.MarketChangeError as error:
                raise CustomStrategyError("custom_market_unsupported", f"{error.reason}: {error}") from error
            # One digest over every preset the plan read: a file edited after the plan was shown refuses the apply.
            digest = hashlib.sha256(b"".join(
                f"{name}:{hashlib.sha256(content).hexdigest()}\n".encode() for name, content in sorted(payloads.items()))).hexdigest()
            removed = sorted({item["venue"] for item in changes if item["action"] == "remove"}
                             | {venue for item in presets for venue in item["remove_venues"]})
            plan = {"preset": preset, "symbol": symbol, "timeframe": timeframe, "changes": changes,
                    "presets": presets, "remove_venues": removed, "preset_sha256": digest}
            if basket:
                plan = {"preset": preset, "kind": "basket", "replacements": dict(sorted((replacements or {}).items())),
                        "add_symbols": list(add_symbols or []), "remove_symbols": list(remove_symbols or []),
                        "changes": changes, "presets": presets, "remove_venues": removed, "preset_sha256": digest}
            if not apply:
                return {"applied": False, "plan": plan}
            if expected_sha256 != digest:
                raise CustomStrategyError("custom_draft_changed", f"configs/{preset}.json")
            if sorted(remove_venues or []) != removed:
                raise CustomStrategyError("custom_market_confirmation_required", ", ".join(removed))
            # The named preset last: stopped half way, a retry still finds it on the old market and
            # moves the presets that have not followed yet.
            for name, follower in followers.items():
                write_json_atomic(configs / f"{name}.json", follower)
            if changed != value:
                write_json_atomic(path, changed)
            return {"applied": True, "plan": plan, "draft": self.draft_status(record)}

    @staticmethod
    def _draft_path(path: str) -> PurePosixPath:
        try:
            return package_path(path)
        except PackageFileError as error:
            raise CustomStrategyError(error.code, error.path) from error

    # -- commit ---------------------------------------------------------------------------

    def commit(self, custom_id: str, *, change_summary: str | None, parameters: Mapping[str, Any] | None,
               preset: str, check: PackageCheck, validate_parameters: ParameterCheck,
               inherit_configuration: ConfigurationInherit, idempotency_key: str | None) -> dict[str, Any]:
        """Save the draft (plus ``parameters`` for ``configs/<preset>.json``) as the next revision.

        Answers ``{"committed": True, "revision": {...}}``, ``{"committed": False,
        "unchanged": True}`` when nothing differs from the current revision, or
        ``{"committed": False, "problems": [...]}`` with where each problem is.
        """
        arguments = {"custom_id": custom_id, "change_summary": change_summary, "parameters": parameters, "preset": preset}
        with self.locked():
            replayed = self._replayed("commit", idempotency_key, arguments)
            if replayed is not None:
                return replayed
            record = self._load_for_write(custom_id)
            result = self._commit(record, change_summary=change_summary, parameters=dict(parameters or {}),
                                  preset=preset, check=check, validate_parameters=validate_parameters,
                                  inherit_configuration=inherit_configuration)
            if result.get("committed") or result.get("unchanged"):
                self._remember("commit", idempotency_key, arguments, result)
            return result

    def _commit(self, record: dict[str, Any], *, change_summary: str | None, parameters: dict[str, Any],
                preset: str, check: PackageCheck, validate_parameters: ParameterCheck,
                inherit_configuration: ConfigurationInherit) -> dict[str, Any]:
        custom_id = record["id"]
        current = int(record["current_revision"])
        number = max((item["revision"] for item in record["revisions"]), default=0) + 1
        if number > naming.MAX_REVISION:
            raise CustomStrategyError("custom_strategy_limit")
        name = naming.revision_directory(custom_id, number)
        self.strategies.mkdir(parents=True, exist_ok=True)
        staging = self.strategies / f".custom-staging-{custom_id}-{secrets.token_hex(4)}"
        draft = self.draft_directory(custom_id)
        try:
            try:
                copy_package(draft, staging)
            except PackageFileError as error:
                raise CustomStrategyError(error.code, error.path) from error
            problems: list[dict[str, Any]] = []
            missing = [name for name in REQUIRED_FILES if not (staging / name).is_file()]
            problems += [{"kind": "file_missing", "file": item, "message": f"{item} is required"} for item in missing]
            problems += revision_changes._json_problems(staging)
            if problems:
                return {"committed": False, "problems": problems[:MAX_PROBLEMS]}
            previous_directory = self.revision_directory(custom_id, current) if current else None
            previous_values = (revision_changes._preset_strategy(previous_directory, preset) if previous_directory is not None
                               else revision_changes._preset_strategy(strategy_directory(self.strategies, record["source"]["slug"]), preset))
            previous_files = (file_digests(previous_directory) if previous_directory is not None and previous_directory.is_dir()
                              else dict(record.get("fork_files") or {}))
            if parameters:
                problems += revision_changes._apply_parameters(staging, preset, parameters)
            problems += rewrite_package_imports(staging)
            if problems:
                return {"committed": False, "problems": problems[:MAX_PROBLEMS]}
            manifest = read_json_object(staging / "marketplace.json")
            manifest = custom_manifest(manifest)
            revision_changes._project_markets(manifest, staging)
            previous_markets = (revision_changes.preset_markets_signature(previous_directory) if previous_directory is not None
                                else record.get("fork_markets"))
            notices = revision_changes._market_requirements_notices(manifest, revision_changes.preset_markets_signature(staging) != previous_markets)
            write_json_atomic(staging / "marketplace.json", manifest)
            # The default preset and every preset this revision changes must run; a preset the
            # source already shipped broken stays as it was.
            presets = sorted({"default", preset} | {
                PurePosixPath(name).stem for name, digest in file_digests(staging).items()
                if name.startswith("configs/") and previous_files.get(name) != digest})
            digests = content_digests(staging)
            if current and digests["content_digest"] == _revision_entry(record, current)["content_digest"]:
                return {"committed": False, "unchanged": True, "revision": current}
            changes = {"parameters": revision_changes._parameter_changes(previous_values, revision_changes._preset_strategy(staging, preset)),
                       "files": revision_changes._changed_files(previous_files, staging)}
            summary = (change_summary or "").strip()[:revision_changes.MAX_CHANGE_SUMMARY] or revision_changes._summary_text(changes, current)
            slug, version = naming.revision_slug(custom_id, number), naming.revision_version(number)
            created_at = _now()
            write_json_atomic(staging / REVISION_RECORD, {
                "schema": REVISION_SCHEMA, "custom_id": custom_id, "revision": number, "slug": slug, "version": version,
                "source": record["source"], "root": {"slug": record["root"]["slug"], "version": record["root"]["version"]},
                "previous_revision": current or None, "created_at": created_at, "change_summary": summary,
                "changes": changes, **digests,
            })
            write_json_atomic(staging / ".marketplace.json", {"source": MARKER_SOURCE, "slug": slug, "version": version})
            package_digest = legacy_package_digest(staging)
            checked = check(staging, name, package_digest, presets)
            problems = list(checked.get("problems") or [])
            descriptor = checked.get("descriptor")
            if not problems and isinstance(descriptor, dict):
                problems += validate_parameters(staging, descriptor, presets)
            if problems or not isinstance(descriptor, dict):
                return {"committed": False, "problems": (problems or [{"kind": "load_error", "message": "the package could not be checked"}])[:MAX_PROBLEMS]}
            entry = {"revision": number, "slug": slug, "version": version, "created_at": created_at,
                     "change_summary": summary, "changes": changes, "package_digest": package_digest, **digests}
            record["revisions"].append({key: value for key, value in entry.items() if key != "changes"})
            record["current_revision"] = number
            record["updated_at"] = _now()
            payload = self._record_payload(record)
            target = self.strategies / name
            if target.exists():
                # Left by a commit that stopped before strategy.json named it; nothing uses it.
                shutil.rmtree(target)
            staging.replace(target)
            synced = self._copy_configurations(record, current, name, inherit_configuration)
            write_file_atomic(self.directory(custom_id) / "strategy.json", payload)
            replace_package_files(target, draft)
            return {"committed": True, "revision": entry, "notices": notices, "synced": synced}
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _copy_configurations(self, record: Mapping[str, Any], current: int, name: str,
                             inherit_configuration: ConfigurationInherit) -> list[dict[str, Any]]:
        """Inherit the settings of the previous revision (the first revision uses the source
        strategy) and sync the locked parameters to the new revision.

        Starting capital, order multiplier and maximum effective leverage are each stored twice, in
        the package parameters and in the execution configuration: when the new revision changes
        one of them, the inherited configurations switch to the new value (QA1023). Returns the
        changed items (configuration name, field, old value, new value)."""
        previous = naming.revision_directory(record["id"], current) if current else str(record.get("source_configurations") or "")
        source = self.configurations / previous
        target = self.configurations / name
        if source == target:
            raise ValueError("configuration inheritance requires a new revision")
        if target.is_symlink():
            raise ValueError("configuration directory cannot be a symlink")
        # The new revision is not in the revision list yet; on a retry, clear the unfinished
        # configuration copy left by the previous attempt.
        if target.exists():
            shutil.rmtree(target)
        if not previous or not source.is_dir() or source.is_symlink():
            return []
        target.mkdir(parents=True, mode=0o700)
        synced: list[dict[str, Any]] = []
        with FileLock(str(source / ".configurations.lock")):
            for path in source.glob("*.json"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(value, dict) and value.get("strategy") == previous:
                    changes: list[dict[str, Any]] = []
                    value = inherit_configuration(self.strategies / name, value, self.strategies / previous, changes)
                    value["strategy"] = name
                    write_file_atomic(target / path.name, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8"))
                    synced += [{"configuration": path.stem, **change} for change in changes]
        return synced

    # -- delete ---------------------------------------------------------------------------

    def delete(self, custom_id: str, *, instances: Callable[[str], list[dict[str, Any]]],
               lock: Callable[[str], Any],
               holdings: Callable[[str], list[dict[str, Any]]] = lambda name: []) -> dict[str, Any]:
        """Delete the custom strategy, its revisions, runs and panel settings; refused while
        any revision has a trading instance that is not stopped, or a stopped one that still
        holds positions or orders."""
        with self.locked():
            record = self._load_for_write(custom_id)
            names = [naming.revision_directory(custom_id, item["revision"]) for item in record["revisions"]]
            for name in names:
                if instances(name):
                    raise CustomStrategyError("custom_strategy_in_use", name)
            for name in names:
                if holdings(name):
                    raise CustomStrategyError("strategy_has_exposure", name)
            removing = self.root / f".deleting-{custom_id}"
            self.directory(custom_id).replace(removing)
            self._remove_revisions(custom_id, names, lock)
            shutil.rmtree(removing, ignore_errors=True)
            return {"custom_id": custom_id, "deleted": True, "revisions": len(names)}

    def _remove_revisions(self, custom_id: str, names: list[str], lock: Callable[[str], Any]) -> None:
        for name in names:
            with lock(name):
                shutil.rmtree(self.strategies / name, ignore_errors=True)
            shutil.rmtree(self.configurations / name, ignore_errors=True)

    def finish_deletions(self, lock: Callable[[str], Any]) -> None:
        """Complete deletions an earlier process stopped in the middle of."""
        if not self.root.is_dir():
            return
        for removing in self.root.glob(".deleting-*"):
            custom_id = removing.name.removeprefix(".deleting-")
            if not naming.valid_custom_id(custom_id) or (self.root / custom_id).exists():
                continue
            names = sorted(path.name for path in self.strategies.glob(f"{naming.DIRECTORY_PREFIX}{custom_id}_r*")
                           if naming.parse_revision_directory(path.name))
            self._remove_revisions(custom_id, names, lock)
            shutil.rmtree(removing, ignore_errors=True)


def _valid_record(record: Mapping[str, Any], custom_id: str) -> bool:
    revisions = record.get("revisions")
    root = record.get("root")
    return (
        record.get("schema") in {RECORD_SCHEMA, LEGACY_RECORD_SCHEMA} and record.get("id") == custom_id
        and naming.valid_label_record(record.get("label"))
        and isinstance(record.get("source"), dict) and isinstance(root, dict)
        and isinstance(root.get("slug"), str) and isinstance(root.get("names"), dict) and "en" in root["names"]
        and type(record.get("current_revision")) is int and isinstance(revisions, list)
        and all(isinstance(item, dict) and type(item.get("revision")) is int for item in revisions)
        and (record["current_revision"] == 0 or any(item["revision"] == record["current_revision"] for item in revisions))
    )


def submissions(record: Mapping[str, Any]) -> dict[int, str]:
    """When each revision of a record was uploaded for review: revision -> time the service received it."""
    known = {item["revision"] for item in record["revisions"]}
    entries = record.get("submissions")
    return {item["revision"]: item["submitted_at"] for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, dict) and type(item.get("revision")) is int and item["revision"] in known
            and isinstance(item.get("submitted_at"), str)}


def _revision_entry(record: Mapping[str, Any], revision: int) -> dict[str, Any]:
    return next(item for item in record["revisions"] if item["revision"] == revision)


def _import_notice(problem: dict[str, Any]) -> dict[str, Any]:
    return {**problem, "kind": "import_rewrite" if problem.get("kind") != "syntax_error" else "syntax_error"}
