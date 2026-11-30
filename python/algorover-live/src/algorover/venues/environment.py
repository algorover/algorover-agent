

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit
import msgspec
from nautilus_trader.common.config import resolve_path
from algorover.platform.network_proxy import company_proxy_url
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.registry import venue_hook
from algorover_core.trading.accounts import DEMO, LIVE, MODES


# ``O`` + 14 datetime digits + trader tag ``001`` (TRADER-001) + strategy tag + count.
_TRADER_TAG_LENGTH = 3


_DATETIME_DIGITS = 14


_COUNT_DIGITS = 4


def client_order_id_limit(adapter: str) -> int | None:
    """The venue's length limit for a client order id (its profile's ``CLIENT_ORDER_ID_LIMIT``); such a
    venue takes the compact, unhyphenated form."""
    return venue_hook(adapter.strip().upper(), "profile", "CLIENT_ORDER_ID_LIMIT")


def hyphens_allowed_in_client_order_ids(adapter: str) -> bool:
    """Whether ``adapter`` accepts the hyphenated Nautilus client order ids (OKX does not,
    Bitget and Gate.io have no room for them)."""
    name = adapter.strip().upper()
    return not venue_hook(name, "profile", "CLIENT_ORDER_ID_ALPHANUMERIC") and client_order_id_limit(name) is None


def longest_client_order_id(adapter: str, order_id_tag: str) -> int:
    """Length of the longest unprefixed client order id Nautilus generates for ``adapter`` with
    ``order_id_tag`` (counts up to four digits)."""
    separators = 5 if hyphens_allowed_in_client_order_ids(adapter) else 0
    return 1 + _DATETIME_DIGITS + _TRADER_TAG_LENGTH + len(order_id_tag) + _COUNT_DIGITS + separators


def apply_strategy_venue_constraints(record: dict[str, Any]) -> None:
    """Apply venue-owned strategy config constraints to a trading record."""
    adapters = {
        str(venue.get("adapter", "")).strip().upper()
        for venue in record.get("venues", [])
        if isinstance(venue, dict)
    }
    if all(hyphens_allowed_in_client_order_ids(adapter) for adapter in adapters):
        return

    strategy = record.get("strategy")
    if not isinstance(strategy, dict):
        return
    parameters = strategy.get("parameters")
    if not isinstance(parameters, dict):
        return
    if "use_hyphens_in_client_order_ids" in parameters:
        parameters["use_hyphens_in_client_order_ids"] = False


def adapter_environment(adapter_name: str, mode: str) -> str:
    """Return the native adapter environment name for an AlgoRover trading mode."""
    mode = mode.lower()
    # Native adapters name their environments differently; the venue's profile names its own.
    if mode == DEMO:
        return venue_hook(adapter_name.upper(), "profile", "DEMO_ENVIRONMENT") or "DEMO"
    return venue_hook(adapter_name.upper(), "profile", "LIVE_ENVIRONMENT") or mode.upper()


def apply_adapter_mode_constraints(
    adapter_name: str,
    mode: str,
    options: dict[str, Any],
) -> None:
    """Apply mode-owned venue fields and reject conflicting overrides.

    Each venue's rule is ``apply_mode_constraints`` in its ``profile`` module."""
    constrain = venue_hook(adapter_name.upper(), "profile", "apply_mode_constraints")
    if constrain is not None:
        constrain(mode, options)


# Nautilus reaches a venue over two transports with different proxy behaviour:
# the Rust HTTP client is built on reqwest and picks up the standard proxy
# variables on its own, while the Rust websocket client only tunnels through a
# proxy that was passed to it explicitly.  Left alone that splits a run in half
# — REST calls succeed through the proxy while the market-data and execution
# websockets try to reach the venue directly.  Resolving one value here and
# handing it to the native configs keeps both transports on the same route.
_PROXY_VARIABLES = (
    "ALGOROVER_PROXY_URL",
    "https_proxy",
    "HTTPS_PROXY",
    "http_proxy",
    "HTTP_PROXY",
    "ALGOROVER_SYSTEM_PROXY_URL",
)


_EXPLICIT_PROXY_VARIABLES = _PROXY_VARIABLES[:-1]


def _config_fields(config_path: str) -> set[str]:
    """Return the field names a native Nautilus config class accepts."""
    return {field.name for field in msgspec.structs.fields(resolve_path(config_path))}


def config_accepts_field(config_path: str, field: str) -> bool:
    """Return whether a native config explicitly declares a field."""
    return field in _config_fields(config_path)


