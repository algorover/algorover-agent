"""Account thaw after dYdX demo recovered fills are recorded: clears the pending marker when the account is flat with no active orders.

External fills (e.g. the user closing the position manually on the venue) and funding are recorded only as
diagnostics; they are not attributed to the strategy and do not block the thaw.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover_core.trading.states import INTENT_TERMINAL
from algorover.trading_engine.store import account as account_store

_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELED", "BEST_EFFORT_CANCELED"})
_ROUNDS = 3
_ROUND_INTERVAL = 60
_MAX_RESPONSE_AGE = 5
_MAX_EXTERNAL_FILLS = 50


def _signed(side: Any, quantity: Any) -> Decimal:
    value = Decimal(str(quantity))
    if not value.is_finite() or value <= 0 or side not in {"BUY", "SELL"}:
        raise ValueError("invalid_fill")
    return value if side == "BUY" else -value


def evaluate_thaw(local_trade_ids: set[str], rounds: list[dict[str, Any]], fingerprint: str) -> tuple[str | None, dict[str, Any]]:
    """Return (blocking reason or None, diagnostics); a read-only comparison that does not modify the ledger."""
    try:
        if not isinstance(rounds, list) or len(rounds) != _ROUNDS:
            return "rounds_incomplete", {}
        previous_height = previous_checked = None
        fill_sets = []
        for round_ in rounds:
            address, subaccount = round_["address"], round_["subaccount_number"]
            height, age, checked = round_["indexer_height"], round_["age"], round_["checked_at_ns"]
            if (not isinstance(address, str) or type(subaccount) is not int or not 0 <= subaccount <= 127
                    or hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest() != fingerprint):
                return "account_identity_mismatch", {}
            if (type(height) is not int or height <= 0 or type(checked) is not int
                    or (age is not None and (type(age) is not int or not 0 <= age <= _MAX_RESPONSE_AGE))
                    or (previous_height is not None and height <= previous_height)
                    or (previous_checked is not None and checked - previous_checked < _ROUND_INTERVAL * 1_000_000_000)):
                return "indexer_unverified", {}
            previous_height, previous_checked = height, checked
            # A missing positions field cannot be treated as flat.
            if not isinstance(round_["positions"], list):
                return "positions_unknown", {}
            if round_["positions"]:
                return "account_not_flat", {}
            for order in round_["orders"]:
                status = order.get("status")
                if status not in _TERMINAL_ORDER_STATUSES:
                    return "open_orders", {}
                # A best-effort cancel of a short-term order can no longer fill only once the chain height has passed goodTilBlock.
                if status == "BEST_EFFORT_CANCELED" and not (
                        type(order.get("good_til_block")) is int and order["good_til_block"] < height):
                    return "open_orders", {}
            fill_sets.append(tuple(round_["fill_ids"]))
        if not fill_sets[0] == fill_sets[1] == fill_sets[2]:
            return "fills_changed", {}

        last = rounds[-1]
        local_net: dict[str, Decimal] = {}
        remote_net: dict[str, Decimal] = {}
        external = []
        for fill in last["fills"]:
            instrument = fill["instrument_id"]
            signed = _signed(fill["side"], fill["quantity"])
            remote_net[instrument] = remote_net.get(instrument, Decimal(0)) + signed
            if fill["trade_id"] in local_trade_ids:
                local_net[instrument] = local_net.get(instrument, Decimal(0)) + signed
            else:
                external.append({key: fill.get(key) for key in
                                 ("trade_id", "instrument_id", "venue_order_id", "side", "quantity", "price", "ts_event_ns")})
        external.sort(key=lambda item: item["ts_event_ns"] or 0)
        diagnostics: dict[str, Any] = {
            "indexer_height": last["indexer_height"],
            "local_net_qty": {key: str(value) for key, value in sorted(local_net.items())},
            "remote_net_qty": {key: str(value) for key, value in sorted(remote_net.items())},
            "external_fill_count": len(external),
            "external_fills": external[-_MAX_EXTERNAL_FILLS:],
            "funding": _funding_diagnostics(last.get("funding")),
        }
        return None, diagnostics
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return "evidence_invalid", {}


def _funding_diagnostics(funding: Any) -> dict[str, Any]:
    """Funding is only summarized as diagnostics; a malformed format is recorded as unknown."""
    try:
        payments = funding["payments"] if isinstance(funding, dict) else None
        if not isinstance(payments, list):
            return {"status": "unknown"}
        total = sum((Decimal(str(item["payment"])) for item in payments), Decimal(0))
        if not total.is_finite():
            return {"status": "unknown"}
        return {"status": "recorded", "payment_count": len(payments), "payment_total": str(total)}
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return {"status": "unknown"}


async def thaw_after_recovery(engine: Any, fingerprint: str, observer: Any,
                              capture_account: Callable[[], Awaitable[dict[str, Any]]], *,
                              clock: Callable[[], float] = time.monotonic,
                              sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, str]:
    """Sample three rounds while holding the recovery account lock; clear the pending marker when the account is flat, has no active orders and the private stream is unchanged."""
    pending = lambda reason: {"status": "account_pending", "reason": reason}
    if engine.node is not None:
        return pending("node_started")
    cursor = await asyncio.wait_for(observer.barrier(), timeout=5)
    if (not isinstance(cursor, tuple) or len(cursor) != 2
            or any(type(value) is not int or value < 0 for value in cursor)):
        return pending("stream_unavailable")
    rounds = []
    last_at = None
    for index in range(_ROUNDS):
        if index:
            await sleep(_ROUND_INTERVAL)
        at = clock()
        if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
            return pending("sampling_clock_invalid")
        if last_at is not None and at - last_at < _ROUND_INTERVAL:
            return pending("sampling_interval_short")
        if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
            return pending("stream_changed")
        rounds.append(await asyncio.wait_for(capture_account(), timeout=30))
        if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
            return pending("stream_changed")
        last_at = at
    with recovery_journal_access(engine):
        local_ids = {row["trade_id"] for row in engine.journal.query_all("SELECT trade_id FROM fills WHERE venue='DYDX'")}
    reason, diagnostics = evaluate_thaw(local_ids, rounds, fingerprint)
    if reason is not None:
        return pending(reason)
    if await asyncio.wait_for(observer.barrier(), timeout=5) != cursor:
        return pending("stream_changed")
    with recovery_journal_access(engine):
        with engine.journal.transaction() as tx:
            if engine._stopping.is_set() or engine.node is not None or tx.meta("venue_account_id") != fingerprint:
                return pending("account_unavailable")
            markers = tx.all("SELECT key FROM meta WHERE key LIKE 'dydx_recovery_pending:%'")
            marks = ",".join("?" for _ in INTENT_TERMINAL)
            if (len(markers) != 1
                    or tx.one(f"SELECT 1 FROM intents WHERE state NOT IN ({marks}) LIMIT 1", tuple(INTENT_TERMINAL))
                    or tx.one("SELECT 1 FROM meta WHERE key LIKE 'dydx_pending_operation:%' LIMIT 1")):
                raise JournalUnavailable("dYdX thaw journal state changed")
            # External fills are not written to the fills table, so they are not attributed to the strategy instance; they are registered as seen history, and later baselines treat them as external tombstones.
            raw_history = tx.meta("dydx_history_seen")
            history = json.loads(raw_history) if raw_history else None
            if history is not None and (history.get("fingerprint") != fingerprint
                                        or history.get("chain_id") != "dydx-testnet-4"
                                        or not isinstance(history.get("fill_ids"), list)):
                raise JournalUnavailable("dYdX thaw history identity mismatch")
            seen = set(history["fill_ids"]) if history else set()
            seen.update(fill["trade_id"] for fill in diagnostics["external_fills"])
            if diagnostics["external_fill_count"] > len(diagnostics["external_fills"]):
                # The diagnostics keep only the most recent few; the history registration must cover every external fill.
                seen.update(trade_id for trade_id in rounds[-1]["fill_ids"] if trade_id not in local_ids)
            tx.set_meta("dydx_history_seen", json.dumps({"fingerprint": fingerprint, "chain_id": "dydx-testnet-4",
                                                         "fill_ids": sorted(seen)}, sort_keys=True))
            # The account is verified flat: the net position of the backfilled fills has been offset by external fills, so mark it as booked just as normal reconciliation would.
            tx.execute("UPDATE intents SET reconciled_filled = filled_quantity WHERE reconciled_filled != filled_quantity")
            account_store.delete_meta(tx, markers[0]["key"])
            tx.emit("dydx.recovery.account_thawed", markers[0]["key"].split(":", 1)[1], diagnostics)
    return {"status": "thawed", "reason": "account_flat_verified"}
