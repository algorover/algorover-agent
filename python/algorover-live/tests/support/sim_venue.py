"""File-backed simulated venue for trading engine tests.

The venue state lives in one JSON file guarded by a file lock, so it survives the
engine process being killed and restarted. Tests script venue behaviour (connection
failures, rejected or silently dropped submissions, fills) by editing that state.

The execution client is registered through ``SimExecClientFactory`` like any real
Nautilus adapter, so the engine under test builds it from configuration.
"""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import fcntl
import json
from pathlib import Path
from typing import Any, Iterator

from nautilus_trader.common.providers import InstrumentProvider
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import FillReport, OrderStatusReport, PositionStatusReport
from nautilus_trader.live.config import LiveExecClientConfig
from nautilus_trader.live.factories import LiveExecClientFactory
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.enums import (
    AccountType, LiquiditySide, OmsType, OrderSide, OrderStatus, OrderType, PositionSide, TimeInForce,
)
from nautilus_trader.model.identifiers import AccountId, ClientId, ClientOrderId, InstrumentId, TradeId, Venue, VenueOrderId
from nautilus_trader.model.objects import AccountBalance, Money, Price, Quantity
from nautilus_trader.test_kit.mocks.exec_clients import MockLiveExecutionClient
from nautilus_trader.test_kit.providers import TestInstrumentProvider

VENUE = "BINANCE"
INSTRUMENT_ID = "BTCUSDT-PERP.BINANCE"
# A second market of the same venue, for strategies that trade several instruments at once.
SECOND_INSTRUMENT_ID = "ETHUSDT-PERP.BINANCE"
ACCOUNT_ID = "BINANCE-SIM001"

DEFAULT_STATE: dict[str, Any] = {
    "connect": "ok",          # ok | fail
    "connected": "yes",       # yes | no: an established connection drops while "no"
    "reports": "ok",          # ok | fail
    "on_submit": "accept",    # accept | reject | drop | fill
    "on_submit_for": {},      # instrument id -> behaviour, where it differs from on_submit
    "fill_ratio": "1",
    "price": "50000",
    "prices": {SECOND_INSTRUMENT_ID: "3000"},  # instrument id -> price, where it differs from price
    "account_uid": "sim-account-1",
    "balance": "10000",
    "next_id": 1,
    "orders": {},
    "fills": [],
    "positions": {},
}


