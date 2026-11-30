"""Nautilus client configuration for one trading account's node.

Adapter options, proxy, credentials, the broker IDs (``broker_tags``) and the venue account
settings the execution plan asks for (Binance futures leverage; Bybit leverage and one-way
position mode). The engine builds
one node per trading account (one venue, one mode); the instruments are the union of what
its instances and pending platform commands need. Lives in ``venues`` because the
credential check builds the same clients without importing the trading engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from algorover_core.trading.accounts import key_fingerprint
from algorover_core.trading.protocol import ProtocolError
from algorover.venues.registry import venue_hook


@dataclass
class NodeBlueprint:
    """Everything the node session needs that depends on the venue adapter."""

    venue: str
    data_clients: dict[str, Any]
    exec_clients: dict[str, Any]
    data_factories: dict[str, Any]
    exec_factories: dict[str, Any]
    venue_account_id: str
    # Direct account read (raises on any error): the connection-health proof of a cycle.
    account_reader: Callable[[Any], Awaitable[list[dict[str, Any]]]]
    instruments: tuple[str, ...] = ()
    # Venues where the margin mode belongs to each order (OKX ``tdMode``), so one contract can hold a
    # cross and an isolated position side by side: ``(client, symbols)`` -> each position of a symbol
    # with its signed quantity and margin mode. A platform close goes out per position, in that
    # position's mode. ``None`` where a contract has one position per account (every other venue).
    position_legs_reader: Callable[[Any, list[str]], Awaitable[dict[str, list[dict[str, str]]]]] | None = None
    # Prefix of every client order ID the node generates (the venue's broker ID), if any.
    client_order_id_prefix: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _own(venue: str, name: str, default: Any = None) -> Any:
    """What the venue's ``node_config`` module declares under ``name`` (a fact or a step of its own), else ``default``."""
    value = venue_hook(venue, "node_config", name)
    return default if value is None else value


def venue_account_id(credentials: dict[str, Any], venue: str, mode: str) -> str:
    """The identity of the exchange account: the venue's own rule (``node_config.account_id``), else the
    fingerprint of the credential that names the account."""
    own_identity = _own(venue.upper(), "account_id")
    if own_identity is not None:
        return own_identity(credentials, mode)
    # Longbridge calls its API key ``app_key``; its access token expires and is replaced, so it
    # cannot identify the account.
    key = (credentials.get("api_key") or credentials.get("app_key") or credentials.get("username")
           or credentials.get("account_address") or credentials.get("private_key") or "")
    if not key:
        raise ProtocolError("credentials_missing", "", {"venue": venue, "mode": mode})
    return key_fingerprint(key)


