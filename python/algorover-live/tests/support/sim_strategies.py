"""Strategies used by the engine end-to-end tests.

``EntryStrategy`` behaves like the strategies in the strategy repository (prototype Q6):
it keeps simple instance attributes, places its entry in ``on_start`` only when it has no
orders or position yet, and cancels and closes everything in ``on_stop``. The entry is a resting
limit order and then a market order: the engine allows one opening without a venue
acknowledgement per instrument (08 section 5), so the market order follows the limit order's. Observations
are appended to the JSON-lines file named by ``ALGOROVER_SIM_OBSERVE``.

``BasketStrategy`` trades several markets of one venue, like the portfolio strategies in the
strategy repository: one market entry per traded instrument in ``on_start``, and an optional
signal instrument it only reads. A test makes it place further orders by appending JSON lines
to the file named by ``ALGOROVER_SIM_COMMANDS``.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from decimal import Decimal

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.trading.strategy import Strategy


def observe(**values) -> None:
    path = os.environ.get("ALGOROVER_SIM_OBSERVE")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(values, default=str) + "\n")


class EntryConfig(StrategyConfig, frozen=True):
    instrument_id: str = "BTCUSDT-PERP.BINANCE"
    limit_quantity: str = "0.010"
    limit_price: str = "49000.0"
    market_quantity: str = "0.005"
    fail_on_start: bool = False
    stop_on_start: bool = False
    leverage: float | None = None
    max_total_exposure_fraction: float | None = None
    max_equivalent_leverage: float | None = None


class EntryStrategy(Strategy):
    def __init__(self, config: EntryConfig) -> None:
        super().__init__(config)
        self.entries = 0
        self.stop_price = Decimal("0")
        self.stage = "new"
        self.market_after = None  # client order id of the limit order whose acknowledgement the market order awaits

    def on_start(self) -> None:
        if self.config.fail_on_start:
            raise RuntimeError("configured to fail")
        if self.config.stop_on_start:
            # Like a strategy that rejects its market: it logs why and stops; start() returns normally.
            self.log.error("This strategy requires another market.")
            self.stop()
            return
        instrument_id = InstrumentId.from_str(self.config.instrument_id)
        own_open = self.cache.orders_open(strategy_id=self.id)
        positions = self.cache.positions_open(instrument_id=instrument_id)
        context = dict(getattr(self, "algorover_context", {}) or {})
        observe(event="on_start", strategy_id=str(self.id), entries=self.entries, stage=self.stage,
                stop_price=str(self.stop_price), own_open=[str(o.client_order_id) for o in own_open],
                positions=[(str(p.strategy_id), str(p.signed_qty)) for p in positions], context=context)
        if own_open or positions:
            return
        if Decimal(self.config.limit_quantity) > 0:
            limit = self.order_factory.limit(instrument_id, OrderSide.BUY,
                                             Quantity.from_str(self.config.limit_quantity),
                                             Price.from_str(self.config.limit_price))
            self.market_after = limit.client_order_id
            self.submit_order(limit)
        else:
            self._market_entry()
        self.entries += 1
        self.stop_price = Decimal("48000.5")
        self.stage = "entered"

    def _market_entry(self, _event=None) -> None:
        self.market_after = None
        if Decimal(self.config.market_quantity) > 0:
            self.submit_order(self.order_factory.market(InstrumentId.from_str(self.config.instrument_id), OrderSide.BUY,
                                                        Quantity.from_str(self.config.market_quantity)))

    def on_order_accepted(self, event) -> None:
        if event.client_order_id == self.market_after:
            # The engine journals the acknowledgement after this handler returns (it listens on the
            # order event topic), so the next opening goes out a moment later, not from in here.
            self.market_after = None
            self.clock.set_time_alert("sim-market-entry", self.clock.utc_now() + timedelta(milliseconds=100),
                                      callback=self._market_entry)

    def on_order_denied(self, event) -> None:
        observe(event="denied", client_order_id=str(event.client_order_id), reason=str(event.reason))

    def on_stop(self) -> None:
        instrument_id = InstrumentId.from_str(self.config.instrument_id)
        self.cancel_all_orders(instrument_id)
        self.close_all_positions(instrument_id)
        observe(event="on_stop", strategy_id=str(self.id))


class BasketConfig(StrategyConfig, frozen=True):
    instrument_ids: tuple[str, ...] = ("BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE")
    signal_instrument_id: str | None = None
    market_quantity: str = "0.010"
    leverage: float | None = None
    max_total_exposure_fraction: float | None = None


class BasketStrategy(Strategy):
    def __init__(self, config: BasketConfig) -> None:
        super().__init__(config)
        self.commands_done = 0

    def on_start(self) -> None:
        positions = {value: [str(p.signed_qty) for p in self.cache.positions_open(instrument_id=InstrumentId.from_str(value))]
                     for value in self.config.instrument_ids}
        observe(event="on_start", strategy_id=str(self.id), positions=positions,
                own_open=[str(o.client_order_id) for o in self.cache.orders_open(strategy_id=self.id)],
                context=dict(getattr(self, "algorover_context", {}) or {}))
        for value in self.config.instrument_ids:
            if not positions[value] and Decimal(self.config.market_quantity) > 0:
                self._order(value, "BUY", self.config.market_quantity, False)
        if os.environ.get("ALGOROVER_SIM_COMMANDS"):
            self.clock.set_timer("sim-commands", timedelta(milliseconds=300), callback=self._on_commands)

    def _order(self, instrument_id: str, side: str, quantity: str, reduce_only: bool) -> None:
        self.submit_order(self.order_factory.market(
            InstrumentId.from_str(instrument_id), OrderSide.BUY if side == "BUY" else OrderSide.SELL,
            Quantity.from_str(quantity), reduce_only=reduce_only))

    def _on_commands(self, event) -> None:
        """Orders a test asks for: {"instrument_id", "side", "quantity", "reduce_only"} per line."""
        path = os.environ["ALGOROVER_SIM_COMMANDS"]
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        for line in lines[self.commands_done:]:
            self.commands_done += 1
            command = json.loads(line)
            self._order(command["instrument_id"], command["side"], command["quantity"], bool(command.get("reduce_only")))

    def on_order_denied(self, event) -> None:
        observe(event="denied", client_order_id=str(event.client_order_id), instrument_id=str(event.instrument_id),
                reason=str(event.reason))

    def on_order_filled(self, event) -> None:
        observe(event="filled", instrument_id=str(event.instrument_id), side=str(event.order_side.name),
                quantity=str(event.last_qty))

    def on_stop(self) -> None:
        self.clock.cancel_timers()
        observe(event="on_stop", strategy_id=str(self.id))
