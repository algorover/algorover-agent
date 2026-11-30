"""Instruments an exchange lists for trading, per mode (PRD 4.7).

One public request per (venue, mode) returns the perpetual contracts that can be traded; only the
instrument id strings are kept, written the way the venue's NautilusTrader adapter names them (and
the way ``algorover_core.venue_catalog`` derives them), so a strategy's instrument is looked up by
string. This module only parses and checks lists, so product services may import it; the request itself is
``listing_fetch`` (run by ``python -m algorover.inspect venue-listing`` through the account proxy, no credentials).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from algorover.venues.registry import venue_hook, venue_module


def has_listing_source(venue: str) -> bool:
    """Whether the venue's listing module names a public list request."""
    source = venue_module(venue, "listing")
    return source is not None and hasattr(source, "LISTING_HOSTS")


class ListingError(Exception):
    """The venue answered, but not with a list of instruments."""


def _parse_deribit_rpc(payload: Any, venue: str, label: str) -> list[str]:
    """Crypto USDC linear perpetuals from the Deribit API (the Coinbase International perpetual
    gateway is the same API); equity, commodity and index perpetuals are excluded by underlying_type."""
    from algorover_core.venue_catalog import CATALOG

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or payload.get("error") is not None:
        raise ListingError(f"{label} invalid public instrument response")
    profile = CATALOG[venue]
    return [f"{row['instrument_name']}.{venue}" for row in _rows(payload, "result")
            if row.get("is_active") is True and row.get("kind") == "future"
            and row.get("instrument_type") == "linear" and row.get("underlying_type") == "crypto"
            and row.get("quote_currency") == row.get("settlement_currency") == "USDC"
            and row.get("settlement_period") == "perpetual"
            and profile.split(f"{row.get('instrument_name', '')}.{venue}") == (row.get("base_currency"), "USDC")]


def _rows(payload: Any, key: str | None = None) -> list[dict[str, Any]]:
    rows = payload.get(key) if key is not None and isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ListingError("the instrument list is not in the expected shape")
    return rows


def parse_listing(venue: str, payload: Any) -> list[str]:
    """Sorted, unique instrument ids of ``payload``, the answer of ``venue``'s public instrument request."""
    parse = venue_hook(venue, "listing", "parse_instrument_ids")
    try:
        if parse is None:
            raise KeyError(venue)
        ids = parse(payload)
    except (KeyError, TypeError) as error:
        raise ListingError(f"the instrument list is missing {error}") from error
    if not ids:
        raise ListingError("the venue listed no instruments")
    return sorted(set(ids))


def needs_listing(venue: str, mode: str) -> bool:
    """Whether a listing check applies: not for venues without a source."""
    return has_listing_source(venue)


def checkable_instruments(venue: str, instrument_ids: list[str]) -> list[str]:
    """The ids written the way the venue's perpetuals are named; other shapes are left to the adapter."""
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue.upper())
    return sorted({item for item in instrument_ids if profile is not None and profile.split(item) is not None})


def confirm_instruments_listed(venue: str, mode: str, instrument_ids: list[str], *, root: Path,
                               refresh: Callable[[str, str, Path], None], now: datetime | None = None) -> None:
    """Raise ``instrument_not_listed`` or ``venue_listing_unavailable`` unless ``venue`` lists every checkable id.

    ``refresh(venue, mode, path)`` runs the ``venue-listing`` fetch and returns when its files are written.
    """
    from algorover.venues import listing_cache as cache
    from algorover_core.trading.protocol import ProtocolError

    venue = venue.upper()
    wanted = set(checkable_instruments(venue, instrument_ids)) if needs_listing(venue, mode) else set()
    if not wanted:
        return
    now = now or datetime.now(timezone.utc)
    path = cache.listing_path(root, venue, mode)
    cached = cache.read_listing(path, venue, mode)
    if cached is not None and cached.fresh(now) and wanted <= cached.instrument_ids:
        return
    refresh(venue, mode, path)
    started = now.replace(microsecond=0)  # the files carry whole seconds
    failure = cache.read_failure(path, venue, mode)
    recent = failure if failure is not None and failure.failed_at >= started else None
    fetched = cache.read_listing(path, venue, mode)
    if recent is not None or fetched is None or fetched.fetched_at < started:
        raise ProtocolError("venue_listing_unavailable", (recent.detail or "") if recent else "",
                            {"venue": venue, "mode": mode, "reason": recent.code if recent else "unknown_error"})
    missing = sorted(wanted - fetched.instrument_ids)
    if missing:
        raise ProtocolError("instrument_not_listed", f"{venue} does not list {', '.join(missing[:5])}",
                            {"venue": venue, "mode": mode, "instrument_ids": missing})
