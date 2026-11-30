"""Pure Strategy Workspace v1 projection and five-field validation."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from typing import Any
from algorover_core.venue_catalog import CATALOG
from algorover.strategies.configuration_store import create_configuration
from algorover.strategies.configuration_store import configuration_snapshot
from algorover.strategies.configuration_store import decode_configuration
from algorover.strategies.configuration_store import delete_configuration
from algorover.strategies.configuration_store import load_configuration
from algorover.strategies.configuration_store import update_configuration
from algorover.strategies.configuration_store import replace_incompatible_configuration
from algorover.strategies.configuration_store import validate_configuration_name
from algorover.strategies import workspace_files
from algorover.strategies import workspace_settings


WORKSPACE_SCHEMA_VERSION = 2


class WorkspaceDefaultsError(ValueError):
    """The package default cannot safely replace an incompatible configuration."""


def strategy_workspace(strategy: str, configuration: str = "default", locale: str = "en") -> dict[str, Any]:
    workspace_files._strategy_directory(strategy)
    return _workspace_from_configuration(strategy, configuration, locale, load_configuration(strategy, configuration))


def inherit_workspace_configuration(
    directory: Path,
    stored: dict[str, Any],
    previous_directory: Path | None = None,
    synced: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A saved configuration of the previous package, rebased on the package in ``directory``.

    Locked fields always follow the new package. The three sizing fields the package and the
    configuration both hold (``PACKAGE_SIZING_FIELDS``) follow the new package only when it
    changed them against ``previous_directory``'s preset; otherwise the configuration's own
    values stay. Each field moved that way is appended to ``synced`` (field, previous, current).
    """
    base_preset = stored.get("base_preset")
    if not isinstance(base_preset, str) or not isinstance(stored.get("settings"), dict):
        return stored
    path = workspace_files._preset_path(directory, base_preset)
    if not path.is_file():
        return stored
    preset = workspace_files._read_json(path)
    sizing = workspace_settings._managed_sizing_contract(preset)
    targets = workspace_settings._targets(
        preset,
        workspace_settings._maximum_supported_leverage(workspace_files._manifest(directory)) if sizing else 125.0,
        workspace_settings._configured_order_leverage(preset, sizing),
        workspace_settings._configured_order_capital(preset, sizing),
    )
    target = next((item for item in targets if item["id"] == stored["target_id"]), None)
    if target is None:
        return stored
    settings = workspace_settings._settings_with_fee_defaults(stored["settings"], target, sizing)
    if sizing is not None:
        for field in workspace_settings.LOCKED_SIZING_FIELDS:
            settings[field] = sizing["defaults"][field]
        for change in _package_sizing_changes(preset, previous_directory, base_preset):
            workspace_settings._apply_package_sizing(settings, target, change)
            if synced is not None:
                synced.append(change)
    # Incompatible venue settings keep the source values; the workspace warns on read and blocks
    # execution.
    if any(settings["leverages"].get(leg["id"]) not in leg["constraints"]["leverage_options"]
           for leg in target["legs"]):
        return {**stored, "settings": settings}
    validated = workspace_settings.validate_settings(settings, target, sizing)
    return {**stored, "settings": validated, "base_config_sha256": sha256(path.read_bytes()).hexdigest()}


def _package_sizing_changes(preset: dict[str, Any], previous_directory: Path | None, base_preset: str) -> list[dict[str, Any]]:
    """The sizing fields the new package's preset changed against the previous package's."""
    if previous_directory is None:
        return []
    try:
        previous_path = workspace_files._preset_path(previous_directory, base_preset)
        previous = workspace_files._read_json(previous_path) if previous_path.is_file() else None
    except (OSError, ValueError, workspace_files.WorkspacePathError):
        return []
    if not isinstance(previous, dict):
        return []
    from algorover_backtest_core.preset_schema import preset_strategy_values

    try:
        before, after = preset_strategy_values(previous), preset_strategy_values(preset)
    except TypeError:
        return []
    changes = []
    for field in workspace_settings.PACKAGE_SIZING_FIELDS:
        current, earlier = workspace_settings._sizing_value(after, field), workspace_settings._sizing_value(before, field)
        if not workspace_settings._is_number(current) or not workspace_settings._is_number(earlier) or float(current) == float(earlier):
            continue
        changes.append({"field": field, "previous": float(earlier), "current": float(current)})
    return changes


