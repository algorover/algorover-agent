"""Live instrument confirmation against the venue's public API.

Used only by the trading engine's ``instance.prepare`` (docs/architecture/design/05); it
loads NautilusTrader adapters and must never be imported by product services
(``scripts/dev/check_product_boundaries.py``).
"""

from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Mapping, Sequence
from algorover_core.trading.protocol import ProtocolError
from algorover.platform.logging import public_text
from algorover.venues.preflight import RuntimePreflightError
from algorover.venues.registry import venue_hook


# Non-secret stand-in. OKX's HTTP client resolves a missing key from ``OKX_API_KEY``
# even for public instrument calls; the account file only defines ``OKX_LIVE_*``.
# The same placeholder is used for public historical bars. It is not sent as a signature.
_PUBLIC_DATA_CREDENTIAL = "PUBLIC_DATA_ONLY"


_CREDENTIAL_ENV = re.compile(r"environment variable '([^']+)' must be set")


def live_instrument_provider_ref(venue: str) -> str:
    selected = str(venue).strip().upper()
    ref = venue_hook(selected, "instruments", "PROVIDER_REF")
    if ref is None:
        raise RuntimePreflightError(
            "live_instrument_unavailable",
            f"venue {selected} has no live instrument provider",
        )
    return ref


def open_public_live_instrument_provider(
    venue: str,
    *,
    instrument_id: str,
) -> Any:
    selected = str(venue).strip().upper()
    target = str(instrument_id).strip()
    if not target:
        raise RuntimePreflightError("market_resolution", "resolved_market is incomplete")
    live_instrument_provider_ref(selected)
    opener = venue_hook(selected, "instruments", "open_public_provider")
    if opener is None:
        raise RuntimePreflightError(
            "live_instrument_unavailable",
            f"venue {selected} has no public live instrument provider",
        )
    try:
        return opener(target)
    except ImportError as exc:
        raise RuntimePreflightError("live_instrument_unavailable", "nautilus_trader unavailable") from exc
    except RuntimePreflightError:
        raise
    except Exception as exc:
        raise RuntimePreflightError("live_instrument_unavailable", str(exc)) from exc


def live_instrument_protocol_error(
    error: RuntimePreflightError,
    resolved_market: Mapping[str, Any],
) -> ProtocolError:
    """A live instrument lookup failure the page can name, instead of ``configuration_invalid``.

    A missing market, a missing credential and a network failure are different problems.
    The detail stays on the protocol error and in the engine log.
    """
    venue = str(resolved_market.get("venue", "")).strip().upper()
    instrument_id = str(resolved_market.get("instrument_id", "")).strip()
    detail = public_text(str(error))
    parameters: dict[str, Any] = {"venue": venue, "mode": "live"}
    if instrument_id:
        parameters["instrument_ids"] = [instrument_id]
    text = f"{error.detail} {detail}"
    if (
        "has no live instrument provider" in text
        or "has no public live instrument provider" in text
        or "nautilus_trader unavailable" in text
    ):
        parameters["capability"] = "live_instrument_lookup"
        return ProtocolError("venue_capability_insufficient", detail, parameters)
    credentials = list(dict.fromkeys(_CREDENTIAL_ENV.findall(text)))
    if credentials:
        parameters["missing"] = credentials
        return ProtocolError("credentials_missing", detail, parameters)
    from algorover.venues.market_data_access import market_data_access_error

    access = market_data_access_error(venue or "VENUE", error)
    if access is None and error.detail.strip():
        access = market_data_access_error(venue or "VENUE", ValueError(error.detail.strip()))
    if access is not None:
        parameters["reason"] = access.code
        return ProtocolError("venue_listing_unavailable", detail, parameters)
    # Some adapters report a missing instrument explicitly when loading by id (``reports_missing_instrument``).
    reports_missing = venue_hook(venue, "instruments", "reports_missing_instrument") if venue else None
    missing = reports_missing is not None and reports_missing(error.__cause__)
    if instrument_id and (error.detail.strip() == instrument_id or missing):
        return ProtocolError(
            "instrument_not_listed",
            f"{venue} does not list {instrument_id}",
            parameters,
        )
    parameters["reason"] = "live_instrument_unavailable"
    return ProtocolError("venue_listing_unavailable", detail, parameters)


