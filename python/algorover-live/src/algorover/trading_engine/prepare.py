"""``instance.prepare``: turn a resolved configuration into a frozen instance spec.

The Host's workspace service resolves what the user selected (preset, workspace plan,
pinned market) into ``resolved_configuration``; the engine validates it against the
installed package with the real configuration classes and freezes the result. The run
record is built by ``application.cli.build_trading_record`` (one implementation for
everything that turns a preset into a trading record).
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

from algorover_core.trading.protocol import ProtocolError
from algorover_core.venue_catalog import shown_on_dashboard

from algorover.venues.account_environment import load_venue_environment
from algorover.packages.installed import PackageError, access_slug, installed_manifest, installed_package_digest
from algorover_core.trading.accounts import LIVE

RESUME_VALUES = ("auto", "stateful", "none")
OPENING_REQUIRES_VALUES = ("own_market", "all_markets")

_loaded_lock = Lock()
_loaded_digests: dict[str, str] = {}


def refresh_strategy_modules(name: str, digest: str) -> None:
    """Drop cached modules of ``strategies.<name>`` when a different package is installed.

    Strategy modules are cached in ``sys.modules`` for the life of the engine process;
    after an upgrade the next prepare or node build must import the new code.
    """
    with _loaded_lock:
        if _loaded_digests.get(name) not in (None, digest):
            prefix = f"strategies.{name}"
            for module in [key for key in sys.modules if key == prefix or key.startswith(prefix + ".")]:
                del sys.modules[module]
        _loaded_digests[name] = digest


def live_capabilities(manifest: dict[str, Any]) -> dict[str, Any]:
    """Strategy contract declarations (docs/architecture/design/17 section 1)."""
    declared = manifest.get("live_capabilities")
    if declared is None:
        declared = {}
    if not isinstance(declared, dict):
        raise ProtocolError("strategy_contract_unsupported", "live_capabilities must be an object")
    resume = declared.get("resume", "auto")
    if resume not in RESUME_VALUES:
        raise ProtocolError("strategy_contract_unsupported", f"unknown resume declaration {resume!r}")
    adopt = declared.get("adopt_external_position", False)
    if not isinstance(adopt, bool):
        raise ProtocolError("strategy_contract_unsupported", "adopt_external_position must be a boolean")
    if declared.get("exec_algorithms"):
        raise ProtocolError("strategy_contract_unsupported", "execution algorithms are not supported")
    contract = {"resume": resume, "adopt_external_position": adopt}
    multi_market = multi_market_declaration(declared)
    if multi_market is not None:
        contract["multi_market"] = multi_market
    return contract


def multi_market_declaration(declared: dict[str, Any]) -> dict[str, Any] | None:
    value = declared.get("multi_market")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ProtocolError("strategy_contract_unsupported", "multi_market must be an object")
    unknown = sorted(set(value) - {"signal_instrument_parameters", "opening_requires"})
    if unknown:
        # A newer declaration this Runtime does not enforce must not run as if it were enforced.
        raise ProtocolError("strategy_contract_unsupported", f"unknown multi_market declaration {unknown[0]!r}")
    names = value.get("signal_instrument_parameters", [])
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names) or len(set(names)) != len(names):
        raise ProtocolError("strategy_contract_unsupported", "signal_instrument_parameters must be a list of parameter names")
    requires = value.get("opening_requires", "own_market")
    if requires not in OPENING_REQUIRES_VALUES:
        raise ProtocolError("strategy_contract_unsupported", f"unknown opening_requires declaration {requires!r}")
    return {"signal_instrument_parameters": list(names), "opening_requires": requires}


def resolve_multi_market(declaration: dict[str, Any] | None, parameters: dict[str, Any],
                         instruments: list[str]) -> dict[str, Any] | None:
    """The declaration for this configuration: which of the instance's instruments are signal-only.

    Every named parameter must exist and name instruments of the run, and at least one instrument
    must remain to trade: a declaration that does not fit the configuration is refused, never ignored.
    """
    if declaration is None:
        return None
    signal: set[str] = set()
    for name in declaration["signal_instrument_parameters"]:
        value = parameters.get(name)
        values = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else None
        if not values or not all(isinstance(item, str) for item in values):
            raise ProtocolError("strategy_contract_unsupported",
                                f"signal instrument parameter {name!r} names no instrument", {"parameter": name})
        outside = sorted(set(values) - set(instruments))
        if outside:
            raise ProtocolError("strategy_contract_unsupported",
                                f"signal instrument {outside[0]} is not a market of this configuration",
                                {"parameter": name, "instrument_id": outside[0]})
        signal.update(values)
    if signal and not set(instruments) - signal:
        raise ProtocolError("strategy_contract_unsupported", "every market is declared signal-only; none is left to trade")
    return {"signal_instruments": sorted(signal), "opening_requires": declaration["opening_requires"]}


def _overrides(strategy_cls: type, name: str) -> bool:
    from nautilus_trader.trading.strategy import Strategy

    own = inspect.getattr_static(strategy_cls, name, None)
    return own is not None and own is not inspect.getattr_static(Strategy, name, None)


def trading_arguments(mode: str, venue: str, slug: str, configuration: dict[str, Any]) -> argparse.Namespace:
    """The namespace ``build_trading_record`` expects, from a resolved configuration."""
    from algorover.venues.preflight import RuntimePreflightError, pinned_market_cli_args

    values: dict[str, Any] = {
        "strategy": slug.replace("-", "_"), "preset": str(configuration["preset"]), "venue": venue,
        "instrument_id": None, "bar_type": None, "dry_run": False, "confirm_live": mode == LIVE,
        "workspace_configuration": None, "workspace_revision": None, "workspace_digest": None,
        "starting_balance": None, "leverage": None, "order_fraction": None, "max_total_exposure_fraction": None,
        "max_equivalent_leverage": None, "maker_fee_bps": None, "taker_fee_bps": None,
    }
    try:
        pinned = pinned_market_cli_args(configuration)
    except RuntimePreflightError as error:
        raise ProtocolError("configuration_invalid", str(error)) from error
    if pinned:
        values["instrument_id"], values["bar_type"] = pinned[1], pinned[3]
    plan = configuration.get("workspace_plan")
    if plan is not None:
        settings = plan["settings"]
        leg = next(iter(settings["starting_balances"]))
        values.update(
            workspace_configuration=str(plan["configuration"]),
            workspace_revision=int(plan["configuration_revision"]),
            workspace_digest=str(plan["configuration_sha256"]),
            starting_balance=float(settings["starting_balances"][leg]),
            leverage=float(settings["leverages"][leg]),
        )
        for key in ("order_fraction", "max_total_exposure_fraction", "max_equivalent_leverage"):
            if settings.get(key) is not None:
                values[key] = float(settings[key])
        for key in ("maker_fee_bps", "taker_fee_bps"):
            if settings[key][leg] is not None:
                values[key] = float(settings[key][leg])
    return argparse.Namespace(**values)


class EnginePreparer:
    """Validates ``instance.prepare`` arguments for one trading account."""

    def __init__(self, *, venue: str, mode: str,
                 listing_refresh: Callable[[str, str, Path], None] | None = None,
                 position_mode_reader: Callable[[str, str, dict[str, Any]], Any] | None = None,
                 credential_checker: Callable[[str, str], dict[str, Any] | None] | None = None) -> None:
        self.venue = venue.upper()
        self.mode = mode
        self._listing_refresh = listing_refresh
        self._position_mode_reader = position_mode_reader
        self._credential_checker = credential_checker

    def _credential_preflight(self) -> None:
        """Refuse a saved key the credential check says cannot trade here (``credential_check_failed``)."""
        from algorover.trading_engine import credential_preflight

        check = (self._credential_checker or credential_preflight.credential_check)(self.venue, self.mode)
        if check is not None:
            credential_preflight.refuse_if_failed(self.venue, self.mode, check)

    def _refresh_listing(self, venue: str, mode: str, path: Path) -> None:
        if self._listing_refresh is not None:
            return self._listing_refresh(venue, mode, path)
        from algorover.platform.paths import state_root
        from algorover.inspection import Inspection

        Inspection(state_root(), "prepare").refresh_listing(venue, mode, path)

    def _account_position_mode(self, record: dict[str, Any]) -> Any:
        from algorover.venues.position_mode import (
            PositionModeUnread, read_account_position_mode, required_position_mode,
        )

        reader = self._position_mode_reader or read_account_position_mode
        try:
            reading = reader(self.venue, self.mode, record["venues"][0])
        except PositionModeUnread as error:
            raise ProtocolError(
                error.code,
                "the account position mode could not be read",
                {"venue": self.venue, "mode": self.mode, "detail": str(error)},
            ) from error
        required = required_position_mode(str(record["venues"][0].get("oms_type") or ""))
        if required is not None and reading.mode is not None and reading.mode != required:
            raise ProtocolError(
                "position_mode_mismatch",
                "the account position mode does not match the strategy",
                {"venue": self.venue, "mode": self.mode, "required": required, "actual": reading.mode},
            )
        return reading

    def installed_digest(self, strategy_slug: str, strategy_version: str) -> str | None:
        from algorover.packages.root import strategies_root

        try:
            return installed_package_digest(strategies_root(), strategy_slug, strategy_version)
        except (PackageError, OSError, ValueError):
            return None

    def access_slug(self, strategy_slug: str) -> str:
        """The strategy whose entitlement governs running ``strategy_slug`` (a custom copy's source strategy)."""
        from algorover.packages.root import strategies_root

        try:
            return access_slug(strategies_root(), strategy_slug)
        except (PackageError, OSError) as error:
            raise ProtocolError("entitlement_required", "the strategy does not name its source strategy") from error

    def prepare_strategy_modules(self, spec: dict[str, Any]) -> None:
        """Import the installed package the instance was deployed with (node build)."""
        from algorover.packages.root import strategies_root

        parent = str(strategies_root().parent)
        if parent in sys.path:
            sys.path.remove(parent)
        sys.path.insert(0, parent)
        refresh_strategy_modules(spec["strategy_slug"].replace("-", "_"), spec["package_digest"])

    def prepare(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from algorover.venues.environment import credential_requirements
        from algorover.venues.adapters import resolve_adapter
        from algorover.packages.root import strategies_root

        slug = _text(arguments, "strategy_slug")
        version = _text(arguments, "strategy_version")
        configuration = arguments.get("resolved_configuration")
        if not isinstance(configuration, dict) or not configuration.get("preset"):
            raise ProtocolError("arguments_invalid", "resolved_configuration is required")
        if str(configuration.get("venue") or self.venue).upper() != self.venue:
            raise ProtocolError("arguments_invalid", "the configuration selects another venue")
        # Only new runs come through here (``task/arguments.py``); a run already bound to a withheld
        # exchange is resumed and stopped from its record, never prepared again.
        if not shown_on_dashboard(self.venue):
            raise ProtocolError("configuration_invalid", f"venue {self.venue} is no longer offered for trading",
                                {"venue": self.venue})
        # Check that the venue offers this environment and the local Runtime has the capability before asking for account credentials.
        from algorover.venues.capabilities import registered_gaps
        closed = registered_gaps(self.venue, self.mode)
        if closed:
            raise ProtocolError("venue_capability_insufficient", "; ".join(hit.message for hit in closed),
                                {**closed[0].parameters, "mode": self.mode})
        strategies = strategies_root()
        try:
            digest = installed_package_digest(strategies, slug, version)
        except PackageError as error:
            code = "strategy_not_installed" if error.code == "strategy_not_installed" else "strategy_package_changed"
            raise ProtocolError(code, error.code) from error
        if digest != arguments.get("package_digest"):
            raise ProtocolError("strategy_package_changed", "", {"installed": digest,
                                                                  "requested": arguments.get("package_digest")})
        try:
            manifest = installed_manifest(strategies, slug)
        except (OSError, ValueError) as error:  # JSONDecodeError is a ValueError (P35)
            raise ProtocolError("configuration_invalid", f"marketplace.json cannot be read: {type(error).__name__}") from error
        contract = live_capabilities(manifest)
        refresh_strategy_modules(slug.replace("-", "_"), digest)
        load_venue_environment(self.venue, self.mode)
        missing = [item["environment_variable"] for item in credential_requirements(resolve_adapter(self.venue), self.mode)
                   if item["required"] and not item["configured"]]
        if missing:
            raise ProtocolError("credentials_missing", "", {"venue": self.venue, "mode": self.mode, "missing": missing})
        self._credential_preflight()
        try:
            strategy, record = build_trading_record(
                trading_arguments(self.mode, self.venue, slug, configuration), self.mode)
        except ProtocolError:
            raise
        except (ValueError, TypeError, KeyError, FileNotFoundError, ImportError) as error:
            raise ProtocolError("configuration_invalid", str(error)[:500]) from error
        venues = [str(item.get("adapter", "")).upper() for item in record.get("venues", [])]
        if venues != [self.venue]:
            raise ProtocolError("strategy_contract_unsupported", "an instance trades exactly one venue",
                                {"venues": venues})
        if contract["resume"] == "stateful" and not (_overrides(strategy.strategy_cls, "on_save")
                                                     and _overrides(strategy.strategy_cls, "on_load")):
            raise ProtocolError("strategy_contract_unsupported", "resume: stateful requires on_save and on_load")
        instruments = sorted({str(market["instrument_id"]) for market in record.get("markets", [])})
        if not instruments:
            raise ProtocolError("configuration_invalid", "the configuration selects no instrument")
        venue_record = record["venues"][0]
        parameters = record["strategy"]["parameters"]
        multi_market = resolve_multi_market(contract.get("multi_market"), parameters, instruments)
        check_venue_support(self.venue, self.mode, record, manifest)
        account_position_mode = self._account_position_mode(record)
        # After the check, which judges the bars the strategy asked for: a venue that streams no candles
        # gets them aggregated by the node, so the frozen record names the INTERNAL bar types it will see.
        from algorover.venues.capabilities import apply_live_bar_source
        apply_live_bar_source(self.venue, record)
        from algorover.platform.paths import state_root
        from algorover.venues.listing import confirm_instruments_listed
        confirm_instruments_listed(self.venue, self.mode, instruments, root=state_root(), refresh=self._refresh_listing)
        from algorover.trading_engine.starting_capital import STARTING_CAPITAL_POLICY
        plan = execution_plan(self.venue, self.mode, record, contract, STARTING_CAPITAL_POLICY,
                              account_position_mode=account_position_mode)
        saved = record.get("configuration")
        spec = {
            "strategy_slug": slug,
            "strategy_version": version,
            "package_digest": digest,
            "config_schema_digest": arguments.get("config_schema_digest"),
            "mode": self.mode,
            "venue": self.venue,
            "strategy_class": strategy.strategy_cls.__name__,
            "instruments": instruments,
            "resume": contract["resume"],
            "adopt_external_position": contract["adopt_external_position"],
            "record": record,
            "starting_capital_policy": STARTING_CAPITAL_POLICY,
            "plan": plan,
            "resolved_configuration": configuration,
            "summary": {
                "strategy": slug, "version": version, "display_name": _display_name(strategies, slug, version, manifest),
                "display_names": _display_names(strategies, slug, version),
                # preset is the package preset the record was built from; configuration is the saved workspace
                # configuration the user selected (none when the start runs the preset itself).
                "preset": configuration["preset"],
                "configuration": {"name": saved["name"], "revision": saved["revision"]} if saved else None,
                "venue": self.venue, "mode": self.mode, "instruments": instruments,
                "bar_types": [str(m.get("bar_type")) for m in record.get("markets", []) if m.get("bar_type")],
                "leverage": parameters.get("leverage", venue_record.get("default_leverage")),
                "order_multiplier": parameters.get("leverage"),
                "max_total_exposure_fraction": parameters.get("max_total_exposure_fraction"),
                "resume": contract["resume"],
            },
        }
        if multi_market is not None:
            # Frozen with the instance: the gateway, the stop operations and the views read it from the spec.
            # Absent for a package without the declaration, so those specs (and their digests) are unchanged.
            spec["multi_market"] = multi_market
            spec["plan"]["multi_market"] = multi_market
            spec["summary"]["signal_instruments"] = multi_market["signal_instruments"]
            spec["summary"]["opening_requires"] = multi_market["opening_requires"]
        return spec


def check_venue_support(venue: str, mode: str, record: dict[str, Any], manifest: dict[str, Any] | None = None) -> None:
    """Refuse what the venue is known not to do (17 section 6)."""
    from algorover.venues.capabilities import (
        combined_order_requirements,
        manifest_required_order_types,
        manifest_session_dependent,
        manifest_shorting_required,
        session_hours_block,
        venue_gaps,
    )
    from algorover_core.venue_catalog import declared_trading_hours

    block = session_hours_block(declared_trading_hours(venue), manifest_session_dependent(manifest))
    if block is not None:
        raise ProtocolError(
            "venue_capability_insufficient",
            "this venue declares trading hours that do not match the strategy's US cash session",
            {"venue": venue.upper(), "mode": mode, "capability": block["code"], **block["parameters"]},
        )
    source = record.get("execution_requirements") if isinstance(record.get("execution_requirements"), dict) else None
    order_types, operations, time_in_forces = combined_order_requirements(
        manifest_required_order_types(manifest), source)
    hits = venue_gaps(
        venue, mode, record, required_order_types=order_types, required_operations=operations,
        required_time_in_forces=time_in_forces, shorting_required=manifest_shorting_required(manifest),
    )
    if hits:
        raise ProtocolError(
            "venue_capability_insufficient",
            "; ".join(hit.message for hit in hits),
            {**hits[0].parameters, "mode": mode},
        )


def execution_plan(venue: str, mode: str, record: dict[str, Any], contract: dict[str, Any],
                   starting_capital_policy: str, account_position_mode: Any = None) -> dict[str, Any]:
    """What the instance will actually run with at the venue (17 section 6)."""
    from algorover.venues.capabilities import capabilities, leverage_control, run_account_type, venue_trading

    from algorover.venues.node_blueprint import instrument_leverage

    venue_record = record["venues"][0]
    parameters = record["strategy"]["parameters"]
    account_type = run_account_type(venue, str(venue_record.get("account_type") or ""))
    trading = venue_trading(venue)
    control = leverage_control(venue, account_type)
    if account_type == "CASH":
        # A cash spot account cannot borrow: leverage is 1x whatever the venue table or the preset says
        # (Upbit, Bithumb; broker presets run on the adapter's MARGIN account through run_account_type).
        control = "cash"
    bars: dict[str, list[str]] = {}
    for market in record.get("markets", []):
        if market.get("bar_type"):
            bars.setdefault(str(market["instrument_id"]), []).append(str(market["bar_type"]))
    instruments = []
    for instrument_id in sorted({str(market["instrument_id"]) for market in record.get("markets", [])}):
        leverage = 1.0 if control == "cash" else instrument_leverage(venue_record, instrument_id)
        instruments.append({"instrument_id": instrument_id, "bar_types": sorted(bars.get(instrument_id, [])),
                            "leverage": float(leverage) if leverage is not None else None,
                            "leverage_control": control})
    notices = []
    if control == "venue_account":
        notices.append({"code": "leverage_venue_account", "parameters": {"venue": venue}})
    elif control == "set_unverified":
        notices.append({"code": "leverage_unverified", "parameters": {"venue": venue}})
    elif control == "cash":
        # V4.1 UP-04: the strategy's order multiplier still scales its order size on a cash account,
        # so say what it does there instead of implying leverage the account does not have.
        multiplier = parameters.get("leverage")
        if isinstance(multiplier, (int, float)) and not isinstance(multiplier, bool) and multiplier > 1:
            notices.append({"code": "cash_account_order_multiplier",
                            "parameters": {"venue": venue, "multiplier": float(multiplier)}})
    from algorover.venues.position_mode import required_position_mode

    required_mode = required_position_mode(str(venue_record.get("oms_type") or "")) or "one_way"
    known = account_position_mode is not None and account_position_mode.source in {"account", "fixed"}
    if trading.position_mode == "unverified" and not known:
        notices.append({"code": "position_mode_unverified", "parameters": {"venue": venue}})
    if capabilities(venue).order_lookup == "unverified":
        notices.append({"code": "order_lookup_unverified", "parameters": {"venue": venue}})
    return {
        "venue": venue, "mode": mode, "account_type": account_type,
        "oms_type": str(venue_record.get("oms_type") or "") or None,
        "position_mode_required": required_mode,
        "account_position_mode": None if account_position_mode is None else account_position_mode.mode,
        "instruments": instruments,
        "starting_capital_policy": starting_capital_policy,
        "resume": contract["resume"],
        "adopt_external_position": contract["adopt_external_position"],
        "max_total_exposure_fraction": parameters.get("max_total_exposure_fraction"),
        "order_fraction": parameters.get("order_fraction"),
        "max_equivalent_leverage": parameters.get("max_equivalent_leverage"),
        "notices": notices,
    }


def build_trading_record(args: argparse.Namespace, mode: str) -> tuple[Any, dict[str, Any]]:
    """Resolve strategy, preset, venue and workspace into one trading record.

    Moved from the retired CLI trading command; ``args`` carries the selection
    (``trading_arguments``). Returns (strategy descriptor, record).
    """
    from algorover.strategies.discovery import resolve_strategy
    from algorover.strategies.presets import (
        load_preset, preset_strategy_values, public_adapter_options, resolve_preset, resolve_strategy_parameters,
        venue_options,
    )
    from algorover.strategies.run_record import (
        require_pinned_market_arguments, run_markets, run_venues, workspace_preset, workspace_snapshot,
    )
    from algorover.venues.environment import apply_strategy_venue_constraints

    strategy = resolve_strategy(args.strategy)
    preset_name, preset = load_preset(strategy, args.preset)
    # A venue must be declared or derivable from the preset.  ``resolve_preset``
    # materializes the variant for the trading record; do not reduce this check
    # to the benchmark venue, or multi-venue presets become usable for backtests
    # but impossible to trade.
    if args.venue is not None:
        requested = str(args.venue).strip().upper()
        available = venue_options(preset)
        if requested not in available:
            raise ValueError(
                f"Preset does not support venue {requested} for trading; available: {', '.join(available)}",
            )
    # Reduce the selected venue variant to an ordinary single-venue record;
    # the selection check still guards presets without variants.
    preset = resolve_preset(preset, args.venue)
    preset = workspace_preset(preset, args)
    resolved = resolve_strategy_parameters(strategy, preset_strategy_values(preset))
    markets = run_markets(preset)
    venues = run_venues(preset)
    record = {
        "mode": mode,
        "strategy": {
            "name": strategy.name,
            "strategy_path": strategy.strategy_path,
            "config_path": strategy.config_path,
            "preset": preset_name,
            "parameters": resolved,
        },
        "markets": [market.__dict__ for market in markets],
        "venues": [
            {
                "adapter": venue.adapter.name,
                "adapter_options": public_adapter_options(venue.adapter_options),
                "starting_balance": venue.starting_balance,
                "base_currency": venue.base_currency,
                "account_type": venue.account_type,
                "oms_type": venue.oms_type,
                "maker_fee_bps": venue.maker_fee_bps,
                "taker_fee_bps": venue.taker_fee_bps,
                "default_leverage": venue.default_leverage,
                "leverages": venue.leverages,
                "allow_cash_borrowing": venue.allow_cash_borrowing,
                "liquidation_enabled": venue.liquidation_enabled,
                "liquidation_trigger_ratio": venue.liquidation_trigger_ratio,
                "liquidation_cancel_open_orders": venue.liquidation_cancel_open_orders,
            }
            for venue in venues
        ],
        "metrics": {},
    }
    snapshot = workspace_snapshot(args)
    if snapshot is not None:
        record["configuration"] = snapshot
    if args.venue is not None:
        select_trading_venue(record, args.venue)
    apply_strategy_venue_constraints(record)
    require_pinned_market_arguments(record.get("markets") or [], args)
    apply_manifest_preflight(strategy, record, mode)
    from algorover.strategies.execution_requirements import package_execution_requirements

    requirements = package_execution_requirements(Path(inspect.getfile(strategy.strategy_cls)).resolve().parent)
    if requirements is not None:
        record["execution_requirements"] = requirements
    return strategy, record


def apply_manifest_preflight(strategy: Any, record: dict[str, Any], mode: str) -> None:
    from algorover.venues.preflight import (
        RuntimePreflightError,
        apply_manifest_exception_preflight,
        apply_manifest_market_resolution,
    )
    from algorover.venues.live_instruments import (
        confirm_resolved_market_over_http,
        live_instrument_protocol_error,
    )

    from algorover.packages.root import strategies_root

    manifest_path = strategies_root() / strategy.name / "marketplace.json"
    if not manifest_path.is_file():
        return
    # A manifest that exists but cannot be read must not silently skip the market and
    # exception checks (P35).
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"marketplace.json cannot be read: {type(error).__name__}") from error
    if not isinstance(manifest, dict):
        raise ValueError("marketplace.json is not an object")
    venues = [item for item in record.get("venues", []) if isinstance(item, dict)]
    venue = str(venues[0].get("adapter", "")).strip().upper() if venues else ""
    markets = [item for item in record.get("markets", []) if isinstance(item, dict)]
    resolved_market = None
    try:
        resolved_market = apply_manifest_market_resolution(manifest, venue, markets or None)
        apply_manifest_exception_preflight(manifest, mode=mode)
        if mode == LIVE and resolved_market is not None:
            resolved_market = confirm_resolved_market_over_http(resolved_market)
    except RuntimePreflightError as error:
        if error.code == "live_instrument_unavailable":
            raise live_instrument_protocol_error(error, resolved_market or {}) from error
        raise ValueError(str(error)) from error
    if resolved_market is not None:
        record["resolved_market"] = resolved_market


def select_trading_venue(record: dict[str, Any], requested_venue: str) -> None:
    venue = requested_venue.strip().upper()
    configured = {
        str(item.get("adapter", "")).strip().upper(): item
        for item in record.get("venues", [])
        if isinstance(item, dict)
    }
    if venue not in configured:
        raise ValueError(f"Venue is not configured by this preset: {venue}")
    markets = [
        market
        for market in record.get("markets", [])
        if isinstance(market, dict) and str(market.get("venue", "")).strip().upper() == venue
    ]
    if not markets:
        raise ValueError(f"Selected venue has no configured markets: {venue}")

    market_instruments = {
        str(market.get("instrument_id", "")).strip()
        for market in markets
        if str(market.get("instrument_id", "")).strip()
    }
    strategy_instruments: set[str] = set()
    parameters = record.get("strategy", {}).get("parameters", {})
    if isinstance(parameters, dict):
        for key, value in parameters.items():
            if key.endswith("instrument_id") and isinstance(value, str) and value.strip():
                strategy_instruments.add(value.strip())
            elif key.endswith("instrument_ids") and isinstance(value, list):
                strategy_instruments.update(str(item).strip() for item in value if isinstance(item, str) and item.strip())
    mismatched = strategy_instruments - market_instruments
    if mismatched:
        raise ValueError(
            f"Selected venue does not contain strategy instruments: {', '.join(sorted(mismatched))}",
        )

    record["markets"] = markets
    record["venues"] = [configured[venue]]


def _display_name(strategies: Any, slug: str, version: str, manifest: dict[str, Any]) -> str:
    """What the confirmation calls the strategy (custom revisions by name and label, not slug)."""
    from algorover.custom_strategies.display_names import strategy_display_name

    try:
        return strategy_display_name(strategies.parent, slug, version, manifest)
    except (OSError, ValueError, KeyError, TypeError):
        return f"{slug} {version}"


def _display_names(strategies: Any, slug: str, version: str) -> dict[str, str]:
    """The same name in every language it is written in, for a card shown in the reader's language."""
    from algorover.custom_strategies.naming import parse_revision_slug
    from algorover.custom_strategies.display_names import strategy_display_names

    try:
        names = strategy_display_names(strategies, slug.replace("-", "_"))
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return names if parse_revision_slug(slug) is not None else {locale: f"{name} {version}" for locale, name in names.items()}


def _text(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProtocolError("arguments_invalid", f"{key} is required")
    return value.strip()
