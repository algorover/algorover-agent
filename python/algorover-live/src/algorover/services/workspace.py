"""Strategy details, presets, workspace configurations and configuration resolution.

Built from the strategy descriptor (schema from the inspection subprocess) and the
package's JSON files, so no strategy code runs here. The final check with the real
configuration class happens where the strategy runs: the trading engine's
``instance.prepare`` and the backtest task.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable, Mapping
from algorover_core.venue_catalog import CATALOG

from algorover_core.runtime_operations import OwnerFailure

from algorover.services._io import read_small_json
from algorover.services._validation import safe_config_name, safe_strategy_name
from algorover.services.install import InstallService
from algorover.inspection import Inspection
from algorover.strategies import preset_files


PERIOD_DAYS = {30, 90, 365}


class WorkspaceService:
    def __init__(self, install: InstallService, inspection: Inspection, capabilities: Mapping[str, bool], *,
                 detail_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                 config_owner: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self.install = install
        self.inspection = inspection
        self.capabilities = capabilities
        self._detail = detail_owner or self.strategy_detail
        self._config = config_owner or self.strategy_config

    # -- strategy detail and presets --------------------------------------------------

    def strategy_detail(self, arguments: dict[str, Any]) -> dict[str, Any]:
        name, strategies = self._installed(arguments.get("strategy"))
        descriptor = self.inspection.strategy(strategies, name)
        names = preset_files.preset_names(strategies, name)
        detail = {
            "name": descriptor["strategy"],
            "strategy_path": descriptor["strategy_path"],
            "config_path": descriptor["config_path"],
            "presets": names,
            "preset_venues": {preset: _venue_options(strategies, name, preset) for preset in names},
            "config_schema": descriptor["config_schema"],
        }
        return apply_discovered_preset_venues(detail, self._discovered(strategies, name))

    def strategy_config(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover_backtest_core.preset_schema import preset_venue_options
        from algorover.venues.derivation import resolve_preset

        name, strategies = self._installed(arguments.get("strategy"))
        try:
            preset, values = preset_files.load_preset(strategies, name, safe_config_name(str(arguments.get("name", ""))))
        except FileNotFoundError as error:
            raise OwnerFailure("preset_not_found") from error
        venue = str(arguments.get("venue", "")).strip().upper()
        options = preset_venue_options(values) if values else []
        return {
            "strategy": name,
            "name": preset,
            # Always report which venue the returned config describes, so the caller never
            # has to infer it from the config it just received.
            "venue": venue or (options[0] if options else None),
            "venues": options,
            "config": resolve_preset(values, venue) if values else values,
        }

    def _discovered(self, strategies: Any, name: str) -> dict[str, Any] | None:
        """Markets the package's requirements resolve to; ``None`` for non-Marketplace installs."""
        marker = read_small_json(strategies / name / ".marketplace.json")
        slug, version = marker.get("slug"), marker.get("version")
        if not isinstance(slug, str) or not isinstance(version, str):
            return None
        return self.discover_markets({"strategy_slug": slug, "strategy_version": version})

    def _installed(self, value: object) -> tuple[str, Any]:
        try:
            name = safe_strategy_name(str(value or ""))
        except ValueError as error:
            raise OwnerFailure("invalid_product_input") from error
        strategies = self.install.strategies_root()
        if not (strategies / name).is_dir():
            raise OwnerFailure("strategy_not_installed")
        return name, strategies

    # -- configuration resolution (backtests and trading deployments) ------------------

    def resolve_configuration(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover_core.contracts.canonical import sha256_digest
        from algorover_backtest_core.preset_schema import strategy_parameter_values
        from algorover_core.contracts.schema_validation import validate_instance
        from algorover.venues.parameter_definitions import (
            apply_parameter_definition_constraints,
            manifest_parameter_definitions,
        )
        from algorover.strategies.workspace import plan_for_backtest_venue
        from algorover.venues.preflight import RuntimePreflightError

        account_ref = arguments.get("account_ref")
        if account_ref is not None and account_ref != self.install.identity.current_account():
            raise OwnerFailure("account_mismatch")
        slug, version = str(arguments["strategy_slug"]), str(arguments["strategy_version"])
        internal = slug.replace("-", "_")
        package_digest = self.install.package_digest(slug, version)
        detail = self._detail({"strategy": internal})
        schema = detail.get("config_schema") if isinstance(detail, dict) else None
        if not isinstance(schema, dict):
            raise OwnerFailure("configuration_schema_unavailable")
        overrides = arguments["overrides"]
        # Strategy parameters are not overridden per run: a different parameter is a custom
        # strategy revision (custom_strategy.*), so what runs is always a saved package.
        if not isinstance(overrides, dict) or set(overrides) - {"venue", "period_days", "workspace"}:
            raise OwnerFailure("configuration_invalid")
        venue = str(overrides.get("venue", "")).strip().upper()
        needed = getattr(CATALOG.get(venue), "requires_capability", None)
        if needed and not self.capabilities.get(needed, False):
            raise OwnerFailure("capability_unavailable")
        workspace_plan = None
        workspace_value = overrides.get("workspace")
        preset_name = str(arguments["preset"])
        if workspace_value is not None:
            if not isinstance(workspace_value, dict) or set(workspace_value) != {
                    "configuration", "revision", "base_config_sha256", "workspace_digest", "period_days"}:
                raise OwnerFailure("configuration_invalid")
            projected = self.workspace_get({"strategy": internal, "configuration": str(workspace_value["configuration"]),
                                            "locale": "en", "period_days": workspace_value["period_days"]})
            active = projected["workspace"]["active_configuration"]
            if active["stale"]:
                raise OwnerFailure("workspace_identity_changed")
            if (active["revision"] != workspace_value["revision"]
                    or active["base_config_sha256"] != workspace_value["base_config_sha256"]
                    or projected["workspace_digest"] != workspace_value["workspace_digest"]):
                raise OwnerFailure("workspace_identity_changed")
            workspace_plan = projected["resolved_plan"]
            preset_name = str(workspace_plan["base_preset"])
            # The saved venue is where the configuration runs; a backtest may use another venue's
            # data (PRD 4.5). Everything else about the plan follows the saved configuration.
            try:
                workspace_plan = plan_for_backtest_venue(projected["workspace"], workspace_plan, venue or workspace_plan["venue"])
            except ValueError as error:
                raise OwnerFailure("configuration_invalid") from error
            venue = str(workspace_plan["venue"])
        config = self._config({"strategy": internal, "name": preset_name, "venue": venue})
        resolved = config.get("config") if isinstance(config, dict) else None
        if not isinstance(resolved, dict):
            raise OwnerFailure("configuration_invalid")
        strategy_values = resolved.get("strategy", resolved)
        if not isinstance(strategy_values, dict):
            raise OwnerFailure("configuration_invalid")
        strategy_values = strategy_parameter_values(dict(strategy_values), _schema_fields(schema))
        definitions = manifest_parameter_definitions(self.install.manifest(slug))
        try:
            apply_parameter_definition_constraints(strategy_values, definitions)
        except RuntimePreflightError as error:
            raise OwnerFailure(error.code) from error
        validate_instance(strategy_values, schema)
        resolved = {**resolved, "strategy": strategy_values}
        period_days = overrides.get("period_days")
        if period_days is not None and (type(period_days) is not int or period_days not in PERIOD_DAYS):
            raise OwnerFailure("configuration_invalid")
        contract_schema = {
            "schema": "algorover-live-configuration-v1",
            "strategy": schema,
            "execution_options": {
                "venue": {"type": "string", "maxLength": 64},
                "period_days": {"enum": [30, 90, 365]},
            },
        }
        selected_venue = venue or config.get("venue") or ""
        resolved_configuration = {
            "preset": preset_name,
            "venue": selected_venue,
            "period_days": workspace_plan["period_days"] if workspace_plan is not None else period_days,
            "configuration": resolved,
            "workspace_plan": workspace_plan,
            "parameter_definitions": definitions,
        }
        resolved_market = self.resolved_market(slug, str(selected_venue), resolved)
        if resolved_market is not None:
            resolved_configuration["resolved_market"] = resolved_market
        return {
            "strategy_slug": slug,
            "strategy_version": version,
            "package_digest": package_digest,
            "config_schema_digest": sha256_digest(contract_schema),
            "resolved_configuration": resolved_configuration,
        }

    def require_execution_identity(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Resolve again and refuse when the package or schema changed since the caller resolved."""
        resolved = self.resolve_configuration({key: arguments.get(key) for key in (
            "strategy_slug", "strategy_version", "preset", "overrides", "account_ref")})
        if (resolved["package_digest"] != arguments["package_digest"]
                or resolved["config_schema_digest"] != arguments["config_schema_digest"]):
            raise OwnerFailure("strategy_identity_changed")
        return resolved

    # -- workspace configurations ------------------------------------------------------

    def workspace_open(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.strategies.configuration_store import ConfigurationConflictError
        from algorover.strategies.workspace_files import StrategyNotInstalledError
        from algorover.strategies.workspace import open_strategy_workspace, WorkspaceDefaultsError

        self.install.identity.require_account()
        try:
            workspace = open_strategy_workspace(str(arguments["strategy"]), str(arguments["configuration"]),
                                                str(arguments.get("locale", "en")))
        except StrategyNotInstalledError as error:
            raise OwnerFailure("strategy_not_installed") from error
        except WorkspaceDefaultsError as error:
            raise OwnerFailure("workspace_defaults_invalid") from error
        except ConfigurationConflictError as error:
            raise OwnerFailure("workspace_identity_changed") from error
        except OSError as error:
            raise OwnerFailure("workspace_storage_error") from error
        return self._projection(workspace, period_days=arguments.get("period_days"))

    def workspace_get(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.strategies.workspace_files import StrategyNotInstalledError
        from algorover.strategies.workspace import strategy_workspace

        self.install.identity.require_account()
        try:
            workspace = strategy_workspace(str(arguments["strategy"]), str(arguments["configuration"]),
                                           str(arguments.get("locale", "en")))
        except StrategyNotInstalledError as error:
            # Not the catch-all ``invalid_product_input``: the caller can act on this one (install it, or read the catalog).
            raise OwnerFailure("strategy_not_installed") from error
        return self._projection(workspace, period_days=arguments.get("period_days"))

    def workspace_save(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.strategies.workspace_settings import SettingRejected
        from algorover.strategies.workspace import create_workspace_configuration, update_workspace_configuration

        self.install.identity.require_account()
        common = {
            "strategy": str(arguments["strategy"]),
            "name": str(arguments["configuration"]),
            "target_id": str(arguments["target_id"]),
            "settings": arguments["settings"],
            "locale": str(arguments.get("locale", "en")),
        }
        expected = arguments["expected_revision"]
        if expected is None and not isinstance(arguments.get("base_configuration"), str):
            raise OwnerFailure("configuration_invalid")
        try:
            if expected is None:
                workspace = create_workspace_configuration(**common, base_configuration=arguments["base_configuration"])
            else:
                workspace = update_workspace_configuration(**common, expected_revision=int(expected))
        except SettingRejected as error:
            # Same code as any other rejected input; the parameters let the page name the field and its limits.
            raise OwnerFailure("invalid_product_input", parameters=error.parameters()) from error
        return self._projection(workspace)

    def workspace_reset(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.strategies.workspace_files import StrategyNotInstalledError
        from algorover.strategies.workspace import reset_workspace_configuration

        self.install.identity.require_account()
        try:
            workspace = reset_workspace_configuration(str(arguments["strategy"]), str(arguments["configuration"]),
                                                      expected_revision=arguments["expected_revision"],
                                                      locale=str(arguments.get("locale", "en")))
        except StrategyNotInstalledError as error:
            raise OwnerFailure("strategy_not_installed") from error
        return self._projection(workspace)

    def _projection(self, workspace: dict[str, Any], *, period_days: int | None = None) -> dict[str, Any]:
        """Revision, digest and plan of the stored configuration; the ``workspace`` shown to the
        user has the package's discovered markets applied (the markets a run resolves to) and names
        the installed version (``strategy.version``, from the install marker; a local install
        without one is shown as stored), so a reader that asked for another version can tell."""
        projection = _workspace_projection(workspace, period_days=period_days)
        name = str(workspace.get("strategy", {}).get("name", ""))
        strategies = self.install.strategies_root()
        shown = apply_discovered_markets(workspace, self._discovered(strategies, name))
        version = read_small_json(strategies / name / ".marketplace.json").get("version")
        if isinstance(version, str):
            shown = {**shown, "strategy": {**shown.get("strategy", {}), "version": version}}
        projection["workspace"] = shown
        return projection

    # -- markets -----------------------------------------------------------------------

    def discover_markets(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.venues.preflight import RuntimePreflightError, discover_manifest_markets

        slug, version = str(arguments["strategy_slug"]), str(arguments["strategy_version"])
        self.install.package_digest(slug, version)
        available = arguments.get("available_venues")
        if available is None:
            from algorover_core.venue_catalog import catalog_venues

            available = catalog_venues("run")
        if not isinstance(available, list) or any(not isinstance(item, str) or not item.strip() for item in available):
            raise OwnerFailure("invalid_product_input")
        try:
            discovered = discover_manifest_markets(self.install.manifest(slug), available)
        except RuntimePreflightError as error:
            raise OwnerFailure(error.code) from error
        return {"strategy_slug": slug, "strategy_version": version, **discovered}

    def resolved_market(self, slug: str, venue: str, configuration: dict[str, Any]) -> dict[str, Any] | None:
        from algorover.venues.preflight import (
            RuntimePreflightError,
            apply_manifest_market_resolution,
            preset_markets_from_config,
        )

        try:
            return apply_manifest_market_resolution(self.install.manifest(slug), venue,
                                                    preset_markets_from_config(configuration))
        except RuntimePreflightError as error:
            raise OwnerFailure(error.code, parameters=error.parameters) from error


def _schema_fields(schema: Mapping[str, Any]) -> set[str]:
    """Field names of a NautilusTrader config schema (``{"$ref": "#/$defs/<Config>", "$defs": {...}}``)."""
    body: Any = schema
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        body = (schema.get("$defs") or {}).get(reference.removeprefix("#/$defs/"))
    properties = body.get("properties") if isinstance(body, dict) else None
    return set(properties) if isinstance(properties, dict) else set()


def _venue_options(strategies, name: str, preset: str) -> list[str]:
    """Never let one unreadable preset take down the whole detail response."""
    from algorover_backtest_core.preset_schema import preset_venue_options

    try:
        _, values = preset_files.load_preset(strategies, name, preset)
        return preset_venue_options(values)
    except (OSError, ValueError, TypeError):
        return []


def _workspace_projection(workspace: dict[str, Any], *, period_days: int | None = None) -> dict[str, Any]:
    from hashlib import sha256
    import json
    from algorover.strategies.workspace import resolved_workspace_plan

    if workspace["active_configuration"]["stale"]:
        return {
            "workspace": workspace, "resolved_plan": {},
            "workspace_revision": int(workspace["active_configuration"]["revision"]),
            "workspace_digest": sha256(json.dumps(workspace["active_configuration"], sort_keys=True,
                                                  allow_nan=False).encode("utf-8")).hexdigest(),
        }
    plan = resolved_workspace_plan(workspace, period_days=period_days)
    return {
        "workspace": workspace,
        "resolved_plan": plan,
        "workspace_revision": int(workspace["active_configuration"]["revision"]),
        "workspace_digest": str(plan["configuration_sha256"]),
    }


# -- discovered markets projected onto workspace and detail payloads ---------------------------

def apply_discovered_markets(workspace: dict[str, Any], discovered: Mapping[str, Any] | None) -> dict[str, Any]:
    venues = _discovered_venues(discovered)
    if not venues:
        return workspace
    resolved = _resolved_by_venue(discovered)
    active = workspace.get("active_configuration")
    if not isinstance(active, dict):
        return workspace
    package_targets = [
        target
        for target in active.get("targets") or []
        if isinstance(target, dict)
        and target.get("venue_model") == "single_venue"
        and isinstance(target.get("legs"), list)
        and len(target["legs"]) == 1
        and isinstance(target["legs"][0], dict)
    ]
    by_id = {str(target.get("id", "")).strip().upper(): target for target in package_targets}
    new_targets: list[dict[str, Any]] = []
    for venue in venues:
        source = by_id.get(venue)
        market = resolved.get(venue)
        if source is None or market is None:
            continue
        new_targets.append(_target_with_resolved_market(source, venue, market))
    if not new_targets:
        return workspace
    result = deepcopy(workspace)
    active = result["active_configuration"]
    selected_id = str(active.get("selected_target_id", "")).strip().upper()
    selected = next((target for target in new_targets if target["id"] == selected_id), new_targets[0])
    active["targets"] = new_targets
    active["selected_target_id"] = selected["id"]
    active["locked"] = {"legs": selected["legs"]}
    active["constraints"] = {leg["id"]: leg["constraints"] for leg in selected["legs"]}
    active["settings"] = _settings_for_selected(active.get("settings"), selected)
    strategy = result.get("strategy")
    if isinstance(strategy, dict):
        strategy["venue_model"] = "single_venue"
        strategy["venue_model_supported"] = True
    return result


def apply_discovered_preset_venues(detail: dict[str, Any], discovered: Mapping[str, Any] | None) -> dict[str, Any]:
    venues = _discovered_venues(discovered)
    if not venues:
        return detail
    presets = detail.get("presets")
    if not isinstance(presets, list) or not presets:
        return detail
    result = deepcopy(detail)
    result["preset_venues"] = {str(name): list(venues) for name in presets}
    return result


def _discovered_venues(discovered: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(discovered, Mapping):
        return []
    values = discovered.get("venues")
    if not isinstance(values, list):
        return []
    venues: list[str] = []
    for item in values:
        name = str(item).strip().upper()
        if name and name not in venues:
            venues.append(name)
    return venues


def _resolved_by_venue(discovered: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(discovered, Mapping):
        return result
    items = discovered.get("resolved_markets")
    if not isinstance(items, list):
        return result
    for item in items:
        if not isinstance(item, dict):
            continue
        venue = str(item.get("venue", "")).strip().upper()
        instrument_id = str(item.get("instrument_id", "")).strip()
        bar_type = str(item.get("bar_type", "")).strip()
        if venue and instrument_id and bar_type:
            result[venue] = item
    return result


def _target_with_resolved_market(source: Mapping[str, Any], venue: str, market: Mapping[str, Any]) -> dict[str, Any]:
    target = deepcopy(dict(source))
    leg = deepcopy(target["legs"][0])
    leg["id"] = venue
    leg["venue"] = venue
    leg["markets"] = [{
        "instrument_id": str(market["instrument_id"]),
        "bar_type": str(market["bar_type"]),
        "venue": venue,
        "data_type": str(market.get("data_type", "bars")),
    }]
    target["id"] = venue
    target["label"] = venue
    target["venue_model"] = "single_venue"
    target["legs"] = [leg]
    return target


def _settings_for_selected(settings: Any, selected: Mapping[str, Any]) -> dict[str, Any]:
    leg_ids = {leg["id"] for leg in selected["legs"]}
    if (
        isinstance(settings, dict)
        and all(
            isinstance(settings.get(field), dict) and set(settings[field]) == leg_ids
            for field in ("starting_balances", "leverages", "maker_fee_bps", "taker_fee_bps")
        )
    ):
        return dict(settings)
    rebuilt = {
        "starting_balances": {leg["id"]: leg["defaults"].get("starting_balance") for leg in selected["legs"]},
        "leverages": {leg["id"]: leg["defaults"].get("leverage") for leg in selected["legs"]},
        "maker_fee_bps": {leg["id"]: leg["defaults"].get("maker_fee_bps") for leg in selected["legs"]},
        "taker_fee_bps": {leg["id"]: leg["defaults"].get("taker_fee_bps") for leg in selected["legs"]},
    }
    if isinstance(settings, dict):
        for field in ("order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage"):
            if field in settings:
                rebuilt[field] = settings[field]
    return rebuilt
