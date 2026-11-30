"""``custom_strategy.*``: the user's own local copies of installed strategies (ADR 0016).

Every operation reads and writes this account's files and nothing is sent to the Marketplace,
except ``submit``, which uploads one saved revision to the strategy submissions service for
manual review. A committed revision is an ordinary installed package, so backtests and
deployments use the existing operations with its slug and version.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from algorover_core.runtime_operations import OwnerFailure, OwnerResult

from algorover import __version__
from algorover.custom_strategies import naming
from algorover.custom_strategies.package import PackageFileError
from algorover.custom_strategies.store import CustomStrategyError, CustomStrategyStore, submissions
from algorover.identity.errors import AuthError
from algorover.services._io import read_small_json
from algorover.services._validation import safe_config_name
from algorover.services.install import InstallService, strategy_content
from algorover.inspection import Inspection


_LOCALES = set(naming.SUPPORTED_LOCALES)
_RUN_FIELDS = ("run_id", "status", "mode", "period", "metrics", "configuration", "markets", "venues", "package_digest")


class CustomStrategyService:
    def __init__(self, install: InstallService, inspection: Inspection) -> None:
        self.install = install
        self.inspection = inspection

    # -- reads ------------------------------------------------------------------------------

    def list(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        locale = _locale(arguments)
        with store.locked():
            store.finish_deletions(_strategy_lock)
        records, unreadable = store.records()
        usage = _instances()
        items = [self._summary(store, record, locale, usage) for record in records]
        items.sort(key=lambda item: item["updated_at"], reverse=True)
        return {"custom_strategies": items, "instances_known": usage is not None,
                "diagnostics": unreadable}

    def get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        locale = _locale(arguments)
        record = _call(store.load, str(arguments["custom_id"]))
        usage = _instances()
        detail = self._summary(store, record, locale, usage)
        current = int(record["current_revision"])
        submitted = submissions(record)
        revisions = []
        for entry in sorted(record["revisions"], key=lambda item: item["revision"], reverse=True):
            directory = store.revision_directory(record["id"], entry["revision"])
            revisions.append({
                **{key: entry[key] for key in ("revision", "slug", "version", "created_at", "change_summary")},
                "submitted_at": submitted.get(entry["revision"]),
                "changes": _call(store.revision_changes, record["id"], entry),
                "strategy": directory.name,
                "current": entry["revision"] == current,
                "installed": directory.is_dir(),
                "backtests": _runs(directory, entry.get("package_digest")),
                "instances": None if usage is None else usage.get(directory.name, []),
            })
        detail["revisions"] = revisions
        detail["parameters"], detail["market"] = _parameters(store, record, detail["draft"]["state"])
        return {"custom_strategy": detail}

    def draft_read(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        custom_id = str(arguments["custom_id"])
        path = arguments.get("path")
        if path is None:
            return _call(store.draft_files, custom_id)
        return _call(store.draft_read, custom_id, str(path))

    # -- writes -----------------------------------------------------------------------------

    def create(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        label = arguments.get("label")
        created = _call(store.create, source_slug=str(arguments["source_slug"]),
                        source_version=str(arguments["source_version"]),
                        label=label if isinstance(label, str) else None,
                        idempotency_key=str(arguments["idempotency_key"]))
        record = _call(store.load, created["custom_id"])
        return {"custom_strategy": self._summary(store, record, _locale(arguments), {}),
                "label_adjusted": created["label_adjusted"], "notices": created["notices"]}

    def draft_write(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        content = arguments.get("content")
        if content is not None and not isinstance(content, str):
            raise OwnerFailure("invalid_product_input")
        expected = arguments.get("expected_sha256")
        return _call(store.draft_write, str(arguments["custom_id"]), str(arguments["path"]), content,
                     expected_sha256=expected if isinstance(expected, str) else None)

    def draft_reset(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        revision = arguments.get("revision")
        return _call(store.draft_reset, str(arguments["custom_id"]), revision if type(revision) is int else None)

    def draft_market(self, arguments: dict[str, Any]) -> OwnerResult:
        store = self._store()
        try:
            preset = safe_config_name(str(arguments.get("preset") or "default"))
        except ValueError as error:
            raise OwnerFailure("invalid_product_input") from error
        remove = arguments.get("remove_venues")
        expected = arguments.get("expected_sha256")
        apply = arguments.get("apply") is True
        # One market: symbol and timeframe. A basket: replacements per symbol, symbols to add and to remove.
        replacements = arguments.get("replacements")
        resize = {name: arguments.get(name) for name in ("add_symbols", "remove_symbols")}
        if any(value is not None and (not isinstance(value, list) or not all(isinstance(item, str) for item in value)
                                      or len(set(value)) != len(value)) for value in resize.values()):
            raise OwnerFailure("invalid_product_input")
        basket = replacements is not None or any(resize.values())
        if replacements is not None:
            if (not isinstance(replacements, list)
                    or any(not isinstance(item, dict) or not isinstance(item.get("from"), str) or not isinstance(item.get("to"), str)
                           for item in replacements)
                    or len({item["from"] for item in replacements}) != len(replacements)):
                raise OwnerFailure("invalid_product_input")
            replacements = {item["from"]: item["to"] for item in replacements}
        if basket and not (replacements or any(resize.values())):
            raise OwnerFailure("invalid_product_input")
        if not basket and (not isinstance(arguments.get("symbol"), str) or not isinstance(arguments.get("timeframe"), str)):
            raise OwnerFailure("invalid_product_input")
        result = _call(store.draft_market, str(arguments["custom_id"]), preset=preset,
                       symbol=None if basket else str(arguments["symbol"]),
                       timeframe=None if basket else str(arguments["timeframe"]), apply=apply,
                       remove_venues=[str(item) for item in remove] if isinstance(remove, list) else None,
                       expected_sha256=expected if isinstance(expected, str) else None,
                       replacements=replacements if basket else None,
                       add_symbols=resize["add_symbols"] or None, remove_symbols=resize["remove_symbols"] or None)
        return OwnerResult.applied(result) if apply else OwnerResult.read(result)

    def commit(self, arguments: dict[str, Any]) -> OwnerResult:
        store = self._store()
        parameters = arguments.get("parameters")
        if parameters is not None and not isinstance(parameters, dict):
            raise OwnerFailure("invalid_product_input")
        summary = arguments.get("change_summary")
        try:
            preset = safe_config_name(str(arguments.get("preset") or "default"))
        except ValueError as error:
            raise OwnerFailure("invalid_product_input") from error
        from algorover.strategies.workspace import inherit_workspace_configuration

        result = _call(store.commit, str(arguments["custom_id"]),
                       change_summary=summary if isinstance(summary, str) else None,
                       parameters=parameters, preset=preset, check=self.inspection.check_package,
                       validate_parameters=validate_parameter_types,
                       inherit_configuration=inherit_workspace_configuration,
                       idempotency_key=str(arguments["idempotency_key"]))
        if result.get("committed"):
            record = _call(store.load, str(arguments["custom_id"]))
            result = {**result, "custom_strategy": self._summary(store, record, _locale(arguments), _instances())}
            return OwnerResult.applied(result)
        return OwnerResult.read(result)

    def update(self, arguments: dict[str, Any]) -> dict[str, Any]:
        store = self._store()
        label = arguments.get("label")
        updated = _call(store.update_label, str(arguments["custom_id"]), label if isinstance(label, str) else None)
        record = _call(store.load, updated["custom_id"])
        return {"custom_strategy": self._summary(store, record, _locale(arguments), _instances()),
                "label_adjusted": updated["label_adjusted"]}

    def submit(self, arguments: dict[str, Any]) -> OwnerResult:
        """Upload one saved revision (default: the current one) to the strategy submissions service.

        The form (title, summary, introduction, contact, optional note) goes with it, with the
        language the user wrote it in; the service translates the listing text into the others. The user is
        only told that it was submitted, and the revision is marked as submitted on this machine;
        a refused package or form comes back as ``rejection`` for the page to show. Retrying with
        the same bytes is safe: the service recognizes the same user's identical package, answers
        ``duplicate`` and keeps the form text of this request.
        """
        from algorover.custom_strategies import submission
        from algorover.identity import facade as auth
        from algorover.identity import session as identity_session

        store = self._store()
        record = _call(store.load, str(arguments["custom_id"]))
        number = arguments.get("revision")
        number = number if type(number) is int else int(record["current_revision"])
        directory = store.revision_directory(record["id"], number) if number else None
        if not any(item["revision"] == number for item in record["revisions"]) or directory is None or not directory.is_dir():
            raise OwnerFailure("custom_revision_not_found")
        try:
            origin = submission.submissions_origin()
        except submission.SubmissionUnconfigured as error:
            raise OwnerFailure("custom_submission_unconfigured") from error
        try:
            archive, digest = submission.build_archive(directory)
        except PackageFileError as error:
            raise OwnerFailure(error.code) from error
        description = arguments.get("description")
        meta = {
            "strategy_name": str(arguments["strategy_name"]).strip(),
            "summary": str(arguments["summary"]).strip(),
            "introduction": str(arguments["introduction"]).strip(),
            "contact": str(arguments["contact"]).strip(),
            "language": str(arguments["language"]),
            "description": description.strip() if isinstance(description, str) else "",
            "custom_id": record["id"],
            "local_revision": number,
            "source": {"type": "fork", "slug": record["root"]["slug"], "version": record["root"]["version"]},
            "client_version": __version__,
            "content_digest": digest,
        }

        def request(_path: str, *, token: str, timeout: int, **_: Any) -> tuple[dict[str, Any], dict[str, str]]:
            return submission.upload(origin, archive, meta, token=token, timeout=timeout), {}

        try:
            answer, _ = identity_session.authenticated_request(
                "/v1/submissions", method="POST", payload=None, idempotency_key=str(arguments["idempotency_key"]),
                timeout=submission.TIMEOUT_SECONDS, access_token=auth.access_token,
                refresh_access_token=auth.refresh_access_token, request=request)
        except AuthError as error:
            raise OwnerFailure("auth_required") from error
        except submission.SubmissionFailure as error:
            if error.rejected is not None:
                return OwnerResult.read({"submitted": False, "rejection": error.rejected})
            if error.status == 403:
                raise OwnerFailure("custom_submission_forbidden") from error
            if error.status == 429:
                raise OwnerFailure("rate_limited", retry_safe=True) from error
            if error.status >= 500 and error.code not in {"response_invalid", "response_too_large"}:
                raise OwnerFailure("service_unavailable", retry_safe=True) from error
            raise OwnerFailure("service_unavailable", effect="unknown") from error
        except OSError as error:
            # No answer (refused, reset, timeout): the package may or may not have arrived.
            raise OwnerFailure("service_unavailable", effect="unknown") from error
        received_at = str(answer.get("received_at") or "")[:64]
        # The upload is done; if this local note cannot be written, submitting again is a duplicate and writes it.
        _call(store.mark_submitted, record["id"], number, received_at or None)
        return OwnerResult.applied({"submitted": True, "duplicate": answer.get("duplicate") is True,
                                    "received_at": received_at})

    def delete(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.trading_usage import StrategyUsageUnknown, strategy_holdings, strategy_instances

        store = self._store()
        try:
            return _call(store.delete, str(arguments["custom_id"]), instances=strategy_instances, lock=_strategy_lock,
                         holdings=strategy_holdings)
        except StrategyUsageUnknown as error:
            raise OwnerFailure("trading_service_unavailable", retry_safe=True) from error

    # -- projection -------------------------------------------------------------------------

    def _store(self) -> CustomStrategyStore:
        account = self.install.identity.require_account()
        return CustomStrategyStore(self.install.strategies_root().parent, owner_id=account)

    @staticmethod
    def _summary(store: CustomStrategyStore, record: Mapping[str, Any], locale: str,
                 usage: Mapping[str, list[dict[str, Any]]] | None) -> dict[str, Any]:
        current = int(record["current_revision"])
        entry = next((item for item in record["revisions"] if item["revision"] == current), None)
        names = record["root"]["names"]
        current_view = None
        latest = None
        # What the strategy is about (summary, markets) from its current revision, else the draft.
        package = (store.revision_directory(record["id"], current) if current else store.draft_directory(record["id"]))
        try:
            content = strategy_content(package, record["id"], locale)
        except (OSError, ValueError):
            content = {}
        instances = []
        if entry is not None:
            directory = store.revision_directory(record["id"], current)
            current_view = {key: entry[key] for key in ("revision", "slug", "version", "created_at", "change_summary")}
            current_view["strategy"] = directory.name
            runs = _runs(directory, entry.get("package_digest"), limit=1)
            latest = runs[0] if runs else None
        if usage:
            for item in record["revisions"]:
                instances += usage.get(naming.revision_directory(record["id"], item["revision"]), [])
        submitted = submissions(record)
        return {
            "custom_id": record["id"],
            "label": record["label"],
            "label_text": naming.label_text(record["label"], locale),
            "base_name": naming.base_name(names, locale),
            "display_name": naming.display_name(names, record["label"], locale),
            "source": record["source"],
            "root": {"slug": record["root"]["slug"], "version": record["root"]["version"]},
            "summary": content.get("summary"),
            "assets": content.get("assets") or [],
            "risk_profile": content.get("risk_profile"),
            "current_revision": current,
            "current": current_view,
            "revision_count": len(record["revisions"]),
            # The newest revision uploaded for review from this machine, or null.
            "submitted": ({"revision": max(submitted), "submitted_at": submitted[max(submitted)]} if submitted else None),
            "draft": store.draft_status(record),
            "latest_backtest": latest,
            "instances": {"known": usage is not None,
                          "running": sum(1 for item in instances if item["actual"] != "stopped"),
                          "items": instances},
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
        }


# -- helpers --------------------------------------------------------------------------------

def _call(function: Any, *arguments: Any, **keywords: Any) -> Any:
    try:
        return function(*arguments, **keywords)
    except CustomStrategyError as error:
        raise OwnerFailure(error.code) from error


def _locale(arguments: Mapping[str, Any]) -> str:
    locale = str(arguments.get("locale") or "en")
    return locale if locale in _LOCALES else "en"


def _strategy_lock(name: str) -> Any:
    from algorover.packages.lock import strategy_operation_lock

    return strategy_operation_lock(name)


def _instances() -> dict[str, list[dict[str, Any]]] | None:
    """Trading instances of the signed-in account by strategy directory; ``None`` when the
    trading service cannot be asked."""
    from algorover.trading_usage import StrategyUsageUnknown, account_trading_snapshots

    found: dict[str, list[dict[str, Any]]] = {}
    try:
        snapshots = account_trading_snapshots()
    except (StrategyUsageUnknown, OSError):
        return None
    for engine, snapshot in snapshots:
        if snapshot is None:
            if engine.get("process") not in {None, "stopped", "absent"}:
                return None
            continue
        for instance in snapshot.get("instances", []):
            try:
                slug = str(instance["strategy"]["slug"])
                if not naming.is_custom_identifier(slug):
                    continue
                found.setdefault(slug.replace("-", "_"), []).append({
                    "instance_id": instance["instance_id"], "venue": engine.get("venue"), "mode": engine.get("mode"),
                    "desired": instance["desired"]["state"], "actual": instance["actual"]["state"],
                })
            except (KeyError, TypeError):
                continue
    return found


def _runs(directory: Path, package_digest: str | None, *, limit: int = 50) -> list[dict[str, Any]]:
    """The backtests of one revision, newest first; ``package_changed`` marks a run whose
    package was not the committed one (the revision's files were edited by hand)."""
    runs = directory / "runs"
    if not runs.is_dir():
        return []
    from algorover.platform.runs import run_status

    result = []
    for path in sorted((item for item in runs.iterdir() if item.is_dir()), key=lambda item: item.name, reverse=True):
        try:
            record = read_small_json(path / "run.json", maximum=4 * 1024 * 1024)
        except (OSError, ValueError):
            continue
        if not record or record.get("mode") not in {None, "backtest"}:
            continue
        record["run_id"] = path.name
        record["status"] = run_status(record)
        item = {key: record.get(key) for key in _RUN_FIELDS}
        item["package_changed"] = bool(record.get("package_digest")) and record.get("package_digest") != package_digest
        result.append(item)
        if len(result) >= limit:
            break
    return result


def _parameters(store: CustomStrategyStore, record: Mapping[str, Any],
                draft_state: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The strategy parameters of the draft's default preset with their declared types and
    descriptions, and what that preset trades (``markets.market_choice``). The draft is what the
    next revision saves; it equals the current revision until something is changed."""
    from algorover.custom_strategies.markets import market_choice

    directory = store.draft_directory(record["id"])
    try:
        preset = read_small_json(directory / "configs" / "default.json")
        manifest = read_small_json(directory / "marketplace.json")
    except (OSError, ValueError):
        # A file being edited by hand: the parameters show again once it is valid JSON.
        preset, manifest = {}, {}
    values = preset.get("strategy") if isinstance(preset.get("strategy"), dict) else {}
    definitions = {str(item.get("name")): item for item in manifest.get("parameter_definitions") or []
                   if isinstance(item, dict) and isinstance(item.get("name"), str)}
    configured = _configured_sizing(store, record)
    items = []
    for name, value in values.items():
        definition = definitions.get(name, {})
        item = {
            "name": name, "value": value,
            "value_type": _value_type(definition.get("value_type"), value),
            "unit": definition.get("unit"), "role": definition.get("role"),
            "description": definition.get("description"),
        }
        if name in configured:
            # What a backtest or deployment of the current revision actually uses (the saved execution
            # configuration wins for these fields); shown only when it differs from the parameter.
            differing = [entry for entry in configured[name] if not _same_number(entry["value"], value)]
            if differing:
                item["effective"] = differing
        items.append(item)
    market = {"preset": "default", **market_choice(preset)} if preset else {
        "preset": "default", "retargetable": False, "reason": "preset_invalid", "message": "configs/default.json is not readable"}
    return {"preset": "default", "source": "revision" if draft_state == "clean" else "draft",
            "items": items}, market


def _configured_sizing(store: CustomStrategyStore, record: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Per package sizing field, the value each saved execution configuration of the current
    revision holds (``default`` first): initial_capital from starting_balances, leverage from
    leverages (the order multiplier), max_equivalent_leverage as is."""
    current = int(record["current_revision"])
    if not current:
        return {}
    name = naming.revision_directory(record["id"], current)
    directory = store.configurations / name
    if not directory.is_dir() or directory.is_symlink():
        return {}
    found: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob("*.json"), key=lambda item: (item.stem != "default", item.stem)):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            stored = read_small_json(path)
        except (OSError, ValueError):
            continue
        settings = stored.get("settings") if isinstance(stored, dict) and stored.get("strategy") == name else None
        if not isinstance(settings, dict):
            continue
        target = str(stored.get("target_id") or "")
        for field, value in (("initial_capital", _leg_value(settings.get("starting_balances"), target)),
                             ("leverage", _leg_value(settings.get("leverages"), target)),
                             ("max_equivalent_leverage", settings.get("max_equivalent_leverage"))):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                found.setdefault(field, []).append({"configuration": path.stem, "value": value})
    return found


def _leg_value(values: Any, target: str) -> Any:
    if not isinstance(values, dict) or not values:
        return None
    return values.get(target) if target in values else next(iter(values.values()))


def _same_number(left: Any, right: Any) -> bool:
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return left == right


def _value_type(declared: Any, value: Any) -> str:
    """The declared type of a preset value, or the value's own JSON type when the declaration
    contradicts it -- published packages exist whose manifests call booleans and strings "number"."""
    actual = _json_type(value)
    if declared == actual or (declared == "number" and actual == "integer") or (declared and actual == "null"):
        return str(declared)
    return actual


def _json_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object" if isinstance(value, dict) else "null"


def validate_parameter_types(directory: Path, descriptor: Mapping[str, Any], presets: list[str]) -> list[dict[str, Any]]:
    """Check ``presets`` and each of their venues against the strategy's configuration schema,
    field by field -- the same check ``strategy.configuration.resolve`` makes before each run."""
    import json

    from algorover_backtest_core.preset_schema import (
        preset_strategy_values, preset_venue_options, resolve_preset, strategy_parameter_values,
    )
    from algorover_core.contracts.errors import ContractError
    from algorover_core.contracts.schema_validation import validate_instance

    schema = descriptor.get("config_schema")
    if not isinstance(schema, dict):
        return [{"kind": "schema_error", "message": "the configuration schema is unavailable"}]
    # NautilusTrader schemas are ``{"$ref": "#/$defs/<Config>", "$defs": {...}}``.
    body = schema
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        body = (schema.get("$defs") or {}).get(reference.removeprefix("#/$defs/"))
        if not isinstance(body, dict):
            return [{"kind": "schema_error", "message": "the configuration schema is unreadable"}]
    properties = body.get("properties") if isinstance(body.get("properties"), dict) else {}
    required = set(body.get("required") or [])
    problems: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted((directory / "configs").glob("*.json")):
        if path.stem not in presets:
            continue
        try:
            preset = json.loads(path.read_text(encoding="utf-8"))
            options = preset_venue_options(preset) or [None]
        except (OSError, ValueError, TypeError):
            continue
        for venue in options:
            try:
                values = strategy_parameter_values(preset_strategy_values(resolve_preset(preset, venue)), properties)
            except (ValueError, TypeError):
                continue
            where = {"preset": path.stem, "venue": venue}
            for name in sorted(required - set(values)):
                if ("missing", name) not in seen:
                    seen.add(("missing", name))
                    problems.append({"kind": "parameter_missing", **where, "path": f"strategy.{name}",
                                     "message": f"the strategy configuration requires {name!r}"})
            for name, value in values.items():
                field = properties.get(name)
                if field is None:
                    if body.get("additionalProperties") is False and ("unknown", name) not in seen:
                        seen.add(("unknown", name))
                        problems.append({"kind": "parameter_unknown", **where, "path": f"strategy.{name}",
                                         "message": f"the strategy configuration has no field {name!r}"})
                    continue
                try:
                    validate_instance(value, field, f"strategy.{name}", _root=schema)
                except ContractError as error:
                    if ("type", name) not in seen:
                        seen.add(("type", name))
                        problems.append({"kind": "parameter_type", **where, "path": f"strategy.{name}",
                                         "message": str(error)[:300]})
    return problems[:50]
