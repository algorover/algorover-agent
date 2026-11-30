"""Fetching an exchange's instrument list: the HTTP request each venue's listing module describes (subprocess only).

Kept apart from ``listing`` so product services, which import ``listing`` to read and check cached lists, never
reach NautilusTrader through this module. Only the ``venue-listing`` inspect subcommand imports it.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from algorover.venues.listing import ListingError, has_listing_source, parse_listing
from algorover.venues.registry import venue_module

# The native client bounds the request itself (connect 10 s, whole request 15 s). The Python deadline is
# only a safety net for a native request that never answers, so it stays at twice the native one: when it
# fires it cancels the native future, and a process that then exits at once races the tokio thread's
# completion callback against interpreter shutdown (pyo3 "The Python interpreter is not initialized",
# an abort the Host logs as inspect.failed, 2026-11-09). ``fetch_listing`` also imports NautilusTrader
# before the clock starts, so a cold import cannot eat the margin.
REQUEST_TIMEOUT_SECONDS = 15
TOTAL_TIMEOUT_SECONDS = 2 * REQUEST_TIMEOUT_SECONDS
# After a cancellation the tokio thread still has to take the GIL once to settle the cancelled future;
# releasing it for this long before the interpreter shuts down lets that happen (measured: 5/10 aborts
# without it, 0/10 with it, on the 1.231.2 wheel).
CANCEL_GRACE_SECONDS = 0.2

def fetch_listing(venue: str, mode: str) -> list[str]:
    """The instrument ids ``venue`` lists in ``mode`` right now; raises on any failure (classified by the caller)."""
    venue = venue.upper()
    source = venue_module(venue, "listing")
    if source is None or not has_listing_source(venue):
        raise ListingError(f"{venue} has no instrument listing source")
    refusal = getattr(source, "LISTING_UNAVAILABLE", {}).get(mode)
    if refusal is not None:
        raise ListingError(refusal)
    from nautilus_trader.core import nautilus_pyo3 as native

    from algorover.venues.environment import resolve_proxy_url

    proxy_url = resolve_proxy_url()
    total = max(TOTAL_TIMEOUT_SECONDS, 2 * getattr(source, "LISTING_TIMEOUT_SECONDS", REQUEST_TIMEOUT_SECONDS))
    try:
        payload = asyncio.run(asyncio.wait_for(_request(native, venue, mode, proxy_url), total))
    except TimeoutError:
        time.sleep(CANCEL_GRACE_SECONDS)
        raise
    return parse_listing(venue, payload)


async def _request(native: Any, venue: str, mode: str, proxy_url: str | None) -> Any:
    """One public request described by the venue's listing module (``LISTING_HOSTS``, ``LISTING_PATH``,
    optional headers, body and timeout), unless the venue answers through its own ``request_listing``."""
    source = venue_module(venue, "listing")
    own_request = getattr(source, "request_listing", None)
    if own_request is not None:
        payload = await own_request(proxy_url)
        if payload is not None:
            return payload
    timeout = getattr(source, "LISTING_TIMEOUT_SECONDS", REQUEST_TIMEOUT_SECONDS)
    client = native.HttpClient(default_headers={"User-Agent": "algorover"}, timeout_secs=timeout,
                               proxy_url=proxy_url)
    url = source.LISTING_HOSTS[mode] + source.LISTING_PATH
    headers: dict[str, str] = dict(getattr(source, "LISTING_HEADERS", {}).get(mode, {}))
    body = getattr(source, "LISTING_BODY", None)
    if body is not None:
        response = await client.post(url, headers={**headers, "Content-Type": "application/json"},
                                     body=json.dumps(body).encode(), timeout_secs=REQUEST_TIMEOUT_SECONDS)
    else:
        response = await client.get(url, headers=headers, timeout_secs=timeout)
    if response.status != 200:
        raise ListingError(f"HTTP {response.status}")
    try:
        return json.loads(bytes(response.body))
    except ValueError as error:
        raise ListingError("the answer is not JSON") from error
