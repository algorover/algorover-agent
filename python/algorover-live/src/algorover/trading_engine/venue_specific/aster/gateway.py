"""Aster behaviour of the intent gateway: a strict journal and atomic intent batches."""

from __future__ import annotations

from typing import Any

from algorover.trading_engine.venue_specific.aster.engine import register_intents
from algorover.trading_engine.venue_specific.base import GatewayVenue


class AsterGatewayVenue(GatewayVenue):
    opening_health_reason = "aster_health_unavailable"

    def register_batch(self, engine: Any, intents: list[dict[str, Any]]) -> str | None:
        return register_intents(engine, intents)

    def fatal_fill_error(self, name: str, event_venue: str) -> str | None:
        return "Aster" if name == "OrderFilled" and event_venue == "ASTER" else None


VENUE = AsterGatewayVenue
