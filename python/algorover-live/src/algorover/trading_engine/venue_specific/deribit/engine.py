"""Deribit behaviour of the account engine."""

from __future__ import annotations

from algorover_core.venue_catalog import CATALOG

from algorover.trading_engine.venue_specific.base import EngineVenue


class DeribitEngineVenue(EngineVenue):
    # An empty report from a failed query must not overwrite the last trusted order and fill evidence.
    strict_snapshots = True
    preserves_unhealthy_claims = True
    # Deribit names its registered settlement wallet; USDT or a cross-currency valuation must not pass
    # for the USDC wallet.
    preferred_account_currency = CATALOG["DERIBIT"].settle_currency


VENUE = DeribitEngineVenue
