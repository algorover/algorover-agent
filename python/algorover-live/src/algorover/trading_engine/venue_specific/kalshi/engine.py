"""Kalshi behaviour of the account engine."""

from __future__ import annotations

from algorover.trading_engine.venue_specific.base import EngineVenue


class KalshiEngineVenue(EngineVenue):
    # An empty report from a failed query must not overwrite the last trusted order and fill evidence.
    strict_snapshots = True
    preserves_unhealthy_claims = True


VENUE = KalshiEngineVenue
