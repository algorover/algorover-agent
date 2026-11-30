"""What each strategy instance has at the venue (docs/architecture/design/04 section 3.4). Pure logic.

Lives in the Host–Live contract package because both the account engine and the product (which reads
an engine's snapshot before a strategy package is removed) must answer this the same way.

The one place that answers "what does this instance still have at the exchange": its open
orders that can increase exposure (opening), its open reduce-only orders (protective:
stops and take-profits) and the positions it owns. Stops, deletion, account rebinding and
``needs_node`` all read it, so they cannot disagree about what is left behind.

``closing`` is the part of ``protective`` the platform sent to close the instance's
positions and the venue accepted (a closed session holds a market order until it opens).

Orders are attributed by the journaled intent of their client order id, so an instance
whose strategy is not declared in the current node (pending after an engine restart, or
failed) still owns its orders. A position is the instance's while its exposure is
``owned`` by it, or ``syncing`` with it as the last owner (after an engine restart, before
the first reconciliation). On a spot venue that reports no positions, the instance's position
is what its own fills bought and it still holds (``spot_holdings``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

# Intent states whose order may still be open at the venue (unresolved: not known yet).
OPEN_INTENT_STATES = frozenset({"new", "submitting", "accepted", "partially_filled", "unresolved"})
# Intent states of a platform close order the venue has accepted and not yet filled.
CLOSING_INTENT_STATES = frozenset({"accepted", "partially_filled"})
STOP_POLICIES = ("keep", "flatten")


@dataclass(frozen=True)
class Footprint:
    """One instance's (or the platform's) open orders and positions at the venue."""

    opening: Mapping[str, frozenset[str]] = field(default_factory=dict)      # instrument -> client order ids
    protective: Mapping[str, frozenset[str]] = field(default_factory=dict)   # instrument -> client order ids
    positions: Mapping[str, str] = field(default_factory=dict)               # instrument -> signed quantity
    closing: Mapping[str, frozenset[str]] = field(default_factory=dict)      # instrument -> client order ids

    @property
    def opening_orders(self) -> frozenset[str]:
        return frozenset(order for orders in self.opening.values() for order in orders)

    @property
    def protective_orders(self) -> frozenset[str]:
        return frozenset(order for orders in self.protective.values() for order in orders)

    @property
    def closing_orders(self) -> frozenset[str]:
        return frozenset(order for orders in self.closing.values() for order in orders)

    @property
    def empty(self) -> bool:
        return not self.opening and not self.protective and not self.positions

    def satisfies(self, policy: str) -> bool:
        """Whether a stop with ``policy`` has nothing left to do: keep leaves no order that can
        open exposure and no platform close order (it would close the kept position); flatten
        leaves no order and no position."""
        if policy not in STOP_POLICIES:
            raise ValueError(f"unknown stop policy {policy!r}")
        return (not self.opening and not self.closing) if policy == "keep" else self.empty

    @property
    def close_pending(self) -> bool:
        """The venue holds the close orders and nothing else is left to do: no order of the strategy
        is open, and every position has a platform close order the venue accepted. A stop that
        flattens is complete then; the orders fill when the venue trades again."""
        return (bool(self.closing) and not self.opening and self.protective_orders == self.closing_orders
                and all(instrument in self.closing for instrument in self.positions))

    @property
    def instruments(self) -> frozenset[str]:
        return frozenset(self.opening) | frozenset(self.protective) | frozenset(self.positions)


EMPTY = Footprint()


def _quantity(value: Any) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def spot_base_currency(instrument_id: str) -> str:
    """The coin of a spot pair spelled ``<BASE>-<QUOTE>.<VENUE>`` (Upbit, Bithumb): ``USDT-KRW.UPBIT`` -> USDT."""
    return instrument_id.rsplit(".", 1)[0].split("-", 1)[0].upper()


def _moment(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def spot_holdings(fills: Iterable[Mapping[str, Any]], wallet: Mapping[str, Decimal] | None,
                  wallet_at: str | None = None) -> dict[str, dict[str, str]]:
    """What each instance bought on a spot venue that reports no positions and still holds (EP-557).

    A spot wallet has balances, not positions, so the venue cannot tell which coins an instance
    bought. Its own fills can: buys minus sells, never below zero. Coins that were already in the
    wallet are no instance's, so a stop never sells them (ADR 0024). ``wallet`` maps a currency to
    its total in the account read taken at ``wallet_at`` and caps the claim when that read is newer
    than every fill of the coin: coins sold or moved outside the platform are not claimed again, and
    instances holding the same coin share what is there in instance order. An older read predates a
    fill (a buy it has not seen would be capped away), so the fills are claimed as they are, as they
    are without any read; the sell itself never exceeds the free balance read when it is sent.
    Returns instance id -> instrument -> quantity, only for quantities above zero.
    """
    net: dict[tuple[str, str], Decimal] = {}
    last_fill: dict[str, datetime] = {}
    for fill in fills:
        instance_id = fill.get("instance_id")
        if not instance_id:
            continue
        key = (str(instance_id), str(fill["instrument_id"]))
        quantity = _quantity(fill.get("quantity"))
        net[key] = net.get(key, Decimal(0)) + (quantity if str(fill.get("side")).upper() == "BUY" else -quantity)
        moment = _moment(fill.get("ts_event"))
        coin = spot_base_currency(key[1])
        if moment is not None and (coin not in last_fill or moment > last_fill[coin]):
            last_fill[coin] = moment
    read_at = _moment(wallet_at)
    left = dict(wallet) if wallet is not None and read_at is not None else None
    held: dict[str, dict[str, str]] = {}
    for (instance_id, instrument), quantity in sorted(net.items()):
        coin = spot_base_currency(instrument)
        if left is not None and (coin not in last_fill or read_at > last_fill[coin]):
            quantity = min(quantity, left.get(coin, Decimal(0)))
            if quantity > 0:
                left[coin] = left.get(coin, Decimal(0)) - quantity
        if quantity > 0:
            held.setdefault(instance_id, {})[instrument] = str(quantity)
    return held


def footprints(intents: Iterable[Mapping[str, Any]], exposures: Iterable[Mapping[str, Any]],
               holdings: Mapping[str, Mapping[str, str]] | None = None) -> dict[str | None, Footprint]:
    """Footprints keyed by instance id; ``None`` holds platform intents and unowned positions.

    ``intents`` may contain terminal ones (they are ignored); ``exposures`` are the journal's
    exposure rows; ``holdings`` are spot holdings on a venue that reports no positions
    (``spot_holdings``). Instances without anything at the venue are absent (use ``EMPTY``).
    """
    opening: dict[str | None, dict[str, set[str]]] = {}
    protective: dict[str | None, dict[str, set[str]]] = {}
    positions: dict[str | None, dict[str, str]] = {}
    closing: dict[str | None, dict[str, set[str]]] = {}
    for intent in intents:
        if intent.get("state") not in OPEN_INTENT_STATES:
            continue
        owner = intent.get("instance_id") or None
        target = protective if intent.get("reduce_only") else opening
        target.setdefault(owner, {}).setdefault(str(intent["instrument_id"]), set()).add(str(intent["client_order_id"]))
        if intent.get("reduce_only") and intent.get("origin") == "platform" and intent.get("state") in CLOSING_INTENT_STATES:
            closing.setdefault(owner, {}).setdefault(str(intent["instrument_id"]), set()).add(str(intent["client_order_id"]))
    for exposure in exposures:
        quantity = _quantity(exposure.get("position_qty"))
        if quantity == 0:
            continue
        state = exposure.get("state")
        if state in {"owned", "syncing"} and exposure.get("instance_id"):
            owner: str | None = str(exposure["instance_id"])
        elif state in {"unattributed", "syncing"}:
            owner = None
        else:
            continue
        positions.setdefault(owner, {})[str(exposure["instrument_id"])] = str(quantity)
    for instance_id, held in (holdings or {}).items():
        for instrument, quantity in held.items():
            positions.setdefault(instance_id, {}).setdefault(instrument, quantity)
    result: dict[str | None, Footprint] = {}
    for owner in set(opening) | set(protective) | set(positions):
        result[owner] = Footprint(
            {instrument: frozenset(ids) for instrument, ids in opening.get(owner, {}).items()},
            {instrument: frozenset(ids) for instrument, ids in protective.get(owner, {}).items()},
            dict(positions.get(owner, {})),
            {instrument: frozenset(ids) for instrument, ids in closing.get(owner, {}).items()})
    return result