def _workspace_from_configuration(
    strategy: str, configuration: str, locale: str, stored: dict[str, Any] | None,
) -> dict[str, Any]:
    directory = workspace_files._strategy_directory(strategy)
    manifest = workspace_files._manifest(directory)
    conflicts = []
    base_preset = str(stored.get("base_preset")) if stored else validate_configuration_name(configuration)
    preset_path = workspace_files._preset_path(directory, base_preset)
    if stored and not preset_path.is_file():
        conflicts.append({"field": "base_preset", "previous": base_preset, "current": "default"})
        base_preset = "default"
        preset_path = workspace_files._preset_path(directory, base_preset)
    preset_bytes = preset_path.read_bytes()
    if len(preset_bytes) > workspace_files._MAX_JSON_BYTES:
        raise ValueError("preset is too large")
    preset = json.loads(preset_bytes)
    if not isinstance(preset, dict):
        raise ValueError("preset must contain a JSON object")
    digest = sha256(preset_bytes).hexdigest()
    maximum_leverage = workspace_settings._maximum_supported_leverage(manifest)
    sizing = workspace_settings._managed_sizing_contract(preset)
    targets = workspace_settings._targets(
        preset,
        maximum_leverage if sizing is not None else 125.0,
        workspace_settings._configured_order_leverage(preset, sizing),
        workspace_settings._configured_order_capital(preset, sizing),
    )
    if not targets:
        raise ValueError("preset has no execution target")
    selected_id = str(stored.get("target_id")) if stored else targets[0]["id"]
    selected = next((target for target in targets if target["id"] == selected_id), None)
    if selected is None:
        selected = targets[0]
        conflicts.append({"field": "target_id", "previous": selected_id, "current": selected["id"]})
    if stored and not conflicts:
        workspace_settings.validate_settings(stored["settings"], selected, sizing, enforce_target_capabilities=False, enforce_locked=False)
        for leg in selected["legs"]:
            leverage = workspace_settings._number(stored["settings"]["leverages"].get(leg["id"]), "leverages", 0.0, 125.0)
            if leverage == 0.0:
                raise ValueError("leverages must be greater than 0")
            options = leg["constraints"]["leverage_options"]
            if sizing is None and leverage not in options:
                options.append(leverage)
                options.sort()
    settings = (
        workspace_settings.validate_settings(
            workspace_settings._settings_with_fee_defaults(stored["settings"], selected, sizing),
            selected,
            sizing,
            enforce_target_capabilities=False,
            enforce_locked=False,
        )
        if stored and not conflicts
        else workspace_settings._default_settings(selected, sizing)
    )
    if stored and not conflicts and sizing is not None:
        for field in workspace_settings.LOCKED_SIZING_FIELDS:
            current = sizing["defaults"][field]
            if settings[field] != current:
                conflicts.append({"field": field, "previous": settings[field], "current": current})
                settings[field] = current
        for leg in selected["legs"]:
            previous = settings["leverages"][leg["id"]]
            if previous not in leg["constraints"]["leverage_options"]:
                current = leg["defaults"]["leverage"]
                conflicts.append({"field": f"leverages.{leg['id']}", "previous": previous, "current": current})
                settings["leverages"][leg["id"]] = current
    translations = manifest.get("translations") if isinstance(manifest.get("translations"), dict) else {}
    translated = translations.get(locale) if locale != "en" and isinstance(translations.get(locale), dict) else {}
    display_name = translated.get("name") if isinstance(translated.get("name"), str) else manifest.get("name")
    if strategy.startswith("custom_"):
        from algorover.custom_strategies.display_names import revision_display_name

        display_name = revision_display_name(directory.parent.parent, strategy, locale) or display_name
    from algorover.custom_strategies.display_names import strategy_display_names
    source = "package" if not stored and configuration == "default" else "legacy" if not stored else "user_override" if workspace_files._preset_path(directory, configuration).exists() else "user_created"
    from algorover.venues.parameter_definitions import manifest_parameter_definitions
    from algorover_backtest_core.preset_schema import preset_strategy_values
    return {
        "schema_version": WORKSPACE_SCHEMA_VERSION if sizing is not None else 1,
        "strategy": {
            "name": strategy,
            "display_name": display_name if isinstance(display_name, str) and display_name else strategy,
            # Every language's name: a chat card picks its own, whatever locale the read asked for.
            "display_names": strategy_display_names(directory.parent, strategy),
            "venue_model": selected["venue_model"],
            "venue_model_supported": selected["venue_model"] == "single_venue" and len(selected["legs"]) == 1,
        },
        "configurations": workspace_files._configuration_names(directory, strategy),
        "active_configuration": {
            "name": configuration,
            "source": source,
            "revision": int(stored["revision"]) if stored else 0,
            "stale": bool(conflicts),
            "conflicts": conflicts,
            "stored_base_config_sha256": stored["base_config_sha256"] if stored else None,
            "base_preset": base_preset,
            "base_config_sha256": digest,
            "selected_target_id": selected["id"],
            "targets": targets,
            "settings": settings,
            "constraints": {leg["id"]: leg["constraints"] for leg in selected["legs"]},
            "locked": {"legs": selected["legs"]},
            "sizing": sizing,
        },
        "parameter_definitions": manifest_parameter_definitions(manifest),
        "strategy_parameters": dict(preset_strategy_values(preset)),
        "capabilities": {
            "period_days": list(workspace_settings.SUPPORTED_PERIOD_DAYS),
            "multi_venue_execution": False,
        },
    }