class SimVenueState:
    """Cross-process venue state in ``path``; every access holds an exclusive lock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock_path = self.path.with_suffix(".lock")

    def reset(self, **overrides: Any) -> None:
        with self.edit() as state:
            state.clear()
            state.update(json.loads(json.dumps(DEFAULT_STATE)))
            state.update(overrides)

    @contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            state = json.loads(self.path.read_text()) if self.path.exists() else json.loads(json.dumps(DEFAULT_STATE))
            yield state
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, sort_keys=True))
            temporary.replace(self.path)

    def read(self) -> dict[str, Any]:
        with self.edit() as state:
            return json.loads(json.dumps(state))

    def fill(self, venue_order_id: str, quantity: str | None = None) -> None:
        with self.edit() as state:
            _apply_fill(state, state["orders"][venue_order_id], quantity)

    def place_external(self, side: str, quantity: str, price: str, instrument_id: str = INSTRUMENT_ID) -> str:
        """An order placed outside AlgoRover (e.g. manually on the exchange)."""
        with self.edit() as state:
            return _new_order(state, None, instrument_id, side, "LIMIT", quantity, price, False)["venue_order_id"]

    def set_position(self, quantity: str, instrument_id: str = INSTRUMENT_ID) -> None:
        with self.edit() as state:
            state["positions"][instrument_id] = {"qty": quantity, "avg": _price(state, instrument_id)}


def _price(state: dict, instrument_id: str) -> str:
    return (state.get("prices") or {}).get(instrument_id) or state["price"]


def _new_order(state: dict, client_order_id: str | None, instrument_id: str, side: str, order_type: str,
               quantity: str, price: str | None, reduce_only: bool) -> dict:
    venue_order_id = f"V-{state['next_id']}"
    state["next_id"] += 1
    order = {
        "venue_order_id": venue_order_id, "client_order_id": client_order_id, "instrument_id": instrument_id,
        "side": side, "type": order_type, "qty": quantity, "filled": "0", "price": price,
        "status": "ACCEPTED", "reduce_only": reduce_only,
    }
    state["orders"][venue_order_id] = order
    return order


def _apply_fill(state: dict, order: dict, quantity: str | None) -> dict:
    remaining = Decimal(order["qty"]) - Decimal(order["filled"])
    amount = remaining if quantity is None else min(Decimal(quantity), remaining)
    if amount <= 0:
        raise ValueError("order has nothing left to fill")
    price = order["price"] or _price(state, order["instrument_id"])
    previous = Decimal(order["filled"])
    order["filled"] = str(previous + amount)
    order["status"] = "FILLED" if Decimal(order["filled"]) == Decimal(order["qty"]) else "PARTIALLY_FILLED"
    average = Decimal(order.get("avg_px") or price)
    order["avg_px"] = str((average * previous + Decimal(price) * amount) / Decimal(order["filled"]))
    fill = {
        "trade_id": f"T-{state['next_id']}", "venue_order_id": order["venue_order_id"],
        "client_order_id": order["client_order_id"], "instrument_id": order["instrument_id"],
        "side": order["side"], "qty": str(amount), "px": price,
    }
    state["next_id"] += 1
    state["fills"].append(fill)
    position = state["positions"].setdefault(order["instrument_id"], {"qty": "0", "avg": price})
    signed = amount if order["side"] == "BUY" else -amount
    position["qty"] = str(Decimal(position["qty"]) + signed)
    position["avg"] = price
    return fill


class SimExecClientConfig(LiveExecClientConfig, frozen=True, kw_only=True):
    state_path: str


class SimExecClient(MockLiveExecutionClient):
    """Execution client whose venue is ``SimVenueState``."""

    def __init__(self, loop, msgbus, cache, clock, config: SimExecClientConfig) -> None:
        super().__init__(
            loop=loop, client_id=ClientId(VENUE), venue=Venue(VENUE), account_type=AccountType.MARGIN,
            base_currency=USDT, instrument_provider=InstrumentProvider(), msgbus=msgbus, cache=cache, clock=clock,
            oms_type=OmsType.NETTING,
        )
        self.venue_state = SimVenueState(Path(config.state_path))
        self._set_account_id(AccountId(ACCOUNT_ID))

    def connect(self) -> None:
        state = self.venue_state.read()
        if state["connect"] != "ok":
            self._log.error("sim venue: connection refused")
            return
        for instrument in (TestInstrumentProvider.btcusdt_perp_binance(), TestInstrumentProvider.ethusdt_perp_binance()):
            if self._cache.instrument(instrument.id) is None:
                self._cache.add_instrument(instrument)
        balance = Money(Decimal(state["balance"]), USDT)
        self.generate_account_state(
            balances=[AccountBalance(balance, Money(0, USDT), balance)], margins=[], reported=True,
            ts_event=self._clock.timestamp_ns(),
        )
        self._set_connected(True)
        self._watch = self._loop.create_task(self._watch_connection())

    async def _watch_connection(self) -> None:
        """Drop and restore the established connection as the test edits ``connected``."""
        import asyncio

        while True:
            await asyncio.sleep(0.2)
            wanted = self.venue_state.read().get("connected", "yes") == "yes"
            if wanted != self.is_connected:
                self._set_connected(wanted)

    def disconnect(self) -> None:
        watch = getattr(self, "_watch", None)
        if watch is not None:
            watch.cancel()
        self._set_connected(False)

    def account_uid(self) -> str:
        return self.venue_state.read()["account_uid"]

    def submit_order(self, command) -> None:
        self.commands.append(command)
        order = command.order
        now = self._clock.timestamp_ns()
        self.generate_order_submitted(command.strategy_id, order.instrument_id, order.client_order_id, now)
        with self.venue_state.edit() as state:
            behaviour = (state.get("on_submit_for") or {}).get(str(order.instrument_id), state["on_submit"])
            if behaviour == "reject":
                self.generate_order_rejected(command.strategy_id, order.instrument_id, order.client_order_id,
                                             "sim venue rejected", now)
                return
            price = str(order.price) if order.has_price else None
            placed = _new_order(state, str(order.client_order_id), str(order.instrument_id), order.side_string(),
                                "LIMIT" if order.order_type == OrderType.LIMIT else "MARKET", str(order.quantity), price,
                                bool(order.is_reduce_only))
            fill = None
            if behaviour == "fill" or order.order_type == OrderType.MARKET:
                ratio = Decimal(state["fill_ratio"])
                fill = _apply_fill(state, placed, str(Decimal(placed["qty"]) * ratio))
        if behaviour == "drop":
            return  # Accepted by the venue, acknowledgement lost.
        venue_order_id = VenueOrderId(placed["venue_order_id"])
        self.generate_order_accepted(command.strategy_id, order.instrument_id, order.client_order_id, venue_order_id, now)
        if fill is not None:
            self._emit_fill(command.strategy_id, order, venue_order_id, fill)

    def _emit_fill(self, strategy_id, order, venue_order_id, fill: dict) -> None:
        self.generate_order_filled(
            strategy_id, order.instrument_id, order.client_order_id, venue_order_id, None, TradeId(fill["trade_id"]),
            order.side, order.order_type, Quantity.from_str(fill["qty"]), Price.from_str(fill["px"]), USDT,
            Money(0, USDT), LiquiditySide.TAKER, self._clock.timestamp_ns(),
        )

    def cancel_order(self, command) -> None:
        self.commands.append(command)
        now = self._clock.timestamp_ns()
        venue_order_id = str(getattr(command, "venue_order_id", None) or "")
        with self.venue_state.edit() as state:
            # Like real adapters, cancel by venue order id when known (orders placed outside
            # AlgoRover have no client order id at the venue).
            match = state["orders"].get(venue_order_id) or next(
                (o for o in state["orders"].values() if o["client_order_id"] == str(command.client_order_id)), None)
            if match is None or match["status"] not in {"ACCEPTED", "PARTIALLY_FILLED"}:
                return
            match["status"] = "CANCELED"
        self.generate_order_canceled(command.strategy_id, command.instrument_id, command.client_order_id,
                                     VenueOrderId(match["venue_order_id"]), now)

    def cancel_all_orders(self, command) -> None:
        self.commands.append(command)
        for order in self._cache.orders_open(instrument_id=command.instrument_id, strategy_id=command.strategy_id):
            self.cancel_order(type("Cancel", (), {
                "client_order_id": order.client_order_id, "instrument_id": order.instrument_id,
                "strategy_id": order.strategy_id,
            })())

    def _check_reports(self) -> dict:
        state = self.venue_state.read()
        if state["reports"] != "ok":
            raise ConnectionError("sim venue: report transport unavailable")
        return state

    def _order_report(self, order: dict) -> OrderStatusReport:
        now = self._clock.timestamp_ns()
        return OrderStatusReport(
            account_id=AccountId(ACCOUNT_ID), instrument_id=InstrumentId.from_str(order["instrument_id"]),
            venue_order_id=VenueOrderId(order["venue_order_id"]),
            order_side=OrderSide.BUY if order["side"] == "BUY" else OrderSide.SELL,
            order_type=OrderType.LIMIT if order["type"] == "LIMIT" else OrderType.MARKET,
            time_in_force=TimeInForce.GTC, order_status=OrderStatus[order["status"]],
            quantity=Quantity.from_str(order["qty"]), filled_qty=Quantity.from_str(order["filled"]),
            report_id=UUID4(), ts_accepted=now, ts_last=now, ts_init=now,
            client_order_id=ClientOrderId(order["client_order_id"]) if order["client_order_id"] else None,
            price=Price.from_str(order["price"]) if order["price"] else None,
            avg_px=Decimal(order["avg_px"]) if order.get("avg_px") and Decimal(order["filled"]) > 0 else None,
            reduce_only=order["reduce_only"],
        )

    async def generate_order_status_report(self, command) -> OrderStatusReport | None:
        state = self._check_reports()
        wanted_client = str(command.client_order_id) if command.client_order_id else None
        wanted_venue = str(command.venue_order_id) if command.venue_order_id else None
        for order in state["orders"].values():
            if (wanted_client and order["client_order_id"] == wanted_client) or (wanted_venue and order["venue_order_id"] == wanted_venue):
                return self._order_report(order)
        return None

    async def generate_order_status_reports(self, command) -> list[OrderStatusReport]:
        state = self._check_reports()
        orders = state["orders"].values()
        if getattr(command, "open_only", False):
            orders = [o for o in orders if o["status"] in {"ACCEPTED", "PARTIALLY_FILLED"}]
        return [self._order_report(order) for order in orders]

    async def generate_fill_reports(self, command) -> list[FillReport]:
        state = self._check_reports()
        now = self._clock.timestamp_ns()
        return [FillReport(
            account_id=AccountId(ACCOUNT_ID), instrument_id=InstrumentId.from_str(fill["instrument_id"]),
            venue_order_id=VenueOrderId(fill["venue_order_id"]), trade_id=TradeId(fill["trade_id"]),
            order_side=OrderSide.BUY if fill["side"] == "BUY" else OrderSide.SELL,
            last_qty=Quantity.from_str(fill["qty"]), last_px=Price.from_str(fill["px"]), commission=Money(0, USDT),
            liquidity_side=LiquiditySide.TAKER, report_id=UUID4(), ts_event=now, ts_init=now,
            client_order_id=ClientOrderId(fill["client_order_id"]) if fill["client_order_id"] else None,
        ) for fill in state["fills"]]

    async def generate_position_status_reports(self, command) -> list[PositionStatusReport]:
        state = self._check_reports()
        now = self._clock.timestamp_ns()
        reports = []
        for instrument_id, position in state["positions"].items():
            quantity = Decimal(position["qty"])
            side = PositionSide.FLAT if quantity == 0 else PositionSide.LONG if quantity > 0 else PositionSide.SHORT
            reports.append(PositionStatusReport(
                account_id=AccountId(ACCOUNT_ID), instrument_id=InstrumentId.from_str(instrument_id), position_side=side,
                quantity=Quantity.from_str(str(abs(quantity))), report_id=UUID4(), ts_last=now, ts_init=now,
                avg_px_open=Decimal(position["avg"]),
            ))
        return reports


class SimExecClientFactory(LiveExecClientFactory):
    @staticmethod
    def create(loop, name, config: SimExecClientConfig, msgbus, cache, clock) -> SimExecClient:
        return SimExecClient(loop=loop, msgbus=msgbus, cache=cache, clock=clock, config=config)