def resolve_proxy_url() -> str | None:
    """Return the account-wide outbound proxy, or None when traffic goes direct.

    ``ALGOROVER_PROXY_URL`` is AlgoRover's own setting and is stored alongside
    the account's API keys, so a value that cannot be used is reported instead
    of being dropped — silently not proxying is the failure this setting exists
    to prevent.  The standard proxy variables are shared with the rest of the
    shell and may name schemes this transport cannot tunnel (SOCKS, for
    example), so unusable values there are skipped rather than raised.

    ``no_proxy`` is deliberately not interpreted: the native clients are
    configured before any destination host is known, and honouring per-host
    exclusions here would mean guessing which endpoints an adapter will reach.

    The company proxy (the account center switch, ``platform.network_proxy``) comes first: the user
    turned it on and the Server allowed it, so it wins over the account and system settings.
    """
    mode = os.environ.get("ALGOROVER_PROXY_MODE", "").strip().lower()
    if mode not in {"", "auto", "direct"}:
        raise ValueError(
            "ALGOROVER_PROXY_MODE must be auto or direct",
        )
    company = company_proxy_url()
    if company:
        return company
    for name in _EXPLICIT_PROXY_VARIABLES:
        value = os.environ.get(name, "").strip()
        if not value:
            continue
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return value
        if name == "ALGOROVER_PROXY_URL":
            raise ValueError(
                f"{name} must be an http:// or https:// URL, found: {value}",
            )
    if mode == "direct":
        return None
    value = os.environ.get("ALGOROVER_SYSTEM_PROXY_URL", "").strip()
    parsed = urlsplit(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return value
    return None


# Signed REST calls on these venues take a client receive window. The number is
# the largest window the venue documents; we ask for 30s, or that ceiling when
# 30s would be rejected. Other venues either fix the window on the server (OKX is
# already 30s) or do not accept the parameter at all.
OPEN_API_RECV_WINDOW_MS = 30_000


def open_api_recv_window_ms(adapter_name: str) -> int | None:
    """Receive window to send, or None when the venue does not let the client set one."""
    limit = venue_hook(adapter_name.strip().upper(), "profile", "RECV_WINDOW_LIMIT_MS")
    if limit is None:
        return None
    return min(OPEN_API_RECV_WINDOW_MS, limit)


def apply_open_api_recv_window(adapter_name: str, options: dict[str, Any], config_path: str) -> None:
    """Raise a native client's receive window without overriding an explicit setting.

    Configs that have no ``recv_window_ms`` field are left untouched, so the value
    cannot become an unexpected keyword for a venue that does not accept one.
    """
    if "recv_window_ms" not in _config_fields(config_path):
        return
    window = open_api_recv_window_ms(adapter_name)
    if window is None:
        return
    options.setdefault("recv_window_ms", window)


def apply_proxy_url(options: dict[str, Any], config_path: str) -> None:
    """Route a native client through the account proxy unless it names its own.

    Adapters that do not expose ``proxy_url`` are left untouched, so a proxy
    configured for the account cannot turn into an unexpected keyword argument
    for a venue that has no proxy support.
    """
    if "proxy_url" not in _config_fields(config_path):
        return
    proxy_url = resolve_proxy_url()
    if proxy_url:
        options.setdefault("proxy_url", proxy_url)


# Credential fields only the venues that name them take (their profile's ``EXTRA_CREDENTIAL_FIELDS``).
_VENUE_ONLY_CREDENTIAL_FIELDS = frozenset({"wallet_address", "subaccount"})


_CREDENTIAL_LABELS = {
    "app_key": "App key",
    "app_secret": "App secret",
    "api_key": "API key",
    "api_secret": "API secret",
    "api_passphrase": "API passphrase",
    "access_token": "access token",
    "passphrase": "passphrase",
    "username": "username",
    "password": "password",
    # Hyperliquid: the main account address, which holds the funds when the key is an agent (API) wallet.
    # Listed before the private key, so the credential form shows the address first.
    "account_address": "main account address",
    "private_key": "private key",
    # Lighter uses a separate account index and API key slot; neither is a private key.
    "account_index": "account index",
    "api_key_index": "API key index",
    "wallet_address": "wallet address",
    "subaccount": "subaccount",
}


def credential_requirements(
    adapter: AdapterDescriptor,
    mode: str = LIVE,
) -> list[dict[str, Any]]:
    """Inspect the native config and report mode-scoped credential variables."""
    if mode not in MODES:
        raise ValueError(f"Unsupported credential mode: {mode}")
    venue = adapter.name.upper()
    if mode not in (venue_hook(venue, "profile", "CREDENTIAL_MODES") or ("demo", "live")):
        return []
    extra_fields = venue_hook(venue, "profile", "EXTRA_CREDENTIAL_FIELDS") or ()
    optional_fields = venue_hook(venue, "profile", "OPTIONAL_CREDENTIAL_FIELDS") or ()
    config_path = adapter.exec_config_path
    if config_path is None:
        return []
    fields = _config_fields(config_path)
    requirements = []
    for name, label in _CREDENTIAL_LABELS.items():
        if name in _VENUE_ONLY_CREDENTIAL_FIELDS and name not in extra_fields:
            continue
        if name not in fields:
            continue
        environment_variable = f"{adapter.name}_{mode.upper()}_{name.upper()}"
        requirements.append(
            {
                "field": name,
                "label": label,
                "environment_variable": environment_variable,
                "required": name not in optional_fields,
                "configured": bool(os.environ.get(environment_variable)),
            },
        )
    return requirements


def credential_options(
    adapter: AdapterDescriptor,
    mode: str,
    config_path: str,
) -> dict[str, Any]:
    """Return only credentials supported by a specific native config class."""
    fields = _config_fields(config_path)
    values = {}
    parse = venue_hook(adapter.name.upper(), "profile", "parse_credential")
    for requirement in credential_requirements(adapter, mode):
        field = requirement["field"]
        value = os.environ.get(requirement["environment_variable"])
        if field in fields and value:
            if parse is not None:
                values[field] = parse(field, value, _CREDENTIAL_LABELS[field])
            else:
                values[field] = value
    return values