def open_strategy_workspace(strategy: str, configuration: str = "default", locale: str = "en") -> dict[str, Any]:
    """Repair only the selected saved configuration, never a package preset.

    The install lock pins the package while the snapshot is resolved. The store's
    byte comparison prevents a concurrent save from being overwritten by repair.
    Read-only callers keep using strategy_workspace and never enter this path.
    """
    from algorover.packages.lock import strategy_operation_lock

    workspace_files._strategy_directory(strategy)
    validate_configuration_name(configuration)
    with strategy_operation_lock(strategy):
        original = configuration_snapshot(strategy, configuration)
        if original is None:
            try:
                current = _workspace_from_configuration(strategy, configuration, locale, None)
                resolved_workspace_plan(current)
                return current
            except workspace_files.WorkspacePathError:
                raise
            except (ValueError, FileNotFoundError) as error:
                raise WorkspaceDefaultsError("package configuration is invalid") from error
        try:
            record = decode_configuration(original, strategy=strategy, name=configuration)
            current = _workspace_from_configuration(strategy, configuration, locale, record)
            if not current["active_configuration"]["stale"]:
                resolved_workspace_plan(current)
        except workspace_files.WorkspacePathError:
            raise
        except (ValueError, FileNotFoundError):
            # Only the saved overlay is recoverable. Validate the independent
            # package default before any backup or persistent change.
            try:
                defaults = _workspace_from_configuration(strategy, "default", locale, None)
                plan = resolved_workspace_plan(defaults)
            except workspace_files.WorkspacePathError:
                raise
            except (ValueError, FileNotFoundError) as error:
                raise WorkspaceDefaultsError("package default configuration is invalid") from error
            replacement = replace_incompatible_configuration(strategy, configuration, {
                "base_preset": "default", "base_config_sha256": plan["base_config_sha256"],
                "target_id": plan["target_id"], "settings": plan["settings"],
            }, expected=original)
            current = _workspace_from_configuration(strategy, configuration, locale, replacement)
            current["configuration_recovered"] = True
        else:
            current["configuration_recovered"] = False
        return current


def resolved_workspace_plan(workspace: dict[str, Any], *, period_days: int | None = None) -> dict[str, Any]:
    workspace_settings.ensure_single_venue_workspace(workspace)
    active = workspace["active_configuration"]
    if active["stale"]:
        raise ValueError("configuration is stale; synchronize it before execution")
    if period_days is not None and period_days not in workspace_settings.SUPPORTED_PERIOD_DAYS:
        raise ValueError("period_days must be 30, 90, or 365")
    target = next(item for item in active["targets"] if item["id"] == active["selected_target_id"])
    leg = target["legs"][0]
    settings = workspace_settings.validate_settings(active["settings"], target, active.get("sizing"))
    plan = {
        "schema_version": int(workspace.get("schema_version", 1)),
        "strategy": workspace["strategy"]["name"],
        "configuration": active["name"],
        "configuration_revision": active["revision"],
        "base_preset": active["base_preset"],
        "base_config_sha256": active["base_config_sha256"],
        "venue_model": "single_venue",
        "target_id": target["id"],
        "venue": leg["venue"],
        "settings": settings,
        "period_days": period_days,
    }
    plan["configuration_sha256"] = sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"),
    ).hexdigest()
    return plan