def confirm_resolved_market_over_http(resolved_market: Mapping[str, Any]) -> dict[str, Any]:
    venue = str(resolved_market.get("venue", ""))
    provider = open_public_live_instrument_provider(venue, instrument_id=str(resolved_market.get("instrument_id", "")))
    try:
        return initialize_and_confirm_live_instrument(resolved_market, provider)
    finally:
        close = venue_hook(venue, "instruments", "close_public_provider")
        if close is not None:
            close(provider)


def initialize_and_confirm_live_instrument(
    resolved_market: Mapping[str, Any],
    provider: Any,
) -> dict[str, Any]:
    _provider_initialize(provider)
    return confirm_live_instrument_from_provider(resolved_market, provider)


def confirm_live_instrument_from_provider(
    resolved_market: Mapping[str, Any],
    provider: Any,
) -> dict[str, Any]:
    instrument_id = str(resolved_market.get("instrument_id", "")).strip()
    if not instrument_id:
        raise RuntimePreflightError("market_resolution", "resolved_market is incomplete")
    found = _provider_find(provider, instrument_id)
    if found is None:
        raise RuntimePreflightError("live_instrument_unavailable", instrument_id)
    return confirm_live_instrument(resolved_market, [found])


def confirm_live_instrument(
    resolved_market: Mapping[str, Any],
    live_instruments: Sequence[Any],
) -> dict[str, Any]:
    instrument_id = str(resolved_market.get("instrument_id", "")).strip()
    if not instrument_id:
        raise RuntimePreflightError("market_resolution", "resolved_market is incomplete")
    available = {_live_instrument_id(item) for item in live_instruments}
    available.discard("")
    if instrument_id not in available:
        raise RuntimePreflightError(
            "live_instrument_unavailable",
            instrument_id,
        )
    confirmed = dict(resolved_market)
    confirmed["live_confirmed"] = True
    confirmed["live_source"] = "algorover.live_instrument_lookup/v1"
    return confirmed


def _new_http_client(factory: Any, **kwargs: Any) -> Any:
    """Construct a client without taking the adapter factory's process-wide cache.

    The trading node reuses that cache. A preflight client must not become the
    singleton a later node disconnect cancels.
    """
    build = getattr(factory, "__wrapped__", factory)
    return build(**kwargs)


def _proxy_url() -> str | None:
    from algorover.venues.environment import resolve_proxy_url

    return resolve_proxy_url()


def _load_config(instrument_id: str) -> Any:
    from nautilus_trader.config import InstrumentProviderConfig
    from nautilus_trader.model.identifiers import InstrumentId

    return InstrumentProviderConfig(load_ids=frozenset({InstrumentId.from_str(instrument_id)}))


def _provider_initialize(provider: Any) -> None:
    initialize = getattr(provider, "initialize", None)
    if not callable(initialize):
        raise RuntimePreflightError("market_resolution", "live instrument provider has no initialize")
    try:
        result = initialize()
        if inspect.isawaitable(result):
            asyncio.run(result)
    except RuntimePreflightError:
        raise
    except Exception as exc:
        raise RuntimePreflightError("live_instrument_unavailable", str(exc)) from exc


def _provider_find(provider: Any, instrument_id: str) -> Any:
    find = getattr(provider, "find", None)
    if not callable(find):
        raise RuntimePreflightError("market_resolution", "live instrument provider has no find")
    try:
        found = find(instrument_id)
    except TypeError:
        found = None
    if found is not None:
        return found
    try:
        from nautilus_trader.model.identifiers import InstrumentId
    except ImportError:
        return None
    try:
        return find(InstrumentId.from_str(instrument_id))
    except TypeError:
        return None


def _live_instrument_id(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, Mapping):
        return str(item.get("instrument_id", "")).strip()
    identifier = getattr(item, "id", None)
    if identifier is not None:
        value = getattr(identifier, "value", identifier)
        return str(value).strip()
    return str(getattr(item, "instrument_id", "")).strip()
