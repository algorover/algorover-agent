"""Deribit behaviour of the node session."""

from __future__ import annotations

from algorover.trading_engine.venue_specific.base import NodeVenue


class DeribitNodeVenue(NodeVenue):
    strict_reports = True
    queries_by_journaled_order_id = True


VENUE = DeribitNodeVenue