def plan_for_backtest_venue(workspace: dict[str, Any], plan: dict[str, Any], venue: str) -> dict[str, Any]:
    """The plan of a backtest on ``venue`` while the saved configuration keeps its own run venue.

    Capital, leverage and order sizing carry over; fees are that venue's own, because
    the user chose them for the run venue's fee schedule. The saved configuration is not
    touched, and its revision and digest stay on the plan so the run is attributed to it.
    """
    selected = venue.strip().upper()
    if selected == plan["venue"]:
        return plan
    active = workspace["active_configuration"]
    target = next((item for item in active["targets"] if item["id"] == selected), None)
    if target is None or target["venue_model"] != "single_venue":
        raise ValueError(f"backtest venue is unavailable: {selected}")
    leg = target["legs"][0]
    old_leg = plan["venue"]
    settings = dict(plan["settings"])
    settings["starting_balances"] = {leg["id"]: plan["settings"]["starting_balances"][old_leg]}
    settings["leverages"] = {leg["id"]: plan["settings"]["leverages"][old_leg]}
    # No fee overlay: the backtest uses that venue's own fee schedule, not the fees saved for the run venue.
    # A venue with fixed backtest fees uses the catalog's defaults; it cannot inherit the original
    # venue's fees.
    fixed_fees = getattr(CATALOG.get(selected), "fixed_backtest_fees", False)
    for field in ("maker_fee_bps", "taker_fee_bps"):
        settings[field] = {leg["id"]: leg["defaults"][field] if fixed_fees else None}
    # A backtest does not trade on the venue, so its leverage list need not offer this leverage.
    settings = workspace_settings.validate_settings(settings, target, active.get("sizing"), enforce_target_capabilities=False)
    return {**plan, "venue": selected, "target_id": target["id"], "settings": settings, "run_venue": old_leg}


def _validated_configuration_values(
    workspace: dict[str, Any],
    *,
    target_id: str,
    settings: Any,
) -> dict[str, Any]:
    workspace_settings.ensure_single_venue_workspace(workspace)
    active = workspace["active_configuration"]
    target = next((item for item in active["targets"] if item["id"] == target_id), None)
    if target is None:
        raise ValueError(f"configuration target is unavailable: {target_id}")
    if target["venue_model"] != "single_venue" or len(target["legs"]) != 1:
        raise workspace_settings.UnsupportedVenueModelError("MULTI_VENUE_NOT_SUPPORTED: Live Strategy Workspace v1 supports one venue")
    sizing = active.get("sizing")
    validated_settings = workspace_settings.validate_settings(
        workspace_settings._settings_with_fee_defaults(settings, target, sizing),
        target,
        sizing,
        enforce_target_capabilities=True,
    )
    return {
        "base_preset": active["base_preset"],
        "base_config_sha256": active["base_config_sha256"],
        "target_id": target_id,
        "settings": validated_settings,
    }


def create_workspace_configuration(
    strategy: str,
    name: str,
    *,
    base_configuration: str,
    target_id: str,
    settings: Any,
    locale: str = "en",
) -> dict[str, Any]:
    base = strategy_workspace(strategy, base_configuration, locale)
    values = _validated_configuration_values(base, target_id=target_id, settings=settings)
    create_configuration(strategy, name, values)
    return strategy_workspace(strategy, name, locale)


def update_workspace_configuration(
    strategy: str,
    name: str,
    *,
    expected_revision: int,
    target_id: str,
    settings: Any,
    locale: str = "en",
) -> dict[str, Any]:
    from algorover.packages.lock import strategy_operation_lock
    from algorover.strategies.configuration_store import ConfigurationConflictError

    with strategy_operation_lock(strategy):
        original = configuration_snapshot(strategy, name)
        stored = decode_configuration(original, strategy=strategy, name=name) if original is not None else None
        current = _workspace_from_configuration(strategy, name, locale, stored)
        if current["active_configuration"]["revision"] < 1:
            raise FileNotFoundError(name)
        values = _validated_configuration_values(current, target_id=target_id, settings=settings)
        if current["active_configuration"]["stale"]:
            if current["active_configuration"]["revision"] != expected_revision:
                raise ConfigurationConflictError("configuration changed before synchronization")
            assert original is not None
            replace_incompatible_configuration(strategy, name, values, expected=original)
        else:
            update_configuration(strategy, name, values, expected_revision=expected_revision)
        return strategy_workspace(strategy, name, locale)


def reset_workspace_configuration(
    strategy: str,
    name: str,
    *,
    expected_revision: int | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    current = load_configuration(strategy, name)
    if current is None:
        raise FileNotFoundError(name)
    base_preset = str(current["base_preset"])
    delete_configuration(strategy, name, expected_revision=expected_revision)
    fallback = name if workspace_files._preset_path(workspace_files._strategy_directory(strategy), name).is_file() else base_preset
    return strategy_workspace(strategy, fallback, locale)