def build_blueprint(*, venue: str, mode: str, venue_record: dict[str, Any], markets: list[dict[str, Any]],
                    extra_instruments: tuple[str, ...] = (),
                    expected_accounts: list[Any] | None = None) -> NodeBlueprint:
    """Data and execution client configs for ``venue`` covering ``markets``.

    ``extra_instruments`` are only loaded (for platform commands such as flattening an
    exposure outside the instances' markets); leverage is only configured for ``markets``
    so that loading an instrument never changes its settings at the venue. ``expected_accounts`` are
    the account identities the instances were prepared with: a venue that pins them refuses another account.

    The steps a venue adds are in its ``node_config`` module, called here in a fixed order.
    """
    from nautilus_trader.common.config import resolve_path

    from algorover.venues.account_readers import read_account_snapshot
    from algorover.venues.broker_tags import client_order_id_prefix, exec_client_broker_id
    from algorover.venues.environment import (
        adapter_environment, apply_adapter_mode_constraints, apply_open_api_recv_window, apply_proxy_url,
        config_accepts_field, credential_options, credential_requirements,
    )
    from algorover.venues.adapters import instantiate_config, resolve_adapter

    adapter = resolve_adapter(venue)
    _own(adapter.name, "check_available", lambda _mode: None)(mode)
    if adapter.exec_config_path is None or adapter.exec_factory_path is None:
        raise ProtocolError("venue_capability_insufficient", f"{venue} has no execution support")
    missing = [item["environment_variable"] for item in credential_requirements(adapter, mode)
               if item["required"] and not item["configured"]]
    if missing:
        raise ProtocolError("credentials_missing", "", {"venue": venue, "mode": mode, "missing": missing})
    instrument_ids = sorted({str(market["instrument_id"]) for market in markets} | set(extra_instruments))
    data_options = dict(venue_record.get("adapter_options", {}))
    _own(adapter.name, "prepare_data_options", lambda _options, _record, _mode: None)(data_options, venue_record, mode)
    apply_adapter_mode_constraints(adapter.name, mode, data_options)
    # Keep the venue account selection visible to the native adapter (Binance uses it
    # to choose Spot or USD-M/COIN-M futures).
    if str(venue_record["account_type"]).upper() != "MARGIN" and config_accepts_field(adapter.data_config_path, "account_type"):
        data_options.setdefault("account_type", venue_record["account_type"])
    data_options.setdefault("environment", adapter_environment(adapter.name, mode))
    apply_proxy_url(data_options, adapter.data_config_path)
    data_options.setdefault("instrument_provider", {"load_all": False, "load_ids": instrument_ids})
    if not instrument_ids and _own(adapter.name, "LOADS_ALL_INSTRUMENTS_WHEN_NONE_NAMED", False):
        data_options["instrument_provider"] = {"load_all": True, "load_ids": []}
    _own(adapter.name, "restrict_data_options", lambda _options, _record: None)(data_options, venue_record)
    credentials = credential_options(adapter, mode, adapter.exec_config_path)
    check_credentials = _own(adapter.name, "check_credentials")
    if check_credentials is not None:
        credentials = check_credentials(credentials, mode, venue_record, data_options, expected_accounts)
    if _own(adapter.name, "DATA_CLIENT_USES_EXEC_CREDENTIALS", False):
        data_credentials = {name: value for name, value in credentials.items()
                            if config_accepts_field(adapter.data_config_path, name)}
    else:
        data_credentials = credential_options(adapter, mode, adapter.data_config_path)
    books_bars = _own(adapter.name, "BOOKS_REQUIRED_BAR_TYPES", False)
    if books_bars:
        from algorover.venues.bar_synthesis import parse_bar, stream_source_bar_type
        data_options["required_bar_types"] = sorted({stream_source_bar_type(adapter.name, str(market["bar_type"]))
            or str(market["bar_type"]) for market in markets
            if (parsed := parse_bar(str(market.get("bar_type") or ""))) is not None and parsed.source == "EXTERNAL"})
    for name, value in data_credentials.items():
        data_options.setdefault(name, value)
    # The execution config may not declare what the data config does (Gate.io and Bitget data clients
    # take ``proxy_url``, the execution configs do not), so options carried over are filtered by it.
    exec_options = {name: value for name, value in data_options.items()
                    if name != "proxy_url" or config_accepts_field(adapter.exec_config_path, "proxy_url")}
    if books_bars:
        exec_options.pop("required_bar_types", None)
    apply_proxy_url(exec_options, adapter.exec_config_path)
    apply_open_api_recv_window(adapter.name, data_options, adapter.data_config_path)
    apply_open_api_recv_window(adapter.name, exec_options, adapter.exec_config_path)
    # Account settings the execution plan asks for (Binance futures leverage; Bybit leverage and position mode).
    _own(adapter.name, "apply_exec_options", lambda *_arguments: None)(exec_options, adapter.exec_config_path, venue_record, markets)
    _apply_strategy_oms(adapter.name, exec_options, adapter.exec_config_path, venue_record)
    broker_id = exec_client_broker_id(adapter.name)
    if broker_id is not None and config_accepts_field(adapter.exec_config_path, "broker_id"):
        exec_options["broker_id"] = broker_id
    exec_options.update(_own(adapter.name, "FORCED_EXEC_OPTIONS", {}))
    credentials_override = _own(adapter.name, "CREDENTIALS_OVERRIDE_PRESET", False)
    for name, value in credentials.items():
        if credentials_override:
            exec_options[name] = value
        else:
            exec_options.setdefault(name, value)
    if _own(adapter.name, "REPORTS_ONLY_LOADED_INSTRUMENTS", False):
        exec_options["report_instrument_ids"] = tuple(instrument_ids)
    exec_config = instantiate_config(adapter.exec_config_path, exec_options)
    return NodeBlueprint(
        venue=adapter.name,
        data_clients={adapter.name: instantiate_config(adapter.data_config_path, data_options)},
        exec_clients={adapter.name: exec_config},
        data_factories={adapter.name: resolve_path(adapter.data_factory_path)},
        exec_factories={adapter.name: resolve_path(adapter.exec_factory_path)},
        venue_account_id=venue_account_id(credentials, adapter.name, mode),
        account_reader=lambda client: read_account_snapshot(adapter.name, client),
        instruments=tuple(instrument_ids),
        position_legs_reader=venue_hook(adapter.name, "account", "position_legs"),
        client_order_id_prefix=client_order_id_prefix(adapter.name, exec_config),
    )


def instrument_leverage(venue_record: dict[str, Any], instrument_id: str) -> Any:
    """The leverage a record asks for on ``instrument_id`` (its own value, else the default)."""
    overrides = venue_record.get("leverages")
    if not isinstance(overrides, dict):
        overrides = {}
    return overrides.get(instrument_id, venue_record.get("default_leverage", 1.0))


def _market_leverage(venue_record: dict[str, Any], market: dict[str, Any]) -> Any:
    # A market may carry its own instance's leverage (several instances share one node).
    return market["leverage"] if "leverage" in market else instrument_leverage(venue_record, str(market["instrument_id"]))


def _apply_strategy_oms(venue: str, exec_options: dict[str, Any], config_path: str,
                        venue_record: dict[str, Any]) -> None:
    """Hand the strategy's one position mode to an executor that can send both order shapes."""
    from algorover.venues.environment import config_accepts_field

    oms = str(venue_record.get("oms_type") or "").upper()
    if oms in {"HEDGING", "NETTING"} and config_accepts_field(config_path, "oms_type"):
        exec_options["oms_type"] = oms
    _own(venue, "apply_oms", lambda *_arguments: None)(exec_options, config_path, oms)
