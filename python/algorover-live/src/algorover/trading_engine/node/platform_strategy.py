"""The platform's own Nautilus strategy: it sends the platform's close orders and hands market events to the node session."""

from __future__ import annotations

from typing import Any
from nautilus_trader.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy
from algorover.venues.environment import hyphens_allowed_in_client_order_ids


PLATFORM_TAG = "EP"


class PlatformStrategyConfig(StrategyConfig, frozen=True):
    pass


class PlatformStrategy(Strategy):
    """Issues platform orders for exposures without a running instance and hosts the monitor timer."""

    def __init__(self, config: PlatformStrategyConfig | None = None) -> None:
        super().__init__(config or PlatformStrategyConfig(order_id_tag=PLATFORM_TAG))
        self.session: Any | None = None   # the NodeSession, set when the node is built

    @classmethod
    def for_venue(cls, venue: str, client_order_id_prefix: str | None = None) -> "PlatformStrategy":
        """Platform orders (stop and flatten steps) follow the venue's client order id rules,
        like instance strategies do (OKX rejects hyphens: "Parameter clOrdId error"), and
        carry the venue's broker ID prefix."""
        return cls(PlatformStrategyConfig(order_id_tag=PLATFORM_TAG,
                                          use_hyphens_in_client_order_ids=hyphens_allowed_in_client_order_ids(venue),
                                          client_order_id_prefix=client_order_id_prefix))

    def on_start(self) -> None:
        if self.session is not None:
            self.session.monitoring.on_platform_start(self)

    def on_bar(self, bar: Any) -> None:
        if self.session is not None:
            self.session.monitoring.on_bar(bar)

    def on_instrument_status(self, data: Any) -> None:
        if self.session is not None:
            self.session.monitoring.on_instrument_status(data)
