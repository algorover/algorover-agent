"""``strategy.venue.availability``: which venues a strategy preset can backtest and run on, and why not.

Read-only. The answer joins three things that already exist: the venues the preset resolves to (declared
variants first, then the ones derived from the venue catalog), the known-gap table shared with the deploy
check (``venue_gaps``), and the exchanges' market lists (``venue-listing`` cache). No strategy code runs here
and nothing is imported from NautilusTrader (PRD 4.6 and 4.7, AC-08, AC-09, AC-15).

A declared venue keeps today's judgement: a market list that is missing, late or without the market only
makes the answer unknown for it, never closed; the deploy check backs that up.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from algorover_core.runtime_operations import OwnerFailure

from algorover.services._validation import safe_config_name, safe_strategy_name
from algorover.strategies import preset_files

PURPOSES = ("backtest", "run_demo", "run_live")
_MODE = {"backtest": "live", "run_demo": "demo", "run_live": "live"}  # the backtest rides on the live listing
LISTING_WAIT_SECONDS = 6.0


class VenueAvailabilityService:
    def __init__(self, install: Any, inspection: Any) -> None:
        self.install = install
        self.inspection = inspection

    def availability(self, arguments: dict[str, Any]) -> dict[str, Any]:
        slug, version = str(arguments["strategy_slug"]), str(arguments["strategy_version"])
        self.install.package_digest(slug, version)
        purposes = self._purposes(arguments.get("purposes"))
        refresh = {str(item).strip().upper() for item in arguments.get("refresh") or []}
        try:
            name = safe_strategy_name(slug.replace("-", "_"))
            requested = arguments.get("preset")
            selected, values = preset_files.load_preset(
                self.install.strategies_root(), name, safe_config_name(str(requested)) if requested else None)
        except FileNotFoundError as error:
            raise OwnerFailure("preset_not_found") from error
        except ValueError as error:
            raise OwnerFailure("invalid_product_input") from error
        root = self.install.strategies_root()
        session_dependent, required_order_types, manifest = _manifest_constraints(root, name)
        from algorover.venues.capabilities import combined_order_requirements
        from algorover.strategies.execution_requirements import package_execution_requirements

        source = package_execution_requirements(root / name)
        required_order_types, required_operations, required_time_in_forces = combined_order_requirements(
            required_order_types, source)
        # Share the order combination evidence with prepare, so the selector does not show a venue
        # as runnable that is only rejected at start.
        combinations = tuple((source or {}).get("order_combinations", ()))
        plans = [self._plan(venue, values, purposes, session_dependent=session_dependent,
                            required_order_types=required_order_types,
                            required_operations=required_operations,
                            required_time_in_forces=required_time_in_forces,
                            required_order_combinations=combinations,
                            manifest=manifest) for venue in _venues(values)]
        wanted = {(plan["venue"], _MODE[purpose]) for plan in plans for purpose in purposes
                  if plan["static"][purpose] and plan["listed"][purpose]}
        listings = self.inspection.venue_listings(
            sorted(wanted), refresh={pair for pair in wanted if pair[0] in refresh}, wait=LISTING_WAIT_SECONDS) if wanted else {}
        return {
            "strategy": slug, "version": version, "preset": selected or "default",
            "venues": [self._venue(plan, purposes, listings) for plan in plans],
            "listings": [_listing(pair, state) for pair, state in sorted(listings.items())],
        }

    def unlisted_for_backtest(self, strategy: str, preset: str, venue: str, instruments: list[str]) -> list[str]:
        """The instruments that close ``venue`` for this backtest because its market list lacks them; else ``[]``.

        The backtest launch asks this so a direct API or MCP start gets the selector's own answer (EP-435):
        only a derived venue closes on a missing market; a declared venue, a list still being fetched or a
        failed fetch leaves the backtest to its own data check.
        """
        from algorover_backtest_core.preset_schema import preset_venue_options
        from algorover.venues.listing import checkable_instruments, needs_listing

        venue, mode = venue.strip().upper(), _MODE["backtest"]
        _, values = preset_files.load_preset(self.install.strategies_root(), safe_strategy_name(strategy),
                                             safe_config_name(preset))
        # A declared venue can only be "unknown" in the selector, so there is no need to read the
        # listing for it.
        if not venue or venue in preset_venue_options(values):
            return []
        if not (needs_listing(venue, mode) and checkable_instruments(venue, instruments)):
            return []
        plan = {"venue": venue, "source": "derived", "instruments": sorted(set(instruments)),
                "reasons": {"backtest": []}, "static": {"backtest": True}, "listed": {"backtest": True}}
        listings = self.inspection.venue_listings([(venue, mode)], wait=LISTING_WAIT_SECONDS)
        answer = self._venue(plan, ("backtest",), listings)["backtest"]
        if answer["ok"] is not False:
            return []
        return next((list(reason["parameters"]["instrument_ids"]) for reason in answer["reasons"]
                     if reason["code"] == "instrument_not_listed"), [])

    @staticmethod
    def _purposes(value: Any) -> tuple[str, ...]:
        if value is None:
            return PURPOSES
        if not isinstance(value, list) or not value or any(item not in PURPOSES for item in value):
            raise OwnerFailure("invalid_product_input")
        return tuple(purpose for purpose in PURPOSES if purpose in value)

    def _plan(self, venue: str, values: dict[str, Any], purposes: tuple[str, ...], *,
              session_dependent: bool = False, required_order_types: tuple[str, ...] = (),
              required_operations: tuple[str, ...] = (),
              required_time_in_forces: tuple[str, ...] = (),
              required_order_combinations: tuple[str, ...] = (),
              manifest: dict[str, Any] | None = None) -> dict[str, Any]:
        """What is known about ``venue`` without asking an exchange: its markets and the static reasons."""
        from algorover_backtest_core.preset_schema import preset_markets, preset_venue_options, preset_venues
        from algorover.venues.capabilities import manifest_shorting_required, session_hours_block, venue_gaps
        from algorover_core.venue_catalog import CATALOG, catalog_venues, declared_trading_hours
        from algorover.venues.derivation import resolve_preset
        from algorover.venues.listing import checkable_instruments, needs_listing

        declared = venue in preset_venue_options(values)
        profile = CATALOG.get(venue)
        plan: dict[str, Any] = {"venue": venue, "source": "declared" if declared else "derived",
                                "asset_class": profile.asset_class if profile is not None else None,
                                "instruments": [],
                                "reasons": {purpose: [] for purpose in purposes},
                                "static": {purpose: True for purpose in purposes},
                                "listed": {purpose: False for purpose in purposes}}
        try:
            resolved = resolve_preset(values, venue)
            markets = preset_markets(resolved)
            settings = preset_venues(resolved).get(venue, {})
        except (ValueError, TypeError, KeyError):
            for purpose in purposes:
                plan["reasons"][purpose].append({"code": "venue_not_supported", "parameters": {}})
                plan["static"][purpose] = False
            return plan
        instruments = sorted({str(market["instrument_id"]) for market in markets})
        plan["instruments"] = instruments
        if manifest is not None:
            from algorover.venues.preflight import RuntimePreflightError, validate_market_currencies

            try:
                validate_market_currencies(manifest, venue, instruments)
            except RuntimePreflightError as error:
                # Reuse the existing venue-unsupported message; the diagnostic parameters still
                # keep the specific currency conflict.
                for purpose in purposes:
                    plan["reasons"][purpose].append({
                        "code": "venue_not_supported",
                        "parameters": error.parameters,
                    })
                    plan["static"][purpose] = False
                return plan
        # No trading_hours declaration means stock tokens and stock contracts trade 24 hours.
        # A declaration is the only reason to compare the strategy's US session with the venue.
        block = session_hours_block(declared_trading_hours(venue), session_dependent)
        if block is not None:
            for purpose in purposes:
                plan["reasons"][purpose].append({"code": block["code"], "parameters": dict(block["parameters"])})
                plan["static"][purpose] = False
            return plan
        if "backtest" in purposes and not declared and venue not in catalog_venues("backtest"):
            plan["reasons"]["backtest"].append({"code": "backtest_data_unverified", "parameters": {}})
            plan["static"]["backtest"] = False
        record = {"venues": [{"account_type": settings.get("account_type"), "oms_type": settings.get("oms_type")}],
                  "markets": markets}
        for purpose, mode in (("run_demo", "demo"), ("run_live", "live")):
            if purpose not in purposes:
                continue
            for hit in venue_gaps(venue, mode, record, required_order_types=required_order_types,
                                  required_operations=required_operations,
                                  required_time_in_forces=required_time_in_forces,
                                  required_order_combinations=required_order_combinations,
                                  shorting_required=manifest_shorting_required(manifest)):
                if hit.capability == "oms_type":
                    plan["reasons"][purpose].append({"code": "oms_hedging_unsupported", "parameters": {
                        "venue": venue, "mode": mode, "required": "HEDGING", "available": "NETTING"}})
                else:
                    plan["reasons"][purpose].append({"code": "known_gap", "parameters": {
                        **hit.parameters, "mode": mode, "message": hit.message}})
                plan["static"][purpose] = False
        for purpose in purposes:
            plan["listed"][purpose] = needs_listing(venue, _MODE[purpose]) and bool(checkable_instruments(venue, instruments))
        return plan

    @staticmethod
    def _venue(plan: dict[str, Any], purposes: tuple[str, ...], listings: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
        from algorover.venues.listing import checkable_instruments

        item: dict[str, Any] = {"venue": plan["venue"], "source": plan["source"], "asset_class": plan.get("asset_class")}
        for purpose in purposes:
            reasons = list(plan["reasons"][purpose])
            closed, unknown = not plan["static"][purpose], False
            state = listings.get((plan["venue"], _MODE[purpose]))
            if plan["static"][purpose] and plan["listed"][purpose] and state is not None:
                mode = _MODE[purpose]
                if state["status"] == "pending":
                    reasons.append({"code": "listing_pending", "parameters": {"mode": mode}})
                    unknown = True
                elif state["status"] == "failed":
                    reasons.append({"code": "listing_unavailable", "parameters": {
                        "mode": mode, "error_code": state["error_code"]}})
                    unknown = True
                else:
                    missing = sorted(set(checkable_instruments(plan["venue"], plan["instruments"]))
                                     - (state["instrument_ids"] or frozenset()))
                    if missing:
                        reasons.append({"code": "instrument_not_listed", "parameters": {
                            "mode": mode, "instrument_ids": missing}})
                        closed, unknown = closed or plan["source"] == "derived", unknown or plan["source"] == "declared"
            item[purpose] = {"ok": False if closed else None if unknown else True, "reasons": reasons}
        return item


def _manifest_constraints(root: Path, name: str) -> tuple[bool, tuple[str, ...], dict[str, Any] | None]:
    """One read returns (session dependent, order types, full manifest); the currency declaration
    then goes to the shared preflight validation."""
    from algorover.venues.capabilities import manifest_required_order_types, manifest_session_dependent

    path = root / name / "marketplace.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, (), None
    return (manifest_session_dependent(value), manifest_required_order_types(value),
            value if isinstance(value, dict) else None)


def _venues(values: dict[str, Any]) -> list[str]:
    from algorover.venues.derivation import venue_options
    from algorover_core.venue_catalog import shown_on_dashboard

    try:
        return [venue for venue in venue_options(values) if shown_on_dashboard(venue)] if values else []
    except (ValueError, TypeError, KeyError):
        return []


def _listing(pair: tuple[str, str], state: dict[str, Any]) -> dict[str, Any]:
    fetched = state.get("fetched_at")
    return {"venue": pair[0], "mode": pair[1], "status": state["status"],
            "fetched_at": fetched.strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(fetched, datetime) else None,
            "error_code": state.get("error_code")}
