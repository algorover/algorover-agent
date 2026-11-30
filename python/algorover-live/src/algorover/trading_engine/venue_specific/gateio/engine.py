"""Gate.io behaviour of the account engine."""

from __future__ import annotations

from algorover.trading_engine.venue_specific.base import EngineVenue


class GateioEngineVenue(EngineVenue):
    # Gate reports no flat contracts; an account without positions is proven by the whole-account read.
    evidence_confirmed_stops = frozenset({"stop_keep", "stop_flatten"})
    # A parent order's child fills may only show up after the position has gone to zero: keep taking
    # independent snapshots until the journal's exposure settles.
    confirms_flatten_on_settled_exposure = True


VENUE = GateioEngineVenue
