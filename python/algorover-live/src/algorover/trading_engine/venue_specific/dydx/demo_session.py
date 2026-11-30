"""Account baseline and persistent order identity for a dYdX testnet session; does not apply to other accounts."""

from __future__ import annotations

from contextlib import contextmanager
from collections import Counter
import base64
import binascii
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, Inexact, InvalidOperation, localcontext
import hashlib
import asyncio
import json
import logging
import time
from pathlib import Path
import sqlite3
from typing import Any
from uuid import UUID, uuid5

from algorover.venues.capabilities import capabilities
from algorover_core.trading.states import INTENT_TERMINAL, now_iso
from algorover.trading_engine.venue_specific.dydx.client_ids import (
    DydxClientIdError,
    DydxClientIdStore,
    default_store_root,
)
from algorover.trading_engine.app.operations import FLATTEN_RECONCILE_WAIT
from algorover.trading_engine.rules.reconcile import Snapshot, resolve_absence
from algorover.trading_engine.store import account as account_store
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import instances as instances_store
from algorover.trading_engine.store import intents as intents_store
from algorover_core.trading.accounts import DEMO

LOGGER = logging.getLogger(__name__)


def _declined(reason: str) -> bool:
    LOGGER.warning("dYdX baseline declined: %s", reason)
    return False


_last_rejection: dict[str, Any] = {"reason": None, "at": 0.0}


def _rejected(reason: str, detail: str = "") -> bool:
    """An account verification rejection point logs only the fixed source location; the same reason is logged at most once per 10 seconds so the probe path does not flood the log."""
    label = f"{reason}:{detail}" if detail else reason
    now = time.monotonic()
    if _last_rejection["reason"] != label or now - _last_rejection["at"] >= 10:
        _last_rejection.update(reason=label, at=now)
        LOGGER.warning("dYdX account verification rejected: %s", label)
    return False


def _retry(reason: str) -> str:
    _rejected(reason)
    return "retry"

def _record_verification(engine: Any, kind: str, payload: dict[str, Any]) -> None:
    """For diagnostics: save the raw input of the account verification and a copy of the journal at that time for offline replay; a failure does not affect the trading path."""
    try:
        now = time.monotonic()
        if now - _last_recording["at"] < 30:
            return
        _last_recording["at"] = now
        folder = Path(engine.journal.path).parent / "dydx-verify-recordings"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        existing = sorted(folder.glob("*.json"))
        if len(existing) >= 20:
            return
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{kind}"
        (folder / f"{stamp}.json").write_text(json.dumps(payload, default=str, sort_keys=True, indent=1))
        source = sqlite3.connect(f"file:{engine.journal.path}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(folder / f"{stamp}.sqlite3")
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
    except Exception as error:  # noqa: BLE001 - the diagnostic recording must not affect the verification result
        LOGGER.warning("dYdX verification recording failed: %s", type(error).__name__)


_last_recording: dict[str, float] = {"at": 0.0}


def _native_prepared_order_type() -> type:
    """Load the real native prepared-order handle lazily; other venues need not load dYdX types."""
    from nautilus_trader.core import nautilus_pyo3
    return nautilus_pyo3.DydxPreparedMarketOrder


def _valid_native_prepared_order(details: dict[str, Any], prepared: object) -> bool:
    """Verify that the same unconsumed native handle returns the complete Order, with no signed transaction or key."""
    try:
        encoded = details["order_proto_base64"]
        if type(prepared) is not _native_prepared_order_type() or not isinstance(encoded, str):
            return False
        if not encoded or len(encoded) > 5464:
            return False
        raw = base64.b64decode(encoded, validate=True)
        return (0 < len(raw) <= 4096 and base64.b64encode(raw).decode("ascii") == encoded
                and prepared.details() == details)
    except (AttributeError, ImportError, TypeError, ValueError, binascii.Error, RuntimeError):
        return False


def _prepared_amounts_match(details: dict[str, Any]) -> bool:
    """Independently re-check the prepared proto's price, quantity and IOC in Indexer units."""
    try:
        atomic = details["atomic_resolution"]
        quantum_exponent = details["quantum_conversion_exponent"]
        if (type(atomic) is not int or type(quantum_exponent) is not int
                or not -40 <= atomic <= 40 or not -40 <= quantum_exponent <= 40
                or type(details["time_in_force"]) is not int or details["time_in_force"] != 1
                or type(details["quantums"]) is not int or type(details["subticks"]) is not int
                or details["quantums"] <= 0 or details["subticks"] <= 0):
            return False
        with localcontext() as context:
            context.prec = 80
            size = Decimal(details["quantums"]).scaleb(atomic)
            price = Decimal(details["subticks"]).scaleb(quantum_exponent - 6 - atomic)
            return (Decimal(str(details["size"])) == size == Decimal(str(details["quantity"]))
                    and Decimal(str(details["price"])) == price and price > 0 and size > 0)
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return False


def _complete_persisted_prepared(details: dict[str, Any]) -> bool:
    """When re-reading a persisted prepared order, check field completeness and the original Order encoding; no broadcastable handle is restored."""
    fields = {"account_address", "subaccount_number", "instrument_id", "client_order_id", "client_metadata",
              "order_flags", "submission_block_height", "good_til_block", "clob_pair_id", "side", "quantums",
              "subticks", "quantity", "reduce_only", "price", "size", "atomic_resolution",
              "quantum_conversion_exponent", "time_in_force", "order_proto_base64"}
    try:
        encoded = details["order_proto_base64"]
        if set(details) != fields or not isinstance(encoded, str) or not 0 < len(encoded) <= 5464:
            return False
        raw = base64.b64decode(encoded, validate=True)
        return (0 < len(raw) <= 4096 and base64.b64encode(raw).decode("ascii") == encoded
                and type(details["submission_block_height"]) is int and details["submission_block_height"] > 0
                and type(details["good_til_block"]) is int
                and details["good_til_block"] == details["submission_block_height"] + 40
                and details["good_til_block"] <= 0xFFFFFFFF and type(details["order_flags"]) is int
                and details["order_flags"] == 0 and _prepared_amounts_match(details))
    except (AttributeError, KeyError, TypeError, ValueError, binascii.Error):
        return False


def _position_decimal(value: Any) -> Decimal:
    """Use the same bounded quantity range as fill booking, so that high-precision reconciliation is not rounded."""
    raw = str(value)
    if len(raw) > 256:
        raise ValueError("position quantity too long")
    result = Decimal(raw)
    if (not result.is_finite() or len(result.as_tuple().digits) > 256
            or not -256 <= result.adjusted() <= 256):
        raise ValueError("invalid position quantity")
    return result


def _account_signature(account: dict[str, Any]) -> tuple[Any, ...] | None:
    """Record only the account assets and net positions that can be compared exactly; equity changes caused by market moves are not taken for trades."""
    try:
        def signed_rows(rows: object, keys: tuple[str, ...], *, funding: bool = False) -> tuple[Any, ...]:
            if not isinstance(rows, list) or len(rows) > 1000:
                raise ValueError("invalid account rows")
            result = []
            for row in rows:
                if not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key] for key in keys):
                    raise ValueError("invalid account identity")
                size = _position_decimal(row["size"]) if funding else Decimal(str(row["size"]))
                if (not size.is_finite() or (not funding and size < 0)
                        or (funding and (row["status"] != "OPEN"
                            or not ((row["side"] == "LONG" and size > 0)
                                    or (row["side"] == "SHORT" and size < 0))))):
                    raise ValueError("invalid account quantity")
                values = tuple(row[key] for key in keys) + (size,)
                if funding:
                    # The effect of funding may show up in equity; it cannot be ignored as an ordinary market move.
                    raw_funding = row.get("net_funding")
                    if not isinstance(raw_funding, str) or not raw_funding:
                        raise ValueError("funding evidence unavailable")
                    amount = Decimal(raw_funding)
                    if not amount.is_finite():
                        raise ValueError("invalid funding evidence")
                    values += (amount,)
                result.append(values)
            if len({entry[0] for entry in result}) != len(result):
                raise ValueError("duplicate account identity")
            return tuple(sorted(result))

        address, subaccount = account["address"], account["subaccount_number"]
        if not isinstance(address, str) or not address or type(subaccount) is not int or not 0 <= subaccount <= 127:
            return None
        equity, free = Decimal(str(account["equity"])), Decimal(str(account["free_collateral"]))
        if not equity.is_finite() or not free.is_finite():
            return None
        return (address, subaccount, signed_rows(account["asset_positions"], ("asset_id", "symbol", "side")),
                signed_rows(account["open_positions"], ("market", "status", "side"), funding=True))
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
        return None


def _mixed_account_evidence(anchor: tuple[Any, ...], account: dict[str, Any], event: dict[str, Any]) -> bool:
    """A funds change must have a real absolute value from the private stream; position changes are explained separately, fill by fill, from the journal."""
    current = _account_signature(account)
    if current is None or current[:2] != anchor[:2]:
        return False
    old_assets = {entry[0]: entry for entry in anchor[2]}
    new_assets = {entry[0]: entry for entry in current[2]}
    changes = {key for key in old_assets.keys() | new_assets.keys() if old_assets.get(key) != new_assets.get(key)}
    updates = {item.get("asset_id") for item in event["asset_updates"] if isinstance(item, dict)}
    if not changes <= updates:
        return False
    old_funding = {entry[0]: entry[-1] for entry in anchor[3]}
    new_funding = {entry[0]: entry[-1] for entry in current[3]}
    # After a close, REST no longer carries the position's funding; when it cannot be proven that nothing was missed in between, stay pending.
    if not old_funding.keys() <= new_funding.keys():
        return False
    return all(value == old_funding.get(market, Decimal(0)) for market, value in new_funding.items())


def _same_dydx_commission(left: Any, right: Any) -> bool:
    """Commission amounts are compared as exact decimals; a negative value means a rebate, and the currency must be USDC."""
    try:
        if not isinstance(left, str) or not isinstance(right, str):
            return False
        first, second = left.split(), right.split()
        if len(first) != 2 or len(second) != 2 or first[1] != "USDC" or second[1] != "USDC":
            return False
        a, b = Decimal(first[0]), Decimal(second[0])
        return a.is_finite() and b.is_finite() and a == b
    except (ValueError, InvalidOperation):
        return False


def _anchor_history_digest(ids: Any) -> str | None:
    """Bind the complete fill tombstones as of the anchor; duplicates, invalid values or exceeding the pagination limit all make it unrecoverable."""
    if (not isinstance(ids, list) or len(ids) > 26000
            or any(not isinstance(value, str) or not value or len(value) > 256 for value in ids)
            or len(set(ids)) != len(ids)):
        return None
    return hashlib.sha256(json.dumps(sorted(ids), separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _anchor_record(account: dict[str, Any], fingerprint: str, cursor: tuple[int, int],
                   source: str, history_ids: Any) -> tuple[str, tuple[Any, ...]] | None:
    """Build a bounded account anchor without storing any signing key; returns the JSON and the exact-comparison signature."""
    try:
        if (source not in {"baseline", "reconciled"} or not isinstance(cursor, (tuple, list)) or len(cursor) != 2
                or any(type(value) is not int or value < 0 for value in cursor)
                or type(account.get("indexer_height")) is not int or account["indexer_height"] <= 0
                or type(account.get("checked_at_ns")) is not int or account["checked_at_ns"] < 0):
            return None
        def rows(name: str, fields: tuple[str, ...]) -> list[dict[str, str]]:
            values = account[name]
            if not isinstance(values, list) or len(values) > 1000:
                raise ValueError("invalid anchor rows")
            result = []
            for item in values:
                if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key]
                        or len(item[key]) > 256 for key in fields):
                    raise ValueError("invalid anchor field")
                result.append({key: item[key] for key in fields})
            return result
        wallet, subaccount = account["address"], account["subaccount_number"]
        if (not isinstance(wallet, str) or not wallet or len(wallet) > 256 or type(subaccount) is not int
                or hashlib.sha256(f"{wallet}:{subaccount}".encode("ascii")).hexdigest() != fingerprint):
            return None
        equity, free = account["equity"], account["free_collateral"]
        if not isinstance(equity, str) or not isinstance(free, str) or len(equity) > 256 or len(free) > 256:
            return None
        canonical = {"address": wallet, "subaccount_number": subaccount, "equity": equity, "free_collateral": free,
                     "asset_positions": rows("asset_positions", ("asset_id", "symbol", "side", "size")),
                     "open_positions": rows("open_positions", ("market", "status", "side", "size", "net_funding"))}
        signature = _account_signature(canonical)
        history_digest = _anchor_history_digest(history_ids)
        if signature is None or history_digest is None:
            return None
        record = {"version": 1, "fingerprint": fingerprint, "cursor": list(cursor), "source": source,
                  "indexer_height": account["indexer_height"], "checked_at_ns": account["checked_at_ns"],
                  "history_sha256": history_digest,
                  "account": canonical}
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return (encoded, signature) if len(encoded.encode("utf-8")) <= 262144 else None
    except (AttributeError, KeyError, TypeError, ValueError, UnicodeError):
        return None


def _read_anchor_record(raw: str | None, fingerprint: str, history_ids: Any) -> tuple[dict[str, Any], tuple[Any, ...]] | None:
    """Read the committed versioned anchor; missing, truncated or invalid all stay unrecoverable."""
    try:
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > 262144:
            return None
        record = json.loads(raw)
        if (not isinstance(record, dict) or set(record) != {"version", "fingerprint", "cursor", "source",
                "indexer_height", "checked_at_ns", "history_sha256", "account"} or record["version"] != 1
                or type(record["version"]) is not int or record["fingerprint"] != fingerprint
                or not isinstance(record["account"], dict)):
            return None
        account = {**record["account"], "indexer_height": record["indexer_height"], "checked_at_ns": record["checked_at_ns"]}
        result = _anchor_record(account, fingerprint, record["cursor"], record["source"], history_ids)
        if result is None or json.loads(result[0]) != record:
            return None
        return record, result[1]
    except (AttributeError, KeyError, TypeError, ValueError, UnicodeError):
        return None


class DydxDemoSession:
    """The baseline is staged first and committed after the final verification; the venue and the two local databases do not form an atomic snapshot."""

    def __init__(self, engine: Any, fingerprint: str, client: Any) -> None:
        if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO:
            raise ValueError("dYdX demo session requires a DYDX demo account")
        self.engine = engine
        self.fingerprint = fingerprint
        self.client = client
        self.store: DydxClientIdStore | None = None
        self.evidence: dict[str, Any] | None = None
        self.invalid = False
        self.committed = False
        self.account_frozen = False
        self.gateway: Any = None
        self._prepared_handles: dict[str, object] = {}
        self._pending_account: tuple[dict[str, Any], list[dict[str, Any]], tuple[int, int]] | None = None
        self._verified_account_anchor: tuple[Any, ...] | None = None
        self._absence_proofs: dict[str, dict[str, Any]] = {}
        self._absence_group: dict[str, Any] | None = None
        self._absence_reproof: set[str] = set()
        self._absence_observation_lock = asyncio.Lock()
        self._absence_observation: tuple[tuple[Any, ...], float, list[dict[str, Any]]] | None = None
        self._absence_retry_after = 0.0
        self._absence_monotonic = time.monotonic
        self._absence_last_monotonic: dict[str, float] = {}
        self._candidate_rounds: dict[str, dict[str, Any]] = {}

    def _local_ready(self, tx: Any, *, require_bound: bool, allow_operations: bool = False,
                     allow_stop_operations: bool = False, allow_open: bool = False, absence_local_ids: tuple[str, ...] = (),
                     absence_group: tuple[str, ...] = (), candidate_local_ids: tuple[str, ...] = (),
                     candidate_group: tuple[str, ...] = ()) -> bool:
        bound = tx.meta("venue_account_id")
        if bound != self.fingerprint and (require_bound or bound is not None):
            return False
        marks = ",".join("?" for _ in INTENT_TERMINAL)
        open_clause = " AND state NOT IN ('accepted','partially_filled')" if allow_open else ""
        unresolved_ids = absence_local_ids + candidate_local_ids
        exclusions = ",".join("?" for _ in unresolved_ids)
        absence_clause = f" AND NOT (client_order_id IN ({exclusions}) AND state = 'unresolved')" if exclusions else ""
        params = tuple(INTENT_TERMINAL) + unresolved_ids
        if tx.one(f"SELECT 1 FROM intents WHERE state NOT IN ({marks}){open_clause}{absence_clause} LIMIT 1", params):
            return False
        if tx.one("SELECT 1 FROM meta WHERE key LIKE 'dydx_pending_operation:%' LIMIT 1"):
            return False
        if tx.one("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%' LIMIT 1"):
            # After recovered fills are recorded, the account, funding and private-stream verification must still be completed; a restart cannot bypass it.
            return False
        markers = {row["key"] for row in tx.all("SELECT key FROM meta WHERE key LIKE 'dydx_absence:%' "
                                                 "OR key LIKE 'dydx_absence_pending:%' OR key LIKE 'dydx_terminal_pending:%'")}
        allowed = set()
        for local_id in absence_group:
            intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (local_id,))
            if intent is None:
                return False
            allowed.add(f"dydx_absence:{intent['intent_id']}")
            allowed.add(f"dydx_absence_pending:{intent['intent_id']}")
        for local_id in candidate_group:
            intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (local_id,))
            if intent is None:
                return False
            allowed.add(f"dydx_terminal_pending:{intent['intent_id']}")
        # If the process crashes after a locally inferred rejection, the uncommitted account group proof must not be skipped by the startup baseline as an ordinary terminal state.
        if not markers <= allowed:
            return False
        # Stop operations can only advance once the node is connected; a flat baseline itself proves there are no
        # positions and no orders, so they must not in turn block the startup baseline.
        # A flatten that has failed and only awaits checking sends no more orders; it must not in turn block the
        # flat baseline that is used to release the occupancy.
        stop_clause = (" AND kind NOT IN ('stop_keep','stop_flatten') "
                       "AND NOT (kind = 'flatten_instrument' AND state = 'exhausted' "
                       "AND COALESCE(wait_reason, '') = ?)") if allow_stop_operations else ""
        if not allow_operations and tx.one("SELECT 1 FROM operations WHERE state IN ('active','waiting','exhausted')"
                                           f"{stop_clause} LIMIT 1",
                                           (FLATTEN_RECONCILE_WAIT,) if allow_stop_operations else ()):
            return False
        if tx.one("SELECT 1 FROM fills f LEFT JOIN intents i ON f.client_order_id = i.client_order_id "
                  "WHERE f.venue = 'DYDX' AND i.intent_id IS NULL LIMIT 1"):
            return False
        try:
            for row in tx.all("SELECT filled_quantity, reconciled_filled FROM intents"):
                filled = Decimal(str(row["filled_quantity"]))
                reconciled = Decimal(str(row["reconciled_filled"]))
                if not filled.is_finite() or not reconciled.is_finite() or filled < 0 or not 0 <= reconciled <= filled:
                    return False
            for row in tx.all("SELECT state, position_qty, open_orders FROM exposures"):
                quantity = Decimal(str(row["position_qty"]))
                if (row["state"] not in {"syncing", "flat", "owned"} or not quantity.is_finite()
                        or (not allow_open and row["open_orders"] != 0)):
                    return False
        except (InvalidOperation, TypeError, ValueError):
            return False
        return True

    def _read_committed_anchor(self, tx: Any) -> tuple[dict[str, Any], tuple[Any, ...]] | None:
        """Read only an anchor from the same source as the current journal history; nothing is inferred when the old-version record is missing."""
        try:
            raw = tx.meta("dydx_history_seen")
            history = json.loads(raw) if raw else None
            if (not isinstance(history, dict) or history.get("fingerprint") != self.fingerprint
                    or history.get("chain_id") != "dydx-testnet-4"):
                return None
            return _read_anchor_record(tx.meta("dydx_verified_anchor"), self.fingerprint, history.get("fill_ids"))
        except (AttributeError, TypeError, ValueError):
            return None

    def begin_baseline(self) -> bool:
        """Lock the same account on this machine first, then start observing the subscription watermark and the account evidence."""
        with self.engine._dydx_order_gate:
            if self.invalid or self.store is not None:
                return False
            with self.engine.journal.transaction() as tx:
                if not self._local_ready(tx, require_bound=False, allow_stop_operations=True):
                    return False
            self.store = DydxClientIdStore.acquire(default_store_root(), "dydx-testnet-4", self.fingerprint)
            return True

    def _open_order_info(self, tx: Any, orders: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]] | None:
        """Active orders must match the local intents field by field; an unknown or unconfirmed identity cannot pass."""
        try:
            grouped: dict[str, list[dict[str, Any]]] = {}
            seen: set[str] = set()
            for order in orders:
                local_id = order["client_order_id"]
                if not isinstance(local_id, str) or not local_id or local_id in seen:
                    return None
                seen.add(local_id)
                intent = intents_store.by_client_order_id(tx, local_id)
                if intent is None:
                    return None
                post_only_valid = (type(order["post_only"]) is bool and
                    ((intent["order_type"] == "MARKET" and order["post_only"] is False) or
                     (intent["order_type"] != "MARKET" and intent["post_only"] is not None and
                      order["post_only"] == bool(intent["post_only"]))))
                if (intent["state"] not in {"accepted", "partially_filled"}
                        or not intent.get("venue_order_id") or order["venue_order_id"] != intent["venue_order_id"]
                        or order["status"] not in {"ACCEPTED", "PARTIALLY_FILLED"}
                        or order["instrument_id"] != intent["instrument_id"] or order["side"] != intent["side"]
                        or (order["order_type"] != intent["order_type"] and not
                            (intent["order_type"] == "MARKET" and order["order_type"] == "LIMIT"))
                        or Decimal(str(order["quantity"])) != Decimal(str(intent["quantity"]))
                        or Decimal(str(order["filled_quantity"])) != Decimal(str(intent["filled_quantity"]))
                        or type(order["reduce_only"]) is not bool or order["reduce_only"] != bool(intent["reduce_only"])
                        or not post_only_valid):
                    return None
                saved_price = intent.get("price")
                observed_price = order.get("price")
                if intent["order_type"] == "MARKET":
                    # A strategy market order is an IOC with a protection price on chain; the persisted record of the same prepared proto must be used.
                    raw = tx.meta(f"dydx_prepared:{intent['intent_id']}")
                    prepared = json.loads(raw) if raw else None
                    details = prepared["details"] if prepared else None
                    if (details is None or prepared.get("intent_id") != intent["intent_id"]
                            or prepared.get("local_id") != local_id or prepared.get("fingerprint") != self.fingerprint
                            or not _prepared_amounts_match(details) or order["time_in_force"] != "IOC"
                            or observed_price is None or Decimal(str(observed_price)) != Decimal(str(details["price"]))):
                        return None
                elif (order["time_in_force"] != intent["time_in_force"]
                      or (saved_price is None) != (observed_price is None)
                      or (saved_price is not None and Decimal(str(saved_price)) != Decimal(str(observed_price)))):
                    return None
                grouped.setdefault(intent["instrument_id"], []).append(intent)
            expected = {r["client_order_id"] for r in tx.all("SELECT client_order_id FROM intents "
                                                             "WHERE state IN ('accepted','partially_filled')")}
            return grouped if expected == seen else None
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None

    def _position_updates(self, tx: Any, positions: list[dict[str, Any]],
                          open_orders: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]] | None:
        """Explain the whole account's net positions exactly from persisted attribution and unbooked fills; when they cannot be explained the journal is not modified."""
        with localcontext() as context:
            # Quantity input is limited to 256 digits and the exponent range; no trailing digit may be lost when accumulating.
            context.prec = 1024
            context.traps[Inexact] = True
            return self._position_updates_exact(tx, positions, open_orders)

    def _position_updates_exact(self, tx: Any, positions: list[dict[str, Any]],
                                open_orders: dict[str, list[dict[str, Any]]] | None) -> list[dict[str, Any]] | None:
        try:
            remote: dict[str, Decimal] = {}
            for item in positions:
                instrument = f"{item['market']}-PERP.DYDX"
                quantity = _position_decimal(item["size"])
                # The Indexer's SHORT size is already negative; do not negate it again or accept a side conflict.
                if (item["status"] != "OPEN" or instrument in remote
                        or not ((item["side"] == "LONG" and quantity > 0)
                                or (item["side"] == "SHORT" and quantity < 0))):
                    return None
                remote[instrument] = quantity
            previous = {row["instrument_id"]: row for row in exposures_store.all_rows(tx)}
            intents = {row["client_order_id"]: row for row in intents_store.all_rows(tx)}
            totals: dict[str, Decimal] = {}
            for fill in tx.all("SELECT * FROM fills WHERE venue = 'DYDX'"):
                intent = intents.get(fill["client_order_id"])
                qty = _position_decimal(fill["quantity"])
                if (intent is None or not qty.is_finite() or qty <= 0 or not intent.get("venue_order_id")
                        or fill["instrument_id"] != intent["instrument_id"] or fill["side"] != intent["side"]
                        or fill["instance_id"] != intent["instance_id"]):
                    return None
                totals[fill["client_order_id"]] = totals.get(fill["client_order_id"], Decimal(0)) + qty
            deltas: dict[str, Decimal] = {}
            owners: dict[str, set[str]] = {}
            for local_id, intent in intents.items():
                filled, accounted = _position_decimal(intent["filled_quantity"]), _position_decimal(intent["reconciled_filled"])
                if (not filled.is_finite() or not accounted.is_finite() or not 0 <= accounted <= filled
                        or filled > _position_decimal(intent["quantity"])
                        or totals.get(local_id, Decimal(0)) != filled or intent["side"] not in {"BUY", "SELL"}):
                    return None
                delta = filled - accounted
                if delta:
                    instrument = intent["instrument_id"]
                    deltas[instrument] = deltas.get(instrument, Decimal(0)) + (delta if intent["side"] == "BUY" else -delta)
                    if intent.get("instance_id"):
                        owners.setdefault(instrument, set()).add(intent["instance_id"])
            updates = []
            open_orders = open_orders or {}
            for instrument in set(previous) | set(remote) | set(deltas) | set(open_orders):
                before = previous.get(instrument)
                recorded = _position_decimal(before["position_qty"]) if before else Decimal(0)
                owner = before.get("instance_id") if before else None
                if (not recorded.is_finite() or (before and before["state"] not in {"flat", "owned", "syncing"})
                        or (recorded and not owner)
                        or (before and before["state"] == "flat" and (recorded != 0 or owner is not None))):
                    return None
                order_owners = {item["instance_id"] for item in open_orders.get(instrument, []) if item.get("instance_id")}
                involved = owners.get(instrument, set()) | order_owners | ({owner} if owner else set())
                expected = recorded + deltas.get(instrument, Decimal(0))
                actual = remote.get(instrument, Decimal(0))
                if expected != actual or len(involved) > 1 or ((actual or open_orders.get(instrument)) and len(involved) != 1):
                    return None
                updates.append({"instrument_id": instrument, "position_qty": str(actual),
                                "instance_id": next(iter(involved)) if actual or open_orders.get(instrument) else None,
                                "state": "owned" if actual or open_orders.get(instrument) else "flat",
                                "open_orders": len(open_orders.get(instrument, []))})
            return updates
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return None

    def _apply_positions(self, tx: Any, updates: list[dict[str, Any]], account: dict[str, Any]) -> None:
        """Update net positions, the fill watermark and this round's account balance in one journal transaction."""
        for update in updates:
            instrument = update["instrument_id"]
            values = {**update, "unconfirmed_cycles": 0, "detail": {}, "updated_at": now_iso()}
            if tx.one("SELECT 1 FROM exposures WHERE instrument_id = ?", (instrument,)):
                tx.update("exposures", "instrument_id", instrument, {k: v for k, v in values.items() if k != "instrument_id"})
            else:
                tx.insert("exposures", values)
            self.engine._emit_exposure(tx, instrument)
        tx.execute("UPDATE intents SET reconciled_filled = filled_quantity WHERE reconciled_filled != filled_quantity")
        rows = [{"currency": "USDC", "total": str(account["equity"]), "free": str(account["free_collateral"]),
                 "margin_used": None, "unrealized_pnl": None, "balance_kind": "reported", "account_scope": "account"}]
        account_store.save_snapshot(tx, now_iso(), json.dumps(rows, sort_keys=True))

    def _history_matches(self, tx: Any, evidence: dict[str, Any], positions: list[dict[str, Any]]) -> bool:
        """External, already finalized fills from the old baseline serve only as tombstones; new fills must correspond exactly to local orders."""
        try:
            previous_raw = tx.meta("dydx_history_seen")
            previous = json.loads(previous_raw) if previous_raw else None
            if previous is not None and (previous.get("fingerprint") != self.fingerprint
                                         or previous.get("chain_id") != "dydx-testnet-4"):
                return False
            legacy = set(previous["fill_ids"]) if previous else set()
            if previous is None and positions:
                # Without a historical baseline, existing positions cannot be attributed to the local strategy.
                return False
            fills = evidence["rounds"][1]["fills"]
            ids = evidence["observed_fill_ids"]
            tombstones = self._candidate_tombstones(tx)
            if tombstones is None:
                return False
            inferred_venues = {entry[1] for entry in tombstones}
            if any(fill.get("venue_order_id") in inferred_venues for fill in fills):
                # A local inference is not a venue cancel; a late fill must interrupt reconciliation and cannot be swallowed by an old history tombstone.
                return False
            if not isinstance(fills, list) or len(fills) != len(ids):
                return False
            if len({fill["trade_id"] for fill in fills}) != len(fills):
                return False
            if {fill["trade_id"] for fill in fills} != set(ids):
                return False
            local = {row["trade_id"]: row for row in tx.all(
                "SELECT f.*, i.venue_order_id FROM fills f LEFT JOIN intents i ON f.client_order_id = i.client_order_id "
                "WHERE f.venue = 'DYDX'")}
            for fill in fills:
                row = local.get(fill["trade_id"])
                if row is None:
                    if previous is not None and fill["trade_id"] not in legacy:
                        return False
                    continue
                timestamp = datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc)
                recorded = datetime.fromisoformat(row["ts_event"].replace("Z", "+00:00"))
                if (not row.get("venue_order_id") or fill["venue_order_id"] != row["venue_order_id"]
                        or fill["instrument_id"] != row["instrument_id"] or fill["side"] != row["side"]
                        or Decimal(str(fill["quantity"])) != Decimal(row["quantity"])
                        or Decimal(str(fill["price"])) != Decimal(row["price"]) or timestamp != recorded
                        or not _same_dydx_commission(fill["commission"], row["commission"])
                        # Adapter baseline fills carry no liquidity side; when provided it must match, when absent the fill is pinned by fill ID, order, quantity, price, fee and time.
                        or ("liquidity_side" in fill and (fill["liquidity_side"] not in {"MAKER", "TAKER"}
                                                          or fill["liquidity_side"] != row["liquidity_side"]))):
                    return False
            return set(local) <= set(ids)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
            return False

    def _candidate_tombstones(self, tx: Any) -> list[tuple[int, str]] | None:
        """Keep the locally inferred account, prepared-order digest and venue candidate; abnormal or late evidence blocks reconciliation."""
        try:
            result = []
            rows = tx.all("SELECT key, value FROM meta WHERE key LIKE 'dydx_candidate_tombstone:%'")
            for row in rows:
                intent_id = row["key"].split(":", 1)[1]
                value = json.loads(row["value"])
                identity = value["identity"]
                prepared = tx.meta(f"dydx_prepared:{intent_id}")
                number, metadata = identity["pair"]
                venue = identity["candidate_venue_id"]
                origin = value.get("candidate_origin_cursor")
                observed_digest = value.get("observed_fields_sha256")
                if (value.get("source") != "local_inference" or value.get("venue_unverified") is not True
                        or value.get("kind") != "client_inferred_gtb_expired_no_fills"
                        or value.get("observed_raw_status") not in {"BEST_EFFORT_CANCELED", "BEST_EFFORT_OPENED", "CANCELED"}
                        or not isinstance(origin, list) or len(origin) != 2
                        or any(type(part) is not int or part < 0 for part in origin)
                        or not isinstance(observed_digest, str) or len(observed_digest) != 64
                        or any(char not in "0123456789abcdef" for char in observed_digest)
                        or type(value.get("observed_total_filled_present")) is not bool
                        or type(value.get("observed_explicit_zero_filled")) is not bool
                        or value["observed_total_filled_present"] != value["observed_explicit_zero_filled"]
                        or any(identity.get(key) != value.get(key) for key in
                               ("candidate_origin_cursor", "observed_fields_sha256", "observed_raw_status",
                                "observed_total_filled_present", "observed_explicit_zero_filled"))
                        or identity.get("fingerprint") != self.fingerprint or type(number) is not int or not 0 <= number <= 0xFFFFFFFF
                        or type(metadata) is not int or not 0 <= metadata <= 0xFFFFFFFF
                        or not isinstance(venue, str) or str(UUID(venue)) != venue
                        or not isinstance(prepared, str) or hashlib.sha256(prepared.encode()).hexdigest() != identity["prepared_sha256"]):
                    return None
                result.append((number, venue))
            if len({entry[0] for entry in result}) != len(result) or len({entry[1] for entry in result}) != len(result):
                return None
            return result
        except (AttributeError, KeyError, TypeError, ValueError, UnicodeError):
            return None

    def _verified_local_ids(self, tx: Any, pairs: list[Any], orders: list[dict[str, Any]],
                            candidate: dict[str, Any] | None = None) -> list[tuple[int, str, str]] | None:
        """Claim only orders that fully match within the same lifecycle; the remaining numbers are left to the store's conflict check."""
        try:
            tombstones = self._candidate_tombstones(tx)
            if tombstones is None:
                return None
            inferred_numbers = {entry[0] for entry in tombstones}
            inferred_venues = {entry[1] for entry in tombstones}
            if any(order.get("numeric_id") in inferred_numbers or order.get("venue_order_id") in inferred_venues
                                         for order in orders):
                return None
            if (not isinstance(orders, list) or Counter(tuple(pair) for pair in pairs) !=
                    Counter((order["numeric_id"], order["client_metadata"]) for order in orders)):
                return None
            by_number: dict[int, list[dict[str, Any]]] = {}
            for order in orders:
                if (type(order["numeric_id"]) is not int or type(order["client_metadata"]) is not int
                        or type(order["subaccount_number"]) is not int
                        or not isinstance(order["subaccount_id"], str) or not order["subaccount_id"]):
                    return None
                by_number.setdefault(order["numeric_id"], []).append(order)
            verified = []
            for intent in intents_store.all_rows(tx):
                mapping_raw = tx.meta(f"dydx_client_id:{intent['intent_id']}")
                if mapping_raw is None:
                    continue
                mapping = json.loads(mapping_raw)
                number = mapping["numeric_id"]
                if number not in by_number:
                    continue
                candidates = by_number[number]
                prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}")
                prepared = json.loads(prepared_raw) if prepared_raw else None
                if len(candidates) != 1 or prepared is None:
                    return None
                order, details = candidates[0], prepared["details"]
                candidate_order = (candidate is not None and intent["client_order_id"] == candidate["local_id"]
                                   and order["venue_order_id"] == candidate["venue_id"])
                stored_raw = tx.meta(f"dydx_terminal_verified:{intent['intent_id']}")
                stored = json.loads(stored_raw) if stored_raw else None
                # After a restart, the proof is reused only for the same immutable real order row whose account commit completed earlier.
                persistent_order = (isinstance(stored, dict) and stored.get("source") == "venue_report"
                    and stored.get("fingerprint") == self.fingerprint and stored.get("intent_id") == intent["intent_id"]
                    and stored.get("local_id") == intent["client_order_id"] and stored.get("venue_id") == intent["venue_order_id"]
                    and stored.get("numeric_id") == number and stored.get("metadata") == details["client_metadata"]
                    and stored.get("good_til_block") == details["good_til_block"]
                    and stored.get("observed_raw_status") == "CANCELED"
                    and stored.get("observed_explicit_zero_filled") is True
                    and isinstance(stored.get("candidate_origin_cursor"), list) and len(stored["candidate_origin_cursor"]) == 2
                    and all(type(part) is int and part >= 0 for part in stored["candidate_origin_cursor"])
                    and isinstance(stored.get("observed_fields_sha256"), str) and len(stored["observed_fields_sha256"]) == 64
                    and all(char in "0123456789abcdef" for char in stored["observed_fields_sha256"])
                    and stored.get("prepared_sha256") == hashlib.sha256(prepared_raw.encode()).hexdigest()
                    and stored.get("raw_order_sha256") == hashlib.sha256(json.dumps([order], sort_keys=True,
                        separators=(",", ":")).encode()).hexdigest() and intent["state"] == "cancelled")
                expected_venue = candidate["venue_id"] if candidate_order else intent["venue_order_id"]
                expected_status = "CANCELED" if candidate_order else {"accepted": "OPEN", "partially_filled": "PARTIALLY_FILLED",
                                             "filled": "FILLED", "cancelled": "CANCELED"}.get(intent["state"])
                if (mapping != {"intent_id": intent["intent_id"], "local_id": intent["client_order_id"],
                                "fingerprint": self.fingerprint, "numeric_id": number,
                                "metadata": details["client_metadata"]}
                        or prepared["intent_id"] != intent["intent_id"] or prepared["local_id"] != intent["client_order_id"]
                        or prepared["fingerprint"] != self.fingerprint or details["client_order_id"] != number
                        or not _prepared_amounts_match(details)
                        or order["client_metadata"] != details["client_metadata"]
                        or order["subaccount_number"] != details["subaccount_number"]
                        or hashlib.sha256(f"{details['account_address']}:{details['subaccount_number']}".encode("ascii")).hexdigest() != self.fingerprint
                        # The Indexer's subaccount ID is the UUIDv5 of the address and subaccount number under a fixed namespace.
                        or order["subaccount_id"] != str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"),
                                                                  f"{details['account_address']}-{details['subaccount_number']}"))
                        or order["venue_order_id"] != expected_venue or not expected_venue
                        or f"{order['market']}-PERP.DYDX" != intent["instrument_id"]
                        # The Indexer may first create an IOC LIMIT record from the fill; it must still be verified together with all prepared fields.
                        or order["side"] != intent["side"] or intent["order_type"] != "MARKET"
                        or order["order_type"] not in {"MARKET", "LIMIT"}
                        or order["clob_pair_id"] != details["clob_pair_id"]
                        or order["order_flags"] != details["order_flags"]
                        or order["good_til_block"] != details["good_til_block"]
                        or type(order["reduce_only"]) is not bool or order["reduce_only"] != details["reduce_only"]
                        or order["post_only"] is not False or order["time_in_force"] != "IOC"
                        or (order["created_at_height"] is None and not (candidate_order or persistent_order))
                        or (order["created_at_height"] is not None and
                            (type(order["created_at_height"]) is not int or not details["submission_block_height"] <=
                             order["created_at_height"] <= details["good_til_block"]))
                        or type(order["updated_at_height"]) is not int
                        or order["updated_at_height"] < (order["created_at_height"] if order["created_at_height"] is not None
                                                          else details["submission_block_height"])
                        # The Indexer may later re-report a fully filled IOC as CANCELED; when the cumulative fill equals the order quantity it is still the same fully-filled terminal state.
                        or (order["status"] != expected_status
                            and not (intent["state"] == "filled" and order["status"] == "CANCELED"
                                     and Decimal(str(order["total_filled"])) == Decimal(str(order["size"]))))
                        or Decimal(str(order["total_filled"])) != Decimal(str(intent["filled_quantity"]))
                        or Decimal(str(order["price"])) != Decimal(str(details["price"]))
                        or Decimal(str(order["size"])) != Decimal(str(details["size"]))
                        or Decimal(str(order["size"])) != Decimal(str(intent["quantity"]))):
                    return None
                verified.append((number, intent["intent_id"], intent["client_order_id"]))
            verified_intents = {intent_id for _, intent_id, _ in verified}
            # If a new fill has not yet appeared in the order list, the same order lifecycle cannot be inferred from the fill report alone.
            for row in tx.all("SELECT DISTINCT i.intent_id FROM fills f JOIN intents i "
                              "ON f.client_order_id = i.client_order_id WHERE f.venue = 'DYDX'"):
                if row["intent_id"] not in verified_intents:
                    return None
            return verified
        except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, UnicodeError):
            return None

    def confirm_baseline(self, evidence: dict[str, Any]) -> bool:
        """Validate and stage the real two-round evidence, and lock this account's numeric ID store on this machine."""
        if self.invalid or self.store is None or self.evidence is not None or not isinstance(evidence, dict):
            return False
        try:
            cursor = tuple(evidence["cursor_before"])
            rounds = evidence["rounds"]
            pairs = evidence["observed_numeric_ids"]
            fill_ids = evidence["observed_fill_ids"]
            if (evidence["account_fingerprint"] != self.fingerprint or evidence["chain_id"] != "dydx-testnet-4"
                    or len(cursor) != 2 or any(type(v) is not int or v < 0 for v in cursor)
                    or tuple(evidence["cursor_after_first"]) != cursor or tuple(evidence["cursor_after_second"]) != cursor
                    or self.client.current_stream_cursor() != cursor or len(rounds) != 2
                    or not isinstance(pairs, list) or len(pairs) >= 1000
                    or any(not isinstance(pair, (tuple, list)) or len(pair) != 2
                           or any(type(v) is not int or not 0 <= v <= 0xFFFFFFFF for v in pair) for pair in pairs)
                    or not isinstance(fill_ids, list) or len(fill_ids) >= 1000
                    or any(not isinstance(v, str) or not v for v in fill_ids) or len(set(fill_ids)) != len(fill_ids)):
                return False
            if any(type(r.get("checked_at_ns")) is not int or type(r.get("indexer_height")) is not int
                   or r["indexer_height"] <= 0 or r.get("account_verified") is not True
                   or type(r.get("chain_height")) is not int or not 0 <= r["chain_height"] - r["indexer_height"] <= 10
                   or type(r.get("chain_head_age_ns")) is not int or not 0 <= r["chain_head_age_ns"] <= 60_000_000_000
                   or "response_age_seconds" not in r
                   or (r["response_age_seconds"] is not None and
                       (type(r["response_age_seconds"]) is not int or not 0 <= r["response_age_seconds"] <= 5))
                   or r.get("history_complete") is not True or type(r.get("open_order_count")) is not int
                   or r["open_order_count"] != 0 or type(r.get("open_position_count")) is not int
                   or r["open_position_count"] != 0 for r in rounds):
                return False
            if rounds[1]["checked_at_ns"] - rounds[0]["checked_at_ns"] < 1_000_000_000:
                return False
            # Until the real cache-recovery loop is available, a strategy must not be started with a non-zero position passed off as an empty mass report.
            if any(not isinstance(r.get("open_orders"), list) or r["open_orders"]
                   or not isinstance(r.get("open_positions"), list) or r["open_positions"]
                   or not isinstance(r.get("fills"), list) for r in rounds):
                return False
            if sorted(rounds[0]["fills"], key=lambda f: f["trade_id"]) != sorted(rounds[1]["fills"], key=lambda f: f["trade_id"]):
                return False
            if sorted(json.dumps(item, sort_keys=True) for item in rounds[0]["observed_order_identities"]) != sorted(
                    json.dumps(item, sort_keys=True) for item in rounds[1]["observed_order_identities"]):
                return False
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
        with self.engine._dydx_order_gate:
            try:
                with self.engine.journal.transaction() as tx:
                    # Decline reasons are all fixed categories: easy to investigate and free of account data.
                    if not self._local_ready(tx, require_bound=False, allow_stop_operations=True):
                        return _declined("local_journal_not_ready")
                    if not self._history_matches(tx, evidence, rounds[1]["open_positions"]):
                        return _declined("fill_history_mismatch")
                    if self._position_updates(tx, rounds[1]["open_positions"]) is None:
                        return _declined("position_update_conflict")
                    verified = self._verified_local_ids(tx, pairs, rounds[1]["observed_order_identities"])
                    if verified is None:
                        return _declined("order_identity_unverified")
                # The account lock is held throughout and the IDs are imported after the observation; it is a separate database from the journal, so a failure may only leak numbers.
                try:
                    self.store.initialize([pair[0] for pair in pairs], observation_complete=True,
                                          verified_local_mappings=verified)
                except DydxClientIdError as error:
                    return _declined(f"id_store: {error}")
                with self.engine.journal.transaction() as tx:
                    if (not self._local_ready(tx, require_bound=False, allow_stop_operations=True)
                            or self.client.current_stream_cursor() != cursor
                            or not self._history_matches(tx, evidence, rounds[1]["open_positions"])
                            or self._verified_local_ids(tx, pairs, rounds[1]["observed_order_identities"]) != verified
                            or self._position_updates(tx, rounds[1]["open_positions"]) is None):
                        return _declined("journal_changed_during_baseline")
                    tx.emit("dydx.baseline.provisional", self.engine.config.trading_account_key, evidence)
                self.evidence = dict(evidence)
                return True
            except Exception:
                self.invalid = True
                raise

    def finalize(self) -> bool:
        """Commit the baseline after the final cursor check passes; on failure restore the original syncing records and lock the adapter."""
        if self.invalid or self.store is None or self.evidence is None:
            return False
        cursor = tuple(self.evidence["cursor_before"])
        before: list[dict[str, Any]] = []
        # The compensation after a failure and the adapter invalidation hold the same lock too, so no tradable gap is exposed after the commit.
        with self.engine._dydx_order_gate:
            try:
                if self.client.current_stream_cursor() != cursor:
                    raise ValueError("dYdX stream cursor changed")
                with self.engine.journal.transaction() as tx:
                    if not self._local_ready(tx, require_bound=True, allow_stop_operations=True):
                        raise ValueError("dYdX journal changed before baseline commit")
                    first_signature, second_signature = (_account_signature(row) for row in self.evidence["rounds"])
                    history_ids = self.evidence["observed_fill_ids"]
                    anchor = (_anchor_record(self.evidence["rounds"][1], self.fingerprint, cursor, "baseline", history_ids)
                              if first_signature is not None and first_signature == second_signature else None)
                    if anchor is not None and _read_anchor_record(anchor[0], self.fingerprint, history_ids) is None:
                        anchor = None
                    if anchor is None:
                        # Later account reconciliation depends on a complete anchor; without it trading cannot be opened.
                        raise ValueError("dYdX baseline account anchor unavailable")
                    before = tx.all("SELECT * FROM exposures WHERE state = 'syncing'")
                    baseline = {"fingerprint": self.fingerprint, "cursor": cursor, "evidence": self.evidence,
                                "previous_syncing": before, "committed_at": now_iso()}
                    tx.set_meta("dydx_demo_baseline", json.dumps(baseline, sort_keys=True))
                    tx.set_meta("dydx_verified_anchor", anchor[0])
                    # The historical fill tombstones are independent of this private stream's validity; the observed old history must not be lost after a disconnect.
                    tx.set_meta("dydx_history_seen", json.dumps({"fingerprint": self.fingerprint,
                        "chain_id": "dydx-testnet-4", "fill_ids": self.evidence["observed_fill_ids"]}, sort_keys=True))
                    if self._read_committed_anchor(tx) is None:
                        raise ValueError("dYdX baseline anchor and history mismatch")
                    for row in before:
                        tx.update("exposures", "instrument_id", row["instrument_id"],
                                  {"state": "flat", "instance_id": None, "position_qty": "0", "open_orders": 0,
                                   "unconfirmed_cycles": 0, "detail": {}, "updated_at": now_iso()})
                        self.engine._emit_exposure(tx, row["instrument_id"])
                    tx.emit("dydx.baseline.committed", self.engine.config.trading_account_key, baseline)
                self.client.commit_dydx_baseline(cursor)
                if self.client.current_stream_cursor() != cursor:
                    raise ValueError("dYdX stream changed after baseline commit")
                # Only a complete two-round anchor persisted in the same transaction can be used for later zero-fill reconciliation.
                self._verified_account_anchor = anchor[1]
                self.committed = True
                return True
            except Exception as error:
                # A listener may also raise after the commit; do not assume the earlier journal writes were rolled back.
                LOGGER.warning("dYdX baseline finalization failed: %s",
                               error if isinstance(error, ValueError) else type(error).__name__)
                self.invalid, self.committed = True, False
                try:
                    with self.engine.journal.transaction() as tx:
                        tx.execute("DELETE FROM meta WHERE key = 'dydx_demo_baseline'")
                        tx.execute("DELETE FROM meta WHERE key = 'dydx_verified_anchor'")
                        for row in before:
                            current = tx.one("SELECT state FROM exposures WHERE instrument_id = ?", (row["instrument_id"],))
                            if current and current["state"] == "flat":
                                tx.update("exposures", "instrument_id", row["instrument_id"],
                                          {key: value for key, value in row.items() if key != "instrument_id"})
                                self.engine._emit_exposure(tx, row["instrument_id"])
                        tx.emit("dydx.baseline.invalidated", self.engine.config.trading_account_key,
                                {"reason": "final_cursor_or_journal_failure"})
                except Exception:
                    self.engine.journal_failed()
                self.client.invalidate_dydx_baseline("baseline finalization failed")
                return False

    def invalidate(self, reason: str) -> None:
        """On a disconnect or when the identity cannot be verified, keep the position attribution and mark it for resynchronization."""
        with self.engine._dydx_order_gate:
            self.invalid, self.committed, self.account_frozen = True, False, True
            self._verified_account_anchor = None
            self._absence_proofs.clear()
            self._absence_group = None
            self._absence_reproof.clear()
            self._absence_observation = None
            self._absence_last_monotonic.clear()
            self._candidate_rounds.clear()
            with self.engine.journal.transaction() as tx:
                tx.execute("DELETE FROM meta WHERE key = 'dydx_demo_baseline'")
                for row in tx.all("SELECT * FROM exposures WHERE state = 'owned'"):
                    tx.update("exposures", "instrument_id", row["instrument_id"],
                              {"state": "syncing", "updated_at": now_iso()})
                    self.engine._emit_exposure(tx, row["instrument_id"])
                tx.emit("dydx.baseline.invalidated", self.engine.config.trading_account_key, {"reason": reason})

    def freeze_account(self) -> None:
        """When the private stream shows a position or balance change, freeze opening first until a complete snapshot has been checked."""
        with self.engine._dydx_order_gate:
            self.account_frozen = True
            self._pending_account = None
            self._absence_proofs.clear()
            self._absence_group = None
            self._absence_reproof.clear()
            self._absence_observation = None
            self._absence_last_monotonic.clear()
            self._candidate_rounds.clear()

    def allows_new_order(self) -> bool:
        with self.engine._dydx_order_gate:
            # After the adapter thaw the private-stream watermark must still be re-checked; no new intent may be registered before pending is cleared.
            return (self.committed and not (self.invalid or self.account_frozen)
                    and getattr(self.client, "_account_refresh_pending", True) is False)

    async def verify_account_change(self, cursor: tuple[int, int], event: dict[str, Any]) -> bool | str:
        """An independently sampled post-event chain head plus two rounds of complete account reports; the thaw is allowed only after they converge."""
        self._pending_account = None
        if not self.account_frozen or self.client.current_stream_cursor() != cursor or not isinstance(event, dict):
            return _retry("account_change@939")
        minimum = event.get("minimum_height")
        if (type(minimum) is not int or minimum <= 0 or not isinstance(event.get("position_updates"), list)
                or not isinstance(event.get("asset_updates"), list) or not isinstance(event.get("verified_fills"), list)
                or not (event["position_updates"] or event["asset_updates"] or event["verified_fills"])):
            raise ValueError("dYdX private stream evidence is incomplete")
        if not event["verified_fills"]:
            # Without attributed fills, a standalone balance or position change cannot automatically be taken as a strategy trade.
            return _retry("account_change@947")
        try:
            first = await self.client.capture_account_reconciliation_round(cursor, minimum)
            await asyncio.sleep(1.0)
            if self.client.current_stream_cursor() != cursor:
                return _retry("account_change@952")
            second = await self.client.capture_account_reconciliation_round(cursor, minimum)
        except (TimeoutError, ConnectionError, OSError):
            return _retry("account_change@955")
        except RuntimeError as error:
            if self.client.current_stream_cursor() != cursor:
                return _retry("account_change@958")
            if str(error) == "dYdX account snapshot is not flat or sufficiently current":
                return _retry("account_change@960")
            raise
        if self.client.current_stream_cursor() != cursor:
            return _retry("account_change@963")
        rounds = [first, second]
        _record_verification(self.engine, "account_change", {
            "event": event, "rounds": rounds, "cursor": list(cursor),
            "anchor": self._verified_account_anchor, "fingerprint": self.fingerprint})
        if not self._verify_account_rounds(event, rounds, cursor, commit=False):
            return _retry("account_change@969")
        self._pending_account = (deepcopy(event), deepcopy(rounds), cursor)
        return True

    async def verify_zero_fill_account(self, cursor: tuple[int, int], local_id: str, venue_id: str) -> bool | str:
        """After a real zero-fill terminal state, compare the previously verified account assets and positions with two new snapshot rounds."""
        self._pending_account = None
        if (not isinstance(local_id, str) or not local_id or not isinstance(venue_id, str) or not venue_id
                or not self.account_frozen or self._verified_account_anchor is None
                or getattr(self.client, "_unverified_order_candidate", False)
                or self._absence_group is not None or self._absence_proofs or self._absence_reproof
                or self.client.current_stream_cursor() != cursor
                or not self.confirm_order_terminal(local_id, venue_id)
                or not self.are_order_fills_committed(local_id, venue_id, "0", ())):
            return "retry"
        try:
            with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
                intent = intents_store.by_client_order_id(tx, local_id)
                prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}") if intent else None
                prepared = json.loads(prepared_raw) if prepared_raw else None
                details = prepared["details"] if prepared else None
                if (intent is None or intent["state"] != "cancelled" or not isinstance(details, dict)
                        or type(details.get("good_til_block")) is not int or details["good_til_block"] <= 0):
                    return "retry"
                minimum = details["good_til_block"] + 1
            first = await self.client.capture_account_reconciliation_round(cursor, minimum)
            await asyncio.sleep(1.0)
            if self.client.current_stream_cursor() != cursor:
                return "retry"
            second = await self.client.capture_account_reconciliation_round(cursor, minimum)
        except (KeyError, TypeError, ValueError, TimeoutError, ConnectionError, OSError):
            return "retry"
        except RuntimeError as error:
            if (self.client.current_stream_cursor() != cursor
                    or str(error) == "dYdX account snapshot is not flat or sufficiently current"):
                return "retry"
            raise
        event = {"minimum_height": minimum, "position_updates": [], "asset_updates": [], "verified_fills": [],
                 "zero_fill": {"local_id": local_id, "venue_id": venue_id, "good_til_block": minimum - 1}}
        rounds = [first, second]
        if not self._verify_account_rounds(event, rounds, cursor, commit=False):
            return "retry"
        self._pending_account = (deepcopy(event), deepcopy(rounds), cursor)
        return True

    async def _capture_absence_rounds(self, cursor: tuple[int, int], minimum: int,
                                      members: list[dict[str, Any]], *, share: bool,
                                      evidence_digest: str = "") -> list[dict[str, Any]] | None:
        """The same account and group share the actual two-round sample; a failure backs off under a rate limit, and an exception cannot be treated as an empty result."""
        loop = asyncio.get_running_loop()
        key = (cursor, minimum, json.dumps(members, sort_keys=True), repr(self._verified_account_anchor), evidence_digest,
               int(self.engine.clock().timestamp() // 60))
        async with self._absence_observation_lock:
            now = loop.time()
            if now < self._absence_retry_after:
                return None
            cached = self._absence_observation
            if share and cached is not None and cached[0] == key and 0 <= now - cached[1] < 5:
                elapsed = now - cached[1]
                # The chain head age and HTTP Age also count during the cache period; reusing a snapshot is no reason to ignore the elapsed time.
                if all(type(row.get("chain_head_age_ns")) is int
                       and row["chain_head_age_ns"] + int(elapsed * 1_000_000_000) <= 60_000_000_000
                       and (row.get("response_age_seconds") is None or
                            (type(row["response_age_seconds"]) is int and row["response_age_seconds"] + elapsed <= 5))
                       for row in cached[2]):
                    return deepcopy(cached[2])
            try:
                first = await self.client.capture_account_reconciliation_round(cursor, minimum)
                await asyncio.sleep(1.0)
                if self.client.current_stream_cursor() != cursor:
                    return None
                second = await self.client.capture_account_reconciliation_round(cursor, minimum)
            except (asyncio.CancelledError, Exception):
                # The Rust client has a shared rate limit and 429 retries; once the retries are exhausted, avoid sending the whole group of paginated requests again every second.
                self._absence_retry_after = loop.time() + 10
                self._absence_observation = None
                raise
            rounds = [first, second]
            if share:
                self._absence_observation = (key, loop.time(), deepcopy(rounds))
            return rounds

    def _candidate_terminal_matches(self, cursor: tuple[int, int], local_id: str, venue_id: str) -> bool:
        """Accept only the single native candidate of the current connection; any other candidate awaiting verification blocks the account commit."""
        try:
            candidates = getattr(self.client, "_demo_order_candidates", {})
            pending = getattr(self.client, "_pending_demo_candidates", {})
            conflicts = getattr(self.client, "_demo_candidate_conflicts", set())
            entries = [(str(key), value) for key, value in candidates.items()]
            observed_cursor = entries[0][1].get("cursor") if len(entries) == 1 and isinstance(entries[0][1], dict) else None
            digest = entries[0][1].get("observed_fields_sha256") if len(entries) == 1 and isinstance(entries[0][1], dict) else None
            return (not pending and not getattr(self.client, "_pending_demo_candidate_metadata", {})
                    and not conflicts and len(entries) == 1 and entries[0][0] == local_id
                    and entries[0][1].get("venue_order_id") == venue_id
                    and entries[0][1].get("status") == "CANCELED"
                    and entries[0][1].get("explicit_zero_filled") is True
                    and entries[0][1].get("total_filled_present") is True
                    and isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
                    and getattr(self.client, "_unverified_order_candidate", False)
                    and str(UUID(venue_id)) == venue_id
                    and isinstance(observed_cursor, tuple) and len(observed_cursor) == 2
                    and all(type(part) is int and part >= 0 for part in observed_cursor)
                    and observed_cursor[0] == cursor[0] and observed_cursor[1] <= cursor[1]
                    and self.client.current_stream_cursor() == cursor)
        except (AttributeError, TypeError, ValueError):
            return False

    async def verify_candidate_terminal(self, cursor: tuple[int, int], local_id: str, venue_id: str,
                                   phase: str) -> bool | str:
        """Verify a zero-fill candidate; only real order reports may enter the engine, and no venue state is produced."""
        self._pending_account = None
        if (phase not in {"prove", "account"} or not isinstance(local_id, str) or not local_id
                or not isinstance(venue_id, str) or not self.account_frozen or self._verified_account_anchor is None
                or not self._candidate_terminal_matches(cursor, local_id, venue_id)
                or self._absence_group is not None or self._absence_proofs or self._absence_reproof):
            if isinstance(local_id, str):
                self._candidate_rounds.pop(local_id, None)
            return "retry"
        try:
            if str(UUID(venue_id)) != venue_id:
                return "retry"
            with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
                intent = intents_store.by_client_order_id(tx, local_id)
                if intent is None or intent["state"] not in ({"unresolved", "cancelled"} if phase == "prove" else {"cancelled"}):
                    return "retry"
                pair = self.resolve_pair(local_id)
                raw = tx.meta(f"dydx_prepared:{intent['intent_id']}")
                record = json.loads(raw) if raw else None
                details = record.get("details") if isinstance(record, dict) else None
                baseline_raw = tx.meta("dydx_demo_baseline")
                baseline = json.loads(baseline_raw) if baseline_raw else None
                baseline_pairs = baseline.get("evidence", {}).get("observed_numeric_ids") if isinstance(baseline, dict) else None
                if (pair is None or not isinstance(details, dict) or type(details.get("good_til_block")) is not int
                        or not isinstance(baseline, dict) or baseline.get("fingerprint") != self.fingerprint
                        or not isinstance(baseline_pairs, list) or any(not isinstance(p, (list, tuple)) or len(p) != 2
                           for p in baseline_pairs) or any(p[0] == pair[0] for p in baseline_pairs)
                        or Decimal(str(intent["filled_quantity"])) != 0 or Decimal(str(intent["reconciled_filled"])) != 0
                        or tx.one("SELECT 1 FROM fills WHERE venue='DYDX' AND client_order_id=? LIMIT 1", (local_id,))
                        or (intent["venue_order_id"] is not None and intent["venue_order_id"] != venue_id)):
                    return "retry"
                marker = {"local_id": local_id, "venue_id": venue_id, "numeric_id": pair[0], "metadata": pair[1],
                          "good_til_block": details["good_til_block"], "cursor": list(cursor),
                          "source": "venue_report", "prepared_sha256": hashlib.sha256(raw.encode()).hexdigest()}
                candidate = next(value for key, value in self.client._demo_order_candidates.items() if str(key) == local_id)
                marker.update({"candidate_origin_cursor": list(candidate["cursor"]),
                               "observed_fields_sha256": candidate["observed_fields_sha256"],
                               "observed_raw_status": candidate["status"], "observed_explicit_zero_filled": True})
                anchor = self._verified_account_anchor
                key = f"dydx_terminal_pending:{intent['intent_id']}"
                saved = tx.meta(key)
                if saved and {k: v for k, v in json.loads(saved).items() if k != "cursor"} != {
                        k: v for k, v in marker.items() if k != "cursor"}:
                    return "retry"
                if phase == "account" and not saved:
                    return "retry"
                previous = self._candidate_rounds.get(local_id)
                # The watermark may still advance after the real terminal state was delivered; account must complete the three-round proof again at the current watermark.
                effective_phase = phase
                if phase == "account" and (json.loads(saved) != marker or not previous
                                           or previous["marker"] != marker or previous["count"] < 3):
                    effective_phase = "prove"
                if effective_phase == "prove" and previous and previous["marker"] == marker:
                    elapsed = self._absence_monotonic() - previous["last_monotonic"]
                    if previous["count"] < 3 and elapsed < 60:
                        return "retry"
                minimum = details["good_til_block"] + 1
            rounds = await self._capture_absence_rounds(cursor, minimum, [marker], share=False)
            if rounds is None:
                return "retry"
            if (phase == "prove" and intent["state"] == "unresolved" and not saved
                    and all(not any(order.get("numeric_id") == pair[0] for order in row["observed_order_identities"])
                            for row in rounds)):
                # A read-only hint is no proof of absence; the caller must independently complete the three-round local inference again.
                member = {"local_id": local_id, "numeric_id": pair[0], "metadata": pair[1],
                          "good_til_block": details["good_til_block"]}
                missing = {**member, "phase": "prove", "group": [member], "candidate_venue_id": venue_id,
                           "observed_raw_status": candidate["status"],
                           "observed_explicit_zero_filled": candidate["explicit_zero_filled"],
                           "observed_total_filled_present": candidate["total_filled_present"],
                           "candidate_origin_cursor": list(candidate["cursor"]),
                           "observed_fields_sha256": candidate["observed_fields_sha256"]}
                probe = {"minimum_height": minimum, "position_updates": [], "asset_updates": [],
                         "verified_fills": [], "absence": missing}
                if self._verify_account_rounds(probe, rounds, cursor, commit=False):
                    self._candidate_rounds.pop(local_id, None)
                    return "no_row"
            event = {"minimum_height": minimum, "position_updates": [], "asset_updates": [], "verified_fills": [],
                     "candidate": {**marker, "phase": effective_phase}}
            if not self._verify_account_rounds(event, rounds, cursor, commit=False):
                self._candidate_rounds.pop(local_id, None)
                return "retry"
            raw_orders = [row for row in rounds[1]["observed_order_identities"] if row["numeric_id"] == pair[0]]
            digest = hashlib.sha256(json.dumps(raw_orders, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if effective_phase == "account":
                previous = self._candidate_rounds.get(local_id)
                if not previous or previous["marker"] != marker or previous["count"] < 3 or previous["digest"] != digest:
                    return "retry"
                self._pending_account = (deepcopy(event), deepcopy(rounds), cursor)
                return True
            previous = self._candidate_rounds.get(local_id)
            if not previous or previous["marker"] != marker or previous["digest"] != digest:
                previous = {"marker": marker, "count": 0, "digest": digest}
            elif previous["count"] < 3 and self._absence_monotonic() - previous["last_monotonic"] < 60:
                return "retry"
            previous = {**previous, "count": previous["count"] + 1, "last_monotonic": self._absence_monotonic()}
            self._candidate_rounds[local_id] = previous
            if previous["count"] < 3:
                return "retry"
            with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
                if (not self._candidate_terminal_matches(cursor, local_id, venue_id)
                        or tx.one_current("intents", "intent_id", intent) is None
                        or not self.account_frozen or self._verified_account_anchor != anchor
                        or self.resolve_pair(local_id) != pair
                        or tx.meta(f"dydx_prepared:{intent['intent_id']}") != raw
                        or tx.meta("dydx_demo_baseline") != baseline_raw
                        or tx.meta(key) != saved):
                    return "retry"
                # Persist first, then tell the adapter it may bind the real order; after a crash the startup baseline stays blocked.
                tx.set_meta(key, json.dumps(marker, sort_keys=True))
                tx.emit("dydx.order.terminal_candidate_verified", intent["intent_id"],
                        marker)
            return True if phase == "prove" else "retry"
        except asyncio.CancelledError:
            self._candidate_rounds.pop(local_id, None)
            raise
        except (AttributeError, KeyError, TypeError, ValueError, TimeoutError, ConnectionError, OSError, InvalidOperation, RuntimeError):
            self._candidate_rounds.pop(local_id, None)
            return "retry"

    def _candidate_expiry_matches(self, cursor: tuple[int, int], local_id: str, venue_id: str) -> bool:
        """The single native candidate still belongs to the current connection; a conflict, unconsumed frames or extra candidates all rule out inference."""
        try:
            candidates = getattr(self.client, "_demo_order_candidates", {})
            entries = [(str(key), value) for key, value in candidates.items()]
            if (len(entries) != 1 or entries[0][0] != local_id or not isinstance(entries[0][1], dict)
                    or getattr(self.client, "_pending_demo_candidates", {})
                    or getattr(self.client, "_pending_demo_candidate_metadata", {})
                    or getattr(self.client, "_demo_candidate_conflicts", set())
                    or not getattr(self.client, "_unverified_order_candidate", False)):
                return False
            candidate = entries[0][1]
            origin = candidate.get("cursor")
            observed_digest = candidate.get("observed_fields_sha256")
            return (str(UUID(venue_id)) == venue_id and candidate.get("venue_order_id") == venue_id
                    and candidate.get("status") in {"BEST_EFFORT_CANCELED", "BEST_EFFORT_OPENED", "CANCELED"}
                    and type(candidate.get("explicit_zero_filled")) is bool
                    and type(candidate.get("total_filled_present")) is bool
                    and (candidate["explicit_zero_filled"] == candidate["total_filled_present"])
                    and isinstance(observed_digest, str) and len(observed_digest) == 64
                    and all(char in "0123456789abcdef" for char in observed_digest)
                    and isinstance(origin, tuple) and len(origin) == 2
                    and all(type(v) is int and v >= 0 for v in origin)
                    and origin[0] == cursor[0] and origin[1] <= cursor[1]
                    and self.client.current_stream_cursor() == cursor)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return False

    async def verify_candidate_expiry(self, cursor: tuple[int, int], local_id: str, venue_id: str,
                                      phase: str) -> bool | str:
        """Infer locally that the IOC has expired; neither creates nor claims a venue terminal state."""
        if not isinstance(local_id, str) or not isinstance(venue_id, str):
            return "retry"
        return await self.verify_absent_ioc(cursor, local_id, phase, _candidate_venue=venue_id)

    async def verify_absent_ioc(self, cursor: tuple[int, int], local_id: str, phase: str,
                                evidence: dict[str, Any] | None = None, *,
                                _candidate_venue: str | None = None) -> bool | str:
        """Infer a local not-found over the generic absence window; this result is not a venue CANCELED."""
        if evidence is None:
            evidence = {"position_updates": [], "asset_updates": [], "verified_fills": []}
        if (not isinstance(evidence, dict) or any(not isinstance(evidence.get(key), list)
                for key in ("position_updates", "asset_updates", "verified_fills"))
                or ((evidence["position_updates"] or evidence["asset_updates"]) and not evidence["verified_fills"])):
            return "retry"
        try:
            # The block height advancing normally does not change the event identity; each round still separately requires the latest minimum_height.
            identity_fields = {key: evidence[key] for key in ("position_updates", "asset_updates", "verified_fills")}
            evidence_digest = hashlib.sha256(json.dumps(identity_fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        except (TypeError, ValueError):
            return "retry"
        if (phase not in {"prove", "account"} or not isinstance(local_id, str) or not local_id
                or not self.account_frozen or self._verified_account_anchor is None
                or (getattr(self.client, "_unverified_order_candidate", False)
                    and (_candidate_venue is None or not self._candidate_expiry_matches(cursor, local_id, _candidate_venue)))
                or (_candidate_venue is not None and not self._candidate_expiry_matches(cursor, local_id, _candidate_venue))
                or self.client.current_stream_cursor() != cursor
                or asyncio.get_running_loop().time() < self._absence_retry_after):
            return "retry"
        pair = self.resolve_pair(local_id)
        if pair is None:
            return "retry"
        try:
            with self.engine._dydx_order_gate:
                if self._absence_group is None:
                    if phase != "prove" and local_id not in self._absence_reproof:
                        return "retry"
                    rows = self.engine.journal.query_all("SELECT client_order_id FROM intents WHERE state = 'unresolved' ORDER BY client_order_id")
                    member_ids = sorted({row["client_order_id"] for row in rows} | self._absence_reproof)
                    # The first version handles a single candidate only; other unresolved intents are handled after their own complete group proof.
                    if _candidate_venue is not None and member_ids != [local_id]:
                        return "retry"
                    members = []
                    for member_id in member_ids:
                        member_pair = self.resolve_pair(member_id)
                        member_intent = self._intent(member_id)
                        raw = self.engine.journal.query_one("SELECT value FROM meta WHERE key = ?",
                                                           (f"dydx_prepared:{member_intent['intent_id']}",))
                        member_record = json.loads(raw["value"]) if raw else None
                        member_details = member_record.get("details") if isinstance(member_record, dict) else None
                        if (member_pair is None or not isinstance(member_details, dict)
                                or type(member_details.get("good_til_block")) is not int):
                            return "retry"
                        members.append({"local_id": member_id, "numeric_id": member_pair[0],
                                        "metadata": member_pair[1], "good_til_block": member_details["good_til_block"]})
                    if (not members or local_id not in {member["local_id"] for member in members}
                            or len({member["numeric_id"] for member in members}) != len(members)):
                        return "retry"
                    self._absence_group = {"cursor": cursor, "members": members}
                group = deepcopy(self._absence_group)
                if group["cursor"] != cursor:
                    # A cursor advance discards the whole group's old observations; members already rejected locally must be observed again at the new watermark too.
                    states = [self.engine.journal.query_one("SELECT state, intent_id, venue_order_id FROM intents WHERE client_order_id = ?",
                                                           (member["local_id"],)) for member in group["members"]]
                    if all(row is not None and (row["state"] == "unresolved" or
                           (row["state"] == "rejected" and member["local_id"] in self._absence_proofs) or
                           (row["state"] in {"accepted", "partially_filled", "filled", "cancelled"} and row["venue_order_id"]))
                           for member, row in zip(group["members"], states)):
                        self._absence_reproof = {member["local_id"] for member, row in zip(group["members"], states)
                                                 if row["state"] == "rejected"}
                        self._reset_absence(f"dydx_absence:{states[0]['intent_id']}", local_id)
                    return "retry"
                if (local_id not in {member["local_id"] for member in group["members"]}
                        or any(self.resolve_pair(member["local_id"]) != (member["numeric_id"], member["metadata"])
                               for member in group["members"])):
                    return "retry"
                if _candidate_venue is not None and len(group["members"]) != 1:
                    return "retry"
            reproving = local_id in self._absence_reproof and local_id not in self._absence_proofs
            effective_phase = "prove" if reproving else phase
            with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
                intent = intents_store.by_client_order_id(tx, local_id)
                prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}") if intent else None
                prepared = json.loads(prepared_raw) if prepared_raw else None
                details = prepared.get("details") if isinstance(prepared, dict) else None
                expected_state = "rejected" if local_id in self._absence_reproof else ("unresolved" if phase == "prove" else "rejected")
                if (intent is None or intent["state"] != expected_state
                        or intent.get("venue_order_id") is not None or not isinstance(details, dict)
                        or type(details.get("good_til_block")) is not int or details["good_til_block"] <= 0):
                    return "retry"
                marker = {"local_id": local_id, "numeric_id": pair[0], "metadata": pair[1],
                          "good_til_block": details["good_til_block"], "phase": effective_phase, "group": group["members"]}
                if _candidate_venue is not None:
                    marker["candidate_venue_id"] = _candidate_venue
                    marker["observed_raw_status"] = next(
                        value["status"] for key, value in self.client._demo_order_candidates.items() if str(key) == local_id)
                    marker["observed_explicit_zero_filled"] = next(
                        value["explicit_zero_filled"] for key, value in self.client._demo_order_candidates.items() if str(key) == local_id)
                    marker["observed_total_filled_present"] = next(
                        value["total_filled_present"] for key, value in self.client._demo_order_candidates.items() if str(key) == local_id)
                    marker["candidate_origin_cursor"] = list(next(
                        value["cursor"] for key, value in self.client._demo_order_candidates.items() if str(key) == local_id))
                    marker["observed_fields_sha256"] = next(
                        value["observed_fields_sha256"] for key, value in self.client._demo_order_candidates.items() if str(key) == local_id)
                    existing_pending = tx.meta(f"dydx_absence_pending:{intent['intent_id']}")
                    if existing_pending:
                        saved_candidate = json.loads(existing_pending) if existing_pending != "pending" else None
                        if (not isinstance(saved_candidate, dict)
                                or saved_candidate.get("kind") != "client_inferred_gtb_expired_no_fills"
                                or saved_candidate.get("source") != "local_inference"
                                or not isinstance(saved_candidate.get("identity"), dict)
                                or saved_candidate.get("identity", {}).get("candidate_venue_id") != _candidate_venue):
                            return "retry"
                key = f"dydx_absence:{intent['intent_id']}"
                prior_raw = tx.meta(key)
                prior = json.loads(prior_raw) if prior_raw else None
                identity = {"fingerprint": self.fingerprint, "cursor": list(cursor), "pair": list(pair),
                            "prepared_sha256": hashlib.sha256(prepared_raw.encode()).hexdigest(),
                            "anchor_sha256": hashlib.sha256(repr(self._verified_account_anchor).encode()).hexdigest(),
                            "group": group["members"], "evidence_sha256": evidence_digest}
                if _candidate_venue is not None:
                    identity["candidate_venue_id"] = _candidate_venue
                    identity["observed_raw_status"] = marker["observed_raw_status"]
                    identity["observed_explicit_zero_filled"] = marker["observed_explicit_zero_filled"]
                    identity["observed_total_filled_present"] = marker["observed_total_filled_present"]
                    identity["candidate_origin_cursor"] = marker["candidate_origin_cursor"]
                    identity["observed_fields_sha256"] = marker["observed_fields_sha256"]
                terminal_verdict = "client_inferred_gtb_expired_no_fills" if _candidate_venue is not None else "not_found"
                ready_existing = False
                if effective_phase == "account":
                    if (self._absence_proofs.get(local_id) != identity or not isinstance(prior, dict)
                            or prior.get("identity") != identity or prior.get("verdict") != terminal_verdict
                            or any(member["local_id"] not in self._absence_proofs for member in group["members"])):
                        return "retry"
                    if any((row := intents_store.state_of(tx, member["local_id"])) is None
                           or row["state"] != "rejected" for member in group["members"]):
                        return "retry"
                elif (isinstance(prior, dict) and prior.get("identity") == identity and prior.get("verdict") == terminal_verdict
                      and self._absence_proofs.get(local_id) == identity):
                    if not all(member["local_id"] in self._absence_proofs for member in group["members"]):
                        return "retry"
                    # Before a matured member issues its local conclusion, read one more round, in case another member's data in the group changed in the meantime.
                    ready_existing = True
                elif isinstance(prior, dict) and prior.get("identity") == identity and prior.get("absence_last_at"):
                    last = datetime.fromisoformat(prior["absence_last_at"].replace("Z", "+00:00"))
                    # Monotonic clock evidence cannot be inherited across a process restart; a wall clock jump must not shorten the actual observation interval.
                    elapsed = (self.engine.clock() - last).total_seconds()
                    monotonic_last = self._absence_last_monotonic.get(local_id)
                    if monotonic_last is None or elapsed < 0:
                        prior = None
                    elif elapsed < 60 or self._absence_monotonic() - monotonic_last < 60:
                        return "retry"
                minimum = max(member["good_til_block"] for member in group["members"]) + 1
                if evidence["verified_fills"]:
                    event_height = evidence.get("minimum_height")
                    if type(event_height) is not int or event_height <= 0:
                        return "retry"
                    minimum = max(minimum, event_height)
            rounds = await self._capture_absence_rounds(cursor, minimum, group["members"], share=effective_phase == "prove" and not ready_existing,
                                                         evidence_digest=evidence_digest)
            if rounds is None:
                return "retry"
            event = {"minimum_height": minimum, "position_updates": deepcopy(evidence["position_updates"]),
                     "asset_updates": deepcopy(evidence["asset_updates"]), "verified_fills": deepcopy(evidence["verified_fills"]),
                     "absence": marker}
            with self.engine._dydx_order_gate:
                if (_candidate_venue is not None and phase == "prove" and effective_phase == "prove"
                        and intent["state"] == "unresolved" and marker.get("observed_raw_status") == "CANCELED"
                        and marker.get("observed_explicit_zero_filled") is True
                        and any(order.get("numeric_id") == pair[0] for row in rounds for order in row["observed_order_identities"])):
                    # Before a local rejection, the appearance of a complete real terminal state allows switching back to the terminal proof; the switch itself confirms no venue state.
                    terminal = {"local_id": local_id, "venue_id": _candidate_venue, "numeric_id": pair[0],
                                "metadata": pair[1], "good_til_block": details["good_til_block"],
                                "cursor": list(cursor), "source": "venue_report",
                                "prepared_sha256": hashlib.sha256(prepared_raw.encode()).hexdigest(),
                                "candidate_origin_cursor": marker["candidate_origin_cursor"],
                                "observed_fields_sha256": marker["observed_fields_sha256"],
                                "observed_raw_status": "CANCELED", "observed_explicit_zero_filled": True,
                                "expiry_transition": True, "phase": "prove"}
                    terminal_event = {"minimum_height": minimum, "position_updates": [], "asset_updates": [],
                                      "verified_fills": [], "candidate": terminal}
                    with self.engine.journal.transaction() as tx:
                        base_raw = tx.meta("dydx_demo_baseline")
                        base = json.loads(base_raw) if base_raw else None
                        pairs = base.get("evidence", {}).get("observed_numeric_ids") if isinstance(base, dict) else None
                        baseline_ok = (isinstance(base, dict) and base.get("fingerprint") == self.fingerprint
                                       and isinstance(pairs, list) and all(isinstance(item, (tuple, list)) and len(item) == 2
                                           and item[0] != pair[0] for item in pairs))
                    if (baseline_ok and self.resolve_pair(local_id) == pair
                            and self._verify_account_rounds(terminal_event, rounds, cursor, commit=False)):
                        with self.engine.journal.transaction() as tx:
                            pending_key = f"dydx_absence_pending:{intent['intent_id']}"
                            if (tx.one_current("intents", "intent_id", intent) is None
                                    or tx.meta(key) != prior_raw or tx.meta(pending_key) != existing_pending
                                    or tx.meta("dydx_demo_baseline") != base_raw or self.client.current_stream_cursor() != cursor):
                                return "retry"
                            tx.execute("DELETE FROM meta WHERE key=?", (key,))
                            tx.execute("DELETE FROM meta WHERE key=?", (pending_key,))
                            tx.emit("dydx.order.inference_superseded_by_venue_report", intent["intent_id"],
                                    {"local_id": local_id, "venue_id": _candidate_venue, "cursor": list(cursor)})
                        self._absence_group = None
                        self._absence_proofs.clear()
                        self._absence_reproof.clear()
                        self._absence_observation = None
                        self._absence_last_monotonic.clear()
                        self._candidate_rounds.pop(local_id, None)
                        return "order_row_appeared"
                if self.resolve_pair(local_id) != pair or not self._verify_account_rounds(event, rounds, cursor, commit=False):
                    self._reset_absence(key, local_id)
                    return "retry"
                if effective_phase == "account":
                    self._pending_account = (deepcopy(event), deepcopy(rounds), cursor)
                    return True
                if ready_existing:
                    return True if phase == "prove" else "retry"
                with self.engine.journal.transaction() as tx:
                    current = tx.one_current("intents", "intent_id", intent)
                    if current is None or self.client.current_stream_cursor() != cursor or tx.meta(key) != prior_raw:
                        return "retry"
                    previous = prior if isinstance(prior, dict) and prior.get("identity") == identity else {}
                    subject = {"client_order_id": local_id, **previous}
                    verdict, absence_evidence = resolve_absence(subject, Snapshot((), {}, frozenset(), True), found=False,
                        now=self.engine.clock(), visibility_delay_seconds=capabilities("DYDX").visibility_delay_seconds)
                    stored_verdict = terminal_verdict if verdict == "not_found" else verdict
                    tx.set_meta(key, json.dumps({"identity": identity, "verdict": stored_verdict, **absence_evidence}, sort_keys=True))
                    self._absence_last_monotonic[local_id] = self._absence_monotonic()
                    if verdict != "not_found":
                        return "retry"
                    # A retry or cursor change deletes the sampling records; this persistent marker must be kept until the account group commits.
                    provenance = {"kind": "client_inferred_gtb_expired_no_fills", "source": "local_inference",
                                  "observed_raw_status": marker["observed_raw_status"], "venue_unverified": True,
                                  "observed_explicit_zero_filled": marker["observed_explicit_zero_filled"],
                                  "observed_total_filled_present": marker["observed_total_filled_present"],
                                  "candidate_origin_cursor": marker["candidate_origin_cursor"],
                                  "observed_fields_sha256": marker["observed_fields_sha256"],
                                  "identity": identity, "observation": absence_evidence} if _candidate_venue is not None else None
                    tx.set_meta(f"dydx_absence_pending:{intent['intent_id']}",
                                json.dumps(provenance, sort_keys=True) if provenance is not None else "pending")
                    tx.emit("dydx.order.candidate_expiry_inferred" if provenance is not None else "dydx.order.absence_verified",
                            intent["intent_id"], provenance if provenance is not None else {"identity": identity, **absence_evidence})
                self._absence_proofs[local_id] = identity
                return (True if phase == "prove" and all(member["local_id"] in self._absence_proofs for member in group["members"])
                        else "retry")
        except asyncio.CancelledError:
            if "key" in locals():
                self._reset_absence(key, local_id)
            raise
        except (AttributeError, KeyError, TypeError, ValueError, TimeoutError, ConnectionError, OSError, InvalidOperation):
            if "key" in locals():
                self._reset_absence(key, local_id)
            return "retry"
        except RuntimeError as error:
            if "key" in locals():
                self._reset_absence(key, local_id)
            LOGGER.warning("dYdX absence observation failed: %s", type(error).__name__)
            return "retry"

    def _reset_absence(self, key: str, local_id: str) -> None:
        """An error or conflict interrupts the continuous absence; the old cycle cannot be inherited."""
        with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
            group = self._absence_group or {}
            for member in group.get("members", []):
                intent = tx.one("SELECT intent_id, state FROM intents WHERE client_order_id = ?", (member["local_id"],))
                if intent:
                    # A local not-found is not a venue rejection; after any interruption the already rejected members must be included in the new round of proof.
                    if intent["state"] == "rejected":
                        self._absence_reproof.add(member["local_id"])
                    account_store.delete_meta(tx, f"dydx_absence:{intent['intent_id']}")
            account_store.delete_meta(tx, key)
            self._absence_proofs.clear()
            self._absence_group = None
            self._absence_observation = None
            self._absence_last_monotonic.clear()

    def thaw_account(self, cursor: tuple[int, int]) -> bool:
        """After checking the consumed watermark once more, update net positions, the fill watermark and the balance in one journal transaction."""
        pending = self._pending_account
        if pending is None or pending[2] != cursor:
            return False
        self._pending_account = None
        absence = pending[0].get("absence")
        candidate = pending[0].get("candidate")
        if (isinstance(absence, dict)
                and any(self.resolve_pair(member["local_id"]) != (member["numeric_id"], member["metadata"])
                        for member in absence["group"])):
            return False
        if isinstance(candidate, dict):
            marker = {key: value for key, value in candidate.items() if key != "phase"}
            proof = self._candidate_rounds.get(candidate["local_id"])
            if (self.resolve_pair(candidate["local_id"]) != (candidate["numeric_id"], candidate["metadata"])
                    or not proof or proof["marker"] != marker or proof["count"] < 3):
                return False
        if not self._verify_account_rounds(pending[0], pending[1], cursor, commit=True):
            return False
        with self.engine._dydx_order_gate:
            if self.invalid or self.client.current_stream_cursor() != cursor:
                return False
            self._verified_account_anchor = _account_signature(pending[1][1])
            self.account_frozen = False
            if isinstance(absence, dict):
                self._absence_proofs.clear()
                self._absence_group = None
                self._absence_reproof.clear()
            if isinstance(candidate, dict):
                self._candidate_rounds.pop(candidate["local_id"], None)
            return True

    def _verify_account_rounds(self, event: dict[str, Any], rounds: list[dict[str, Any]],
                               cursor: tuple[int, int], *, commit: bool) -> bool:
        try:
            minimum = event["minimum_height"]
            if len(rounds) != 2 or self.client.current_stream_cursor() != cursor:
                return _rejected("verify@1540")
            if "zero_fill" in event or "absence" in event or "candidate" in event:
                # A zero fill cannot explain an account change; a mixed group accepts only real fills and checkable absolute asset updates from the private stream.
                mixed = "absence" in event and bool(event["verified_fills"])
                absence = event.get("absence")
                candidate = absence.get("candidate_venue_id") if isinstance(absence, dict) else None
                candidate_ok = (isinstance(candidate, str) and self._candidate_expiry_matches(
                    cursor, absence["local_id"], candidate))
                terminal = event.get("candidate")
                terminal_ok = (isinstance(terminal, dict) and self._candidate_terminal_matches(
                    cursor, terminal["local_id"], terminal["venue_id"]))
                if (not self.account_frozen or self._verified_account_anchor is None
                        or (getattr(self.client, "_unverified_order_candidate", False) and not (candidate_ok or terminal_ok))
                        or (candidate is not None and (not candidate_ok or mixed))
                        or (terminal is not None and (not terminal_ok or mixed))
                        or (not mixed and (event["position_updates"] or event["asset_updates"] or event["verified_fills"]))
                        or (mixed and any(not _mixed_account_evidence(self._verified_account_anchor, account, event)
                                          for account in rounds))
                        or (not mixed and any(_account_signature(account) != self._verified_account_anchor for account in rounds))):
                    return _rejected("verify@1559")
            if "zero_fill" in event and (self._absence_group is not None or self._absence_proofs or self._absence_reproof):
                return _rejected("verify@1561")
            for account in rounds:
                wallet, subaccount = account["address"], account["subaccount_number"]
                height, age = account["indexer_height"], account["response_age_seconds"]
                if (type(subaccount) is not int or hashlib.sha256(f"{wallet}:{subaccount}".encode("ascii")).hexdigest() != self.fingerprint
                        or type(height) is not int or height < minimum
                        or type(account["chain_height"]) is not int or not 0 <= account["chain_height"] - height <= 10
                        or type(account["chain_head_age_ns"]) is not int or not 0 <= account["chain_head_age_ns"] <= 60_000_000_000
                        or (age is not None and (type(age) is not int or not 0 <= age <= 5))
                        or not isinstance(account["open_positions"], list) or not isinstance(account["asset_positions"], list)
                        or not isinstance(account["open_orders"], list)
                        or not isinstance(account["fills"], list) or not isinstance(account["observed_fill_ids"], list)
                        or not isinstance(account["observed_numeric_ids"], list)
                        or any(not isinstance(pair, (list, tuple)) or len(pair) != 2
                               or any(type(value) is not int or not 0 <= value <= 0xFFFFFFFF for value in pair)
                               for pair in account["observed_numeric_ids"])
                        or account.get("account_verified") is not True or account.get("history_complete") is not True
                        or type(account.get("open_order_count")) is not int or account["open_order_count"] != len(account["open_orders"])
                        or type(account.get("open_position_count")) is not int or account["open_position_count"] != len(account["open_positions"])
                        or type(account["checked_at_ns"]) is not int):
                    return _rejected("verify@1581")
                if not Decimal(str(account["equity"])).is_finite() or not Decimal(str(account["free_collateral"])).is_finite():
                    return _rejected("verify@1583")
                if _account_signature(account) is None:
                    return _rejected("verify@1585")
            if rounds[1]["checked_at_ns"] - rounds[0]["checked_at_ns"] < 1_000_000_000:
                return _rejected("verify@1587")
            # Private-stream frames give absolute account changes; only the last value of each instrument/asset is compared.
            last_positions = {item["market"]: item for item in event["position_updates"]}
            last_assets = {item["asset_id"]: item for item in event["asset_updates"]}
            for account in rounds:
                remote_positions = {item["market"]: item for item in account["open_positions"]}
                remote_assets = {item["asset_id"]: item for item in account["asset_positions"]}
                if len(remote_positions) != len(account["open_positions"]) or len(remote_assets) != len(account["asset_positions"]):
                    return _rejected("verify@1595")
                for market, update in last_positions.items():
                    if (update["address"] != account["address"] or update["subaccount_number"] != account["subaccount_number"]):
                        return _rejected("verify@1598")
                    quantity = Decimal(str(update["size"]))
                    remote = remote_positions.get(market)
                    if update["status"] == "CLOSED" and quantity == 0:
                        if remote is not None:
                            return _rejected("verify@1603")
                    elif (update["status"] != "OPEN" or update["side"] not in {"LONG", "SHORT"} or remote is None
                          or remote["side"] != update["side"] or Decimal(str(remote["size"])) != quantity):
                        return _rejected("verify@1606")
                for asset_id, update in last_assets.items():
                    if (update["address"] != account["address"] or update["subaccount_number"] != account["subaccount_number"]):
                        return _rejected("verify@1609")
                    remote = remote_assets.get(asset_id)
                    quantity = Decimal(str(update["size"]))
                    if remote is None:
                        if quantity != 0:
                            return _rejected("verify@1614")
                    elif (remote["symbol"] != update["symbol"] or remote["side"] != update["side"]
                          or Decimal(str(remote["size"])) != quantity):
                        return _rejected("verify@1617")
            stable_positions = lambda account: sorted(
                (p["market"], p["side"], p["status"], Decimal(str(p["size"])), Decimal(p["net_funding"]))
                for p in account["open_positions"])
            stable_assets = lambda account: sorted(
                (a["asset_id"], a["symbol"], a["side"], Decimal(str(a["size"]))) for a in account["asset_positions"])
            if (stable_positions(rounds[0]) != stable_positions(rounds[1])
                    or stable_assets(rounds[0]) != stable_assets(rounds[1])
                    or rounds[0]["open_orders"] != rounds[1]["open_orders"]
                    or {tuple(pair) for pair in rounds[0]["observed_numeric_ids"]} !=
                       {tuple(pair) for pair in rounds[1]["observed_numeric_ids"]}
                    or sorted(json.dumps(item, sort_keys=True) for item in rounds[0]["observed_order_identities"]) !=
                       sorted(json.dumps(item, sort_keys=True) for item in rounds[1]["observed_order_identities"])
                    or sorted(rounds[0]["fills"], key=lambda r: r["trade_id"]) != sorted(rounds[1]["fills"], key=lambda r: r["trade_id"])
                    or set(rounds[0]["observed_fill_ids"]) != set(rounds[1]["observed_fill_ids"])):
                return _rejected("verify@1632")
            if "zero_fill" not in event and self._verified_account_anchor is not None:
                # Fills and funding may arrive concurrently; while the position still exists, unexplained funding must not be silently written into the anchor along with the fills.
                prior_funding = {position[0]: position[-1] for position in self._verified_account_anchor[3]}
                latest = _account_signature(rounds[1])
                for position in latest[3]:
                    if position[-1] != prior_funding.get(position[0], Decimal(0)):
                        return _rejected("verify@1639")
            seen = {fill["trade_id"]: fill for fill in rounds[1]["fills"]}
            for fill in event["verified_fills"]:
                height = fill["created_at_height"]
                report = seen.get(fill["trade_id"])
                if (type(height) is not int or not 0 < height <= minimum or report is None
                        or report["venue_order_id"] != fill["venue_order_id"]):
                    return _rejected("verify@1646")
        except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, UnicodeError) as error:
            return _rejected("verify@1648", type(error).__name__)
        with self.engine._dydx_order_gate, self.engine.journal.transaction() as tx:
            absence = event.get("absence")
            terminal = event.get("candidate")
            if (self.invalid or self.client.current_stream_cursor() != cursor
                    or not self._local_ready(tx, require_bound=True, allow_operations=True,
                        allow_open=absence is None and "zero_fill" not in event and terminal is None,
                        absence_local_ids=tuple(member["local_id"] for member in absence["group"])
                        if isinstance(absence, dict) and absence["phase"] == "prove" else (),
                        absence_group=tuple(member["local_id"] for member in absence["group"])
                        if isinstance(absence, dict) else ((terminal["local_id"],) if isinstance(terminal, dict)
                                                           and terminal.get("expiry_transition") else ()),
                        candidate_local_ids=(terminal["local_id"],) if isinstance(terminal, dict) and terminal["phase"] == "prove" else (),
                        candidate_group=(terminal["local_id"],) if isinstance(terminal, dict) else ())):
                return _rejected("verify@1662")
            evidence = {"observed_fill_ids": rounds[1]["observed_fill_ids"], "rounds": rounds}
            if not self._history_matches(tx, evidence, rounds[1]["open_positions"]):
                return _rejected("verify@1665")
            for fill in event["verified_fills"]:
                owner = tx.one("SELECT i.venue_order_id FROM fills f JOIN intents i ON f.client_order_id = i.client_order_id "
                               "WHERE f.venue = 'DYDX' AND f.trade_id = ?", (fill["trade_id"],))
                if owner is None or owner["venue_order_id"] != fill["venue_order_id"]:
                    return _rejected("verify@1670")
            if absence is not None and event["verified_fills"]:
                # Every real fill not yet booked into the net position must be included in this private-stream evidence; an aggregated net amount cannot hide a missing fill.
                evidence_ids = {fill["trade_id"] for fill in event["verified_fills"]}
                if len(evidence_ids) != len(event["verified_fills"]):
                    return _rejected("verify@1675")
                represented_by_order: dict[str, Decimal] = {}
                for row in tx.all("SELECT client_order_id, trade_id, quantity FROM fills WHERE venue='DYDX'"):
                    if row["trade_id"] in evidence_ids:
                        local_id = row["client_order_id"]
                        represented_by_order[local_id] = represented_by_order.get(local_id, Decimal(0)) + Decimal(str(row["quantity"]))
                for pending in tx.all("SELECT client_order_id, filled_quantity, reconciled_filled FROM intents"):
                    delta = Decimal(str(pending["filled_quantity"])) - Decimal(str(pending["reconciled_filled"]))
                    represented = represented_by_order.get(pending["client_order_id"], Decimal(0))
                    if delta != represented:
                        return _rejected("verify@1685")
            open_orders = self._open_order_info(tx, rounds[1]["open_orders"])
            if open_orders is None:
                return _rejected("verify@1688")
            updates = self._position_updates(tx, rounds[1]["open_positions"], open_orders)
            if updates is None:
                return _rejected("verify@1691")
            verified = self._verified_local_ids(tx, rounds[1]["observed_numeric_ids"], rounds[1]["observed_order_identities"], terminal)
            if verified is None:
                return _rejected("verify@1694")
            if isinstance(terminal, dict):
                local_id, venue_id = terminal["local_id"], terminal["venue_id"]
                intent = tx.one("SELECT * FROM intents WHERE client_order_id=?", (local_id,))
                raw = tx.meta(f"dydx_prepared:{intent['intent_id']}") if intent else None
                prepared = json.loads(raw) if raw else None
                details = prepared.get("details") if isinstance(prepared, dict) else None
                mapping_raw = tx.meta(f"dydx_client_id:{intent['intent_id']}") if intent else None
                mapping = json.loads(mapping_raw) if mapping_raw else None
                marker_raw = tx.meta(f"dydx_terminal_pending:{intent['intent_id']}") if intent else None
                marker = {key: value for key, value in terminal.items() if key != "phase"}
                instance = tx.one("SELECT mode, spec FROM instances WHERE instance_id=?", (intent["instance_id"],)) if intent else None
                account = instance["spec"].get("dydx_account") if instance and isinstance(instance["spec"], dict) else None
                signature = self._verified_account_anchor
                transition = bool(terminal.get("expiry_transition"))
                transition_group = (transition and self._absence_group is not None
                    and [item["local_id"] for item in self._absence_group.get("members", [])] == [local_id]
                    and not self._absence_reproof and set(self._absence_proofs) <= {local_id})
                if (not self._candidate_terminal_matches(cursor, local_id, venue_id)
                        or not any(str(key) == local_id and list(value.get("cursor", ())) == terminal.get("candidate_origin_cursor")
                                   and value.get("observed_fields_sha256") == terminal.get("observed_fields_sha256")
                                   and value.get("status") == terminal.get("observed_raw_status")
                                   for key, value in self.client._demo_order_candidates.items())
                        or ((self._absence_group is not None or self._absence_proofs or self._absence_reproof) and not transition_group)
                        or (transition and (terminal["phase"] != "prove" or intent is None or intent["state"] != "unresolved"))
                        or intent is None or intent["state"] not in ({"unresolved", "cancelled"} if terminal["phase"] == "prove" else {"cancelled"})
                        or (intent["venue_order_id"] is not None and intent["venue_order_id"] != venue_id)
                        or (terminal["phase"] == "account" and intent["venue_order_id"] != venue_id)
                        or (terminal["phase"] == "account" and (not marker_raw or json.loads(marker_raw) != marker))
                        or intent["order_type"] != "MARKET" or intent["origin"] != "strategy" or intent["side"] not in {"BUY", "SELL"}
                        or not instance or instance["mode"] != DEMO or not isinstance(account, dict)
                        or account.get("wallet_address") != signature[0] or account.get("subaccount") != signature[1]
                        or str(getattr(self.client, "account_id", "")) != f"DYDX-{signature[0]}-{signature[1]}"
                        or not isinstance(details, dict) or not _complete_persisted_prepared(details)
                        or prepared.get("intent_id") != intent["intent_id"]
                        or prepared.get("local_id") != local_id or prepared.get("fingerprint") != self.fingerprint
                        or details.get("account_address") != signature[0] or details.get("subaccount_number") != signature[1]
                        or details.get("instrument_id") != intent["instrument_id"]
                        or details.get("side") != {"BUY": 1, "SELL": 2}[intent["side"]]
                        or details.get("reduce_only") != bool(intent["reduce_only"])
                        or details.get("good_til_block") != terminal["good_til_block"] or minimum <= terminal["good_til_block"]
                        or (details.get("client_order_id"), details.get("client_metadata")) != (terminal["numeric_id"], terminal["metadata"])
                        or not _prepared_amounts_match(details) or Decimal(str(details.get("quantity"))) != Decimal(str(intent["quantity"]))
                        or mapping != {"intent_id": intent["intent_id"], "local_id": local_id, "fingerprint": self.fingerprint,
                                       "numeric_id": terminal["numeric_id"], "metadata": terminal["metadata"]}
                        or Decimal(str(intent["filled_quantity"])) != 0 or Decimal(str(intent["reconciled_filled"])) != 0
                        or tx.one("SELECT 1 FROM fills WHERE venue='DYDX' AND client_order_id=? LIMIT 1", (local_id,))
                        or any(fill.get("venue_order_id") == venue_id for row in rounds for fill in row["fills"])
                        or not any(row[1] == intent["intent_id"] and row[2] == local_id for row in verified)):
                    return _rejected("verify@1743")
            if "zero_fill" in event:
                zero = event["zero_fill"]
                intent = intents_store.by_client_order_id(tx, zero["local_id"])
                prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}") if intent else None
                prepared = json.loads(prepared_raw) if prepared_raw else None
                instance = (tx.one("SELECT mode, spec FROM instances WHERE instance_id = ?", (intent["instance_id"],))
                            if intent and intent["instance_id"] else None)
                account = instance["spec"].get("dydx_account") if instance and isinstance(instance["spec"], dict) else None
                signature = self._verified_account_anchor
                if (intent is None or intent["state"] != "cancelled" or intent["venue_order_id"] != zero["venue_id"]
                        or not self.account_frozen or signature is None
                        or any(_account_signature(row) != signature for row in rounds)
                        or not instance or instance["mode"] != DEMO or not isinstance(account, dict)
                        or account.get("wallet_address") != signature[0] or account.get("subaccount") != signature[1]
                        or str(getattr(self.client, "account_id", "")) != f"DYDX-{signature[0]}-{signature[1]}"
                        or Decimal(str(intent["filled_quantity"])) != 0 or Decimal(str(intent["reconciled_filled"])) != 0
                        or tx.one("SELECT 1 FROM fills WHERE venue = 'DYDX' AND client_order_id = ? LIMIT 1", (zero["local_id"],))
                        or not isinstance(prepared, dict) or prepared.get("details", {}).get("good_til_block") != zero["good_til_block"]
                        or minimum != zero["good_til_block"] + 1
                        or not any(row[1] == intent["intent_id"] and row[2] == zero["local_id"] for row in verified)):
                    return _rejected("verify@1764")
            if absence is not None:
                intent = intents_store.by_client_order_id(tx, absence["local_id"])
                prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}") if intent else None
                prepared = json.loads(prepared_raw) if prepared_raw else None
                details = prepared.get("details") if isinstance(prepared, dict) else None
                mapping_raw = tx.meta(f"dydx_client_id:{intent['intent_id']}") if intent else None
                mapping = json.loads(mapping_raw) if mapping_raw else None
                instance = (tx.one("SELECT mode, spec FROM instances WHERE instance_id = ?", (intent["instance_id"],))
                            if intent and intent["instance_id"] else None)
                account = instance["spec"].get("dydx_account") if instance and isinstance(instance["spec"], dict) else None
                signature = self._verified_account_anchor
                candidate = absence.get("candidate_venue_id")
                if candidate is not None:
                    baseline_raw = tx.meta("dydx_demo_baseline")
                    baseline = json.loads(baseline_raw) if baseline_raw else None
                    pairs = baseline.get("evidence", {}).get("observed_numeric_ids") if isinstance(baseline, dict) else None
                    pending_raw = tx.meta(f"dydx_absence_pending:{intent['intent_id']}") if intent else None
                    pending = json.loads(pending_raw) if pending_raw and pending_raw != "pending" else None
                    inferred = (tx.one("SELECT payload FROM events WHERE type='intent.changed' AND subject=? "
                                       "ORDER BY seq DESC LIMIT 1", (intent["intent_id"],)) if intent else None)
                    if (not self._candidate_expiry_matches(cursor, absence["local_id"], candidate)
                            or not any(str(key) == absence["local_id"] and value.get("status") == absence.get("observed_raw_status")
                                       and value.get("explicit_zero_filled") == absence.get("observed_explicit_zero_filled")
                                       and value.get("total_filled_present") == absence.get("observed_total_filled_present")
                                       and list(value.get("cursor", ())) == absence.get("candidate_origin_cursor")
                                       and value.get("observed_fields_sha256") == absence.get("observed_fields_sha256")
                                       for key, value in self.client._demo_order_candidates.items())
                            or len(absence["group"]) != 1
                            or not isinstance(baseline, dict) or baseline.get("fingerprint") != self.fingerprint
                            or not isinstance(pairs, list) or any(not isinstance(pair, (tuple, list)) or len(pair) != 2 for pair in pairs)
                            or any(pair[0] == absence["numeric_id"] for pair in pairs)
                            or any(order.get("venue_order_id") == candidate for row in rounds
                                   for order in row["observed_order_identities"])
                            or any(fill.get("venue_order_id") == candidate for row in rounds for fill in row["fills"])
                            or (intent is not None and intent["state"] == "rejected" and
                                (not isinstance(pending, dict) or pending.get("kind") != "client_inferred_gtb_expired_no_fills"
                                 or pending.get("source") != "local_inference" or pending.get("venue_unverified") is not True
                                 or not isinstance(pending.get("identity"), dict)
                                 or pending.get("identity", {}).get("candidate_venue_id") != candidate
                                 or (absence["phase"] == "account" and any(pending.get(key) != absence.get(key) for key in
                                    ("observed_explicit_zero_filled", "observed_total_filled_present", "candidate_origin_cursor",
                                     "observed_fields_sha256", "observed_raw_status")))
                                 or not isinstance(inferred, dict) or inferred["payload"].get("state") != "rejected"
                                 or inferred["payload"].get("reason") != "client_inferred_gtb_expired_no_fills"))):
                        return _rejected("verify@1809")
                if (not self.account_frozen or signature is None
                        or (event["verified_fills"] and any(not _mixed_account_evidence(signature, row, event) for row in rounds))
                        or (not event["verified_fills"] and any(_account_signature(row) != signature for row in rounds))
                        or intent is None or intent["state"] != ("unresolved" if absence["phase"] == "prove"
                                                                  and absence["local_id"] not in self._absence_reproof else "rejected")
                        or intent["venue_order_id"] is not None or intent["order_type"] != "MARKET"
                        or intent["side"] not in {"BUY", "SELL"} or intent["origin"] != "strategy"
                        or not instance or instance["mode"] != DEMO or not isinstance(account, dict)
                        or account.get("wallet_address") != signature[0] or account.get("subaccount") != signature[1]
                        or str(getattr(self.client, "account_id", "")) != f"DYDX-{signature[0]}-{signature[1]}"
                        or not isinstance(details, dict) or prepared.get("intent_id") != intent["intent_id"]
                        or prepared.get("local_id") != absence["local_id"] or prepared.get("fingerprint") != self.fingerprint
                        or details.get("account_address") != signature[0] or details.get("subaccount_number") != signature[1]
                        or details.get("instrument_id") != intent["instrument_id"]
                        or details.get("side") != {"BUY": 1, "SELL": 2}[intent["side"]]
                        or details.get("reduce_only") != bool(intent["reduce_only"])
                        or details.get("good_til_block") != absence["good_til_block"]
                        or (details.get("client_order_id"), details.get("client_metadata")) != (absence["numeric_id"], absence["metadata"])
                        or not _prepared_amounts_match(details) or Decimal(str(details.get("quantity"))) != Decimal(str(intent["quantity"]))
                        or mapping != {"intent_id": intent["intent_id"], "local_id": absence["local_id"],
                                       "fingerprint": self.fingerprint, "numeric_id": absence["numeric_id"],
                                       "metadata": absence["metadata"]}
                        or minimum <= absence["good_til_block"]
                        or Decimal(str(intent["filled_quantity"])) != 0 or Decimal(str(intent["reconciled_filled"])) != 0
                        or tx.one("SELECT 1 FROM fills WHERE venue = 'DYDX' AND client_order_id = ? LIMIT 1", (absence["local_id"],))
                        or any(order.get("numeric_id") == absence["numeric_id"] for row in rounds
                               for order in row["observed_order_identities"])):
                    return _rejected("verify@1837")
                members = absence["group"]
                if (not isinstance(members, list) or not members
                        or len({member["local_id"] for member in members}) != len(members)
                        or len({member["numeric_id"] for member in members}) != len(members)):
                    return _rejected("verify@1842")
                for member in members:
                    # Every concurrent intent has to prove its own numeric ID, its prepared order and that it has no real fills.
                    other = intents_store.by_client_order_id(tx, member["local_id"])
                    raw = tx.meta(f"dydx_prepared:{other['intent_id']}") if other else None
                    record = json.loads(raw) if raw else None
                    saved = record.get("details") if isinstance(record, dict) else None
                    mapping_raw = tx.meta(f"dydx_client_id:{other['intent_id']}") if other else None
                    mapped = json.loads(mapping_raw) if mapping_raw else None
                    other_instance = (tx.one("SELECT mode, spec FROM instances WHERE instance_id = ?", (other["instance_id"],))
                                      if other and other["instance_id"] else None)
                    other_account = (other_instance["spec"].get("dydx_account")
                                     if other_instance and isinstance(other_instance["spec"], dict) else None)
                    if (other is None or other["state"] not in {"unresolved", "rejected"}
                            or (absence["phase"] == "account" and other["state"] != "rejected")
                            or (other["state"] == "rejected" and member["local_id"] not in self._absence_proofs
                                and member["local_id"] not in self._absence_reproof)
                            or other["venue_order_id"] is not None or other["order_type"] != "MARKET"
                            or other["origin"] != "strategy" or other["side"] not in {"BUY", "SELL"}
                            or not other_instance or other_instance["mode"] != DEMO or not isinstance(other_account, dict)
                            or other_account.get("wallet_address") != signature[0] or other_account.get("subaccount") != signature[1]
                            or not isinstance(saved, dict) or record.get("fingerprint") != self.fingerprint
                            or record.get("intent_id") != other["intent_id"] or record.get("local_id") != member["local_id"]
                            or saved.get("account_address") != signature[0] or saved.get("subaccount_number") != signature[1]
                            or saved.get("instrument_id") != other["instrument_id"]
                            or saved.get("side") != {"BUY": 1, "SELL": 2}[other["side"]]
                            or saved.get("reduce_only") != bool(other["reduce_only"])
                            or saved.get("good_til_block") != member["good_til_block"] or minimum <= member["good_til_block"]
                            or (saved.get("client_order_id"), saved.get("client_metadata")) != (member["numeric_id"], member["metadata"])
                            or not _prepared_amounts_match(saved) or Decimal(str(saved.get("quantity"))) != Decimal(str(other["quantity"]))
                            or mapped != {"intent_id": other["intent_id"], "local_id": member["local_id"],
                                          "fingerprint": self.fingerprint, "numeric_id": member["numeric_id"],
                                          "metadata": member["metadata"]}
                            or Decimal(str(other["filled_quantity"])) != 0 or Decimal(str(other["reconciled_filled"])) != 0
                            or tx.one("SELECT 1 FROM fills WHERE venue='DYDX' AND client_order_id=? LIMIT 1", (member["local_id"],))
                            or any(order.get("numeric_id") == member["numeric_id"] for row in rounds
                                   for order in row["observed_order_identities"])):
                        return _rejected("verify@1879")
            if commit:
                if self.store is None:
                    return _rejected("verify@1882")
                history_ids = rounds[1]["observed_fill_ids"]
                anchor = _anchor_record(rounds[1], self.fingerprint, cursor, "reconciled", history_ids)
                if anchor is None or _read_anchor_record(anchor[0], self.fingerprint, history_ids) is None:
                    return _rejected("verify@1886")
                terminal_record = None
                if isinstance(terminal, dict):
                    terminal_intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id=?", (terminal["local_id"],))
                    proof = self._candidate_rounds.get(terminal["local_id"])
                    raw_terminal = [row for row in rounds[1]["observed_order_identities"]
                                    if row.get("numeric_id") == terminal["numeric_id"]]
                    digest = hashlib.sha256(json.dumps(raw_terminal, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    if not terminal_intent or not proof or proof["count"] < 3 or proof["digest"] != digest:
                        return _rejected("verify@1895")
                    terminal_record = {**{key: value for key, value in terminal.items() if key != "phase"},
                                       "fingerprint": self.fingerprint, "intent_id": terminal_intent["intent_id"],
                                       "raw_order_sha256": digest}
                candidate_saved = None
                if isinstance(absence, dict) and absence.get("candidate_venue_id") is not None:
                    candidate_intent = tx.one("SELECT intent_id FROM intents WHERE client_order_id=?", (absence["local_id"],))
                    candidate_saved = tx.meta(f"dydx_absence_pending:{candidate_intent['intent_id']}") if candidate_intent else None
                    if not candidate_saved or candidate_saved == "pending":
                        return _rejected("verify@1904")
                try:
                    # Persist the external number tombstones first, then commit the account projection; the two databases cannot commit atomically, so a failure can only freeze conservatively.
                    self.store.record_observed_ids([pair[0] for pair in rounds[1]["observed_numeric_ids"]], verified)
                except DydxClientIdError as error:
                    return _rejected("verify@1909", type(error).__name__)
                self._apply_positions(tx, updates, rounds[1])
                tx.set_meta("dydx_verified_anchor", anchor[0])
                if terminal_record is not None:
                    tx.set_meta(f"dydx_terminal_verified:{terminal_record['intent_id']}", json.dumps(terminal_record, sort_keys=True))
                    tx.execute("DELETE FROM meta WHERE key=?", (f"dydx_terminal_pending:{terminal_record['intent_id']}",))
                if isinstance(absence, dict):
                    # Committed in the same transaction as the account, positions and fill watermark, so a restart does not miss a rejection group that is not yet verified.
                    for member in absence["group"]:
                        row = tx.one("SELECT intent_id FROM intents WHERE client_order_id = ?", (member["local_id"],))
                        if absence.get("candidate_venue_id") is not None:
                            # Keep a traceable tombstone after the account commit; when this UUID/numeric ID is observed later it must not be claimed silently.
                            tx.set_meta(f"dydx_candidate_tombstone:{row['intent_id']}", candidate_saved)
                        account_store.delete_meta(tx, f"dydx_absence:{row['intent_id']}")
                        account_store.delete_meta(tx, f"dydx_absence_pending:{row['intent_id']}")
                tx.set_meta("dydx_history_seen", json.dumps({"fingerprint": self.fingerprint,
                    "chain_id": "dydx-testnet-4", "fill_ids": rounds[1]["observed_fill_ids"]}, sort_keys=True))
                if self._read_committed_anchor(tx) is None:
                    raise ValueError("dYdX reconciled anchor and history mismatch")
                tx.emit("dydx.account.reconciled", self.engine.config.trading_account_key,
                        {"cursor": cursor, "indexer_height": rounds[1]["indexer_height"],
                         "response_age_seconds": rounds[1]["response_age_seconds"]})
            return True

    def _intent(self, local_id: str) -> dict[str, Any]:
        row = intents_store.by_client_order_id(self.engine.journal, local_id)
        if row is None:
            raise ValueError("dYdX intent is unavailable")
        return row

    def reserve(self, local_id: str) -> tuple[int, int]:
        """The intent is committed first, then the ID is allocated persistently, and finally it is recorded in the journal; after any failure nothing may be sent."""
        with self.engine._dydx_order_gate:
            if self.invalid or not self.committed or self.store is None or self.account_frozen:
                raise ValueError("dYdX account identity store is unavailable")
            intent = self._intent(local_id)
            if intent["state"] != "new":
                raise ValueError("dYdX intent is not new")
            pair = self.store.reserve(intent["intent_id"], local_id)
            mapping = {"intent_id": intent["intent_id"], "local_id": local_id, "fingerprint": self.fingerprint,
                       "numeric_id": pair[0], "metadata": pair[1]}
            with self.engine.journal.transaction() as tx:
                current = tx.one("SELECT intent_id, state FROM intents WHERE client_order_id = ?", (local_id,))
                if current != {"intent_id": intent["intent_id"], "state": "new"}:
                    raise ValueError("dYdX intent changed during ID reservation")
                key = f"dydx_client_id:{intent['intent_id']}"
                old = tx.meta(key)
                if old is not None and json.loads(old) != mapping:
                    raise ValueError("dYdX journal ID mapping conflicts")
                tx.set_meta(key, json.dumps(mapping, sort_keys=True))
                tx.emit("dydx.client_id.reserved", intent["intent_id"], mapping)
            return pair

    def resolve_pair(self, local_id: str) -> tuple[int, int] | None:
        with self.engine._dydx_order_gate:
            if self.invalid or not self.committed or self.store is None:
                return None
            try:
                intent = self._intent(local_id)
                pair = self.store.lookup(intent["intent_id"], local_id)
                value = self.engine.journal.query_one("SELECT value FROM meta WHERE key = ?",
                                                      (f"dydx_client_id:{intent['intent_id']}",))
                expected = {"intent_id": intent["intent_id"], "local_id": local_id, "fingerprint": self.fingerprint,
                            "numeric_id": pair[0], "metadata": pair[1]}
                return pair if value and json.loads(value["value"]) == expected else None
            except Exception:
                return None

    def are_order_fills_committed(self, local_id: str, venue_order_id: str, expected_filled_quantity: str,
                                  expected_trade_ids: tuple[str, ...]) -> bool:
        """A terminal event may be handed to the execution engine only after all real fills of that order have been booked in the same transaction."""
        if (not isinstance(local_id, str) or not local_id.strip() or local_id == "None"
                or not isinstance(venue_order_id, str) or not venue_order_id.strip() or venue_order_id == "None"
                or not isinstance(expected_filled_quantity, str) or not expected_filled_quantity.strip()
                or not isinstance(expected_trade_ids, tuple)
                or any(not isinstance(trade, str) or not trade.strip() or trade == "None" for trade in expected_trade_ids)
                or len(set(expected_trade_ids)) != len(expected_trade_ids)):
            return False
        try:
            expected = Decimal(expected_filled_quantity)
            if not expected.is_finite() or expected < 0:
                return False
            # Follows the order-placement lock order gate -> persistent ID -> journal; no lock is held across a network or async wait.
            with self.engine._dydx_order_gate:
                if self.invalid or not self.committed or self.store is None:
                    return False
                pair = self.resolve_pair(local_id)
                wallet = getattr(self.client, "_wallet_address", None)
                number = getattr(self.client, "_subaccount", None)
                account_id = getattr(self.client, "account_id", None)
                if (pair is None or not isinstance(wallet, str) or not wallet or type(number) is not int
                        or not 0 <= number <= 127 or account_id is None
                        or str(account_id) != f"DYDX-{wallet}-{number}"
                        or hashlib.sha256(f"{wallet}:{number}".encode("ascii")).hexdigest() != self.fingerprint):
                    return False
                with self.engine.journal.transaction() as tx:
                    intent = intents_store.by_client_order_id(tx, local_id)
                    if (tx.meta("venue_account_id") != self.fingerprint or intent is None
                            or intent.get("venue_order_id") != venue_order_id
                            or intent.get("order_type") != "MARKET"
                            or intent.get("side") not in {"BUY", "SELL"}
                            or intent.get("origin") not in {"strategy", "platform"}):
                        return False
                    instance_id = intent.get("instance_id")
                    if intent["origin"] == "strategy" and not instance_id:
                        return False
                    if instance_id is not None:
                        instance = tx.one("SELECT mode, spec FROM instances WHERE instance_id = ?", (instance_id,))
                        account = instance["spec"].get("dydx_account") if instance else None
                        if (not instance or instance["mode"] != DEMO or not isinstance(account, dict)
                                or account.get("wallet_address") != wallet or account.get("subaccount") != number):
                            return False
                    prepared_raw = tx.meta(f"dydx_prepared:{intent['intent_id']}")
                    prepared = json.loads(prepared_raw) if prepared_raw else None
                    details = prepared.get("details") if isinstance(prepared, dict) else None
                    if (not isinstance(details, dict) or prepared.get("fingerprint") != self.fingerprint
                            or prepared.get("intent_id") != intent["intent_id"] or prepared.get("local_id") != local_id
                            or details.get("account_address") != wallet or details.get("subaccount_number") != number
                            or (details.get("client_order_id"), details.get("client_metadata")) != pair
                            or details.get("instrument_id") != intent["instrument_id"]
                            or details.get("side") != {"BUY": 1, "SELL": 2}[intent["side"]]
                            or details.get("reduce_only") != bool(intent["reduce_only"])
                            or Decimal(str(details.get("quantity"))) != Decimal(str(intent["quantity"]))
                            or not _prepared_amounts_match(details)):
                        return False
                    order_qty = Decimal(str(intent["quantity"]))
                    recorded = Decimal(str(intent["filled_quantity"]))
                    if (not order_qty.is_finite() or order_qty <= 0 or not recorded.is_finite()
                            or expected > order_qty or recorded != expected):
                        return False
                    fills = tx.all("SELECT * FROM fills WHERE venue = 'DYDX' AND client_order_id = ?", (local_id,))
                    trade_ids = [fill.get("trade_id") for fill in fills]
                    if (any(not isinstance(trade, str) or not trade.strip() or trade == "None" for trade in trade_ids)
                            or len(set(trade_ids)) != len(trade_ids) or set(trade_ids) != set(expected_trade_ids)):
                        return False
                    total = Decimal(0)
                    for fill in fills:
                        quantity, price = Decimal(str(fill["quantity"])), Decimal(str(fill["price"]))
                        timestamp = datetime.fromisoformat(str(fill["ts_event"]).replace("Z", "+00:00"))
                        if (fill.get("venue") != "DYDX" or fill.get("client_order_id") != local_id
                                or fill.get("instance_id") != instance_id or fill.get("instrument_id") != intent["instrument_id"]
                                or fill.get("side") != intent["side"] or not quantity.is_finite() or quantity <= 0
                                or not price.is_finite() or price <= 0 or timestamp.utcoffset() is None):
                            return False
                        total += quantity
                    return total == expected
        except Exception:
            # Any exception in reading or in the identity check counts as not complete; the adapter should keep waiting or lock.
            return False

    def confirm_order_terminal(self, local_id: str, venue_order_id: str | None) -> bool:
        """Allow the adapter to clear its context only when the local terminal state, the two-way identity and the cumulative fills are all persisted."""
        if not isinstance(venue_order_id, str) or not venue_order_id:
            return False
        with self.engine._dydx_order_gate:
            if self.invalid or not self.committed or self.store is None or self.resolve_pair(local_id) is None:
                return False
            with self.engine.journal.transaction() as tx:
                intent = intents_store.by_client_order_id(tx, local_id)
                if (intent is None or intent["state"] not in INTENT_TERMINAL
                        or intent.get("venue_order_id") != venue_order_id
                        or tx.meta(f"dydx_pending_operation:{local_id}") is not None):
                    return False
                try:
                    fills = tx.all("SELECT * FROM fills WHERE venue = 'DYDX' AND client_order_id = ?", (local_id,))
                    total = sum((Decimal(str(fill["quantity"])) for fill in fills), Decimal(0))
                    recorded = Decimal(str(intent["filled_quantity"]))
                    # reconciled_filled is not required to have caught up: the adapter confirms the terminal state first
                    # and then calls thaw_account, while booking the net position (reconciled_filled) happens only in
                    # the thaw; requiring it here would make the post-fill thaw and this check wait on each other
                    # until the timeout.
                    if (not total.is_finite() or not recorded.is_finite() or total != recorded
                            or any(not Decimal(str(fill["quantity"])).is_finite()
                                   or Decimal(str(fill["quantity"])) <= 0 for fill in fills)
                            or any(fill["instrument_id"] != intent["instrument_id"] or fill["side"] != intent["side"]
                                   or fill["instance_id"] != intent["instance_id"] for fill in fills)):
                        return False
                    return True
                except (KeyError, InvalidOperation, TypeError, ValueError):
                    return False

    def record_prepared(self, local_id: str, details: dict[str, Any], prepared: object) -> bool:
        """Validate and persist the same prepared message; broadcasting may continue only if this first recording succeeds."""
        with self.engine._dydx_order_gate:
            if self.invalid or not self.committed or self.store is None or not isinstance(details, dict):
                return False
            pair = self.resolve_pair(local_id)
            if pair is None:
                return False
            try:
                intent = self._intent(local_id)
                expected_fields = {"account_address", "subaccount_number", "instrument_id", "client_order_id",
                                   "client_metadata", "order_flags", "submission_block_height", "good_til_block",
                                   "clob_pair_id", "side", "quantums", "subticks", "quantity", "reduce_only",
                                   "price", "size", "atomic_resolution", "quantum_conversion_exponent", "time_in_force",
                                   "order_proto_base64"}
                if set(details) != expected_fields or not _valid_native_prepared_order(details, prepared):
                    return False
                wallet = details["account_address"]
                subaccount = details["subaccount_number"]
                fingerprint = hashlib.sha256(f"{wallet}:{subaccount}".encode("ascii")).hexdigest()
                integers = ("client_order_id", "client_metadata", "order_flags", "submission_block_height",
                            "good_til_block", "clob_pair_id", "side", "quantums", "subticks")
                if (any(type(details.get(key)) is not int for key in integers) or type(subaccount) is not int
                        or type(details.get("reduce_only")) is not bool or fingerprint != self.fingerprint
                        or intent["state"] != "submitting" or intent["order_type"] != "MARKET"
                        or details["instrument_id"] != intent["instrument_id"]
                        or details["side"] != {"BUY": 1, "SELL": 2}.get(intent["side"])
                        or Decimal(str(details["quantity"])) != Decimal(str(intent["quantity"]))
                        or not _prepared_amounts_match(details)
                        or not Decimal(str(details["price"])).is_finite() or Decimal(str(details["price"])) <= 0
                        or Decimal(str(details["size"])) != Decimal(str(intent["quantity"]))
                        or details["reduce_only"] != bool(intent["reduce_only"])
                        or (details["client_order_id"], details["client_metadata"]) != pair
                        or details["submission_block_height"] <= 0
                        # A native market order always has the short-term flag and a validity of 40 blocks.
                        or details["order_flags"] != 0
                        or details["good_til_block"] != details["submission_block_height"] + 40
                        or details["good_til_block"] > 0xFFFFFFFF
                        or details["quantums"] <= 0 or details["subticks"] <= 0
                        or details["clob_pair_id"] < 0):
                    return False
                with self.engine.journal.transaction() as tx:
                    current = tx.one("SELECT state, intent_id FROM intents WHERE client_order_id = ?", (local_id,))
                    key = f"dydx_prepared:{intent['intent_id']}"
                    if current != {"state": "submitting", "intent_id": intent["intent_id"]} or tx.meta(key) is not None:
                        return False
                    # The complete Order and the fields come from the same immutable prepared handle and are persisted in one transaction; no signature or key is included.
                    record = {"intent_id": intent["intent_id"], "local_id": local_id,
                              "fingerprint": self.fingerprint, "details": details}
                    tx.set_meta(key, json.dumps(record, sort_keys=True))
                    tx.emit("dydx.order.prepared", intent["intent_id"], record)
                # The original handle is kept only after the transaction commits; after a restart no broadcastable object is forged from the old record.
                self._prepared_handles[local_id] = prepared
                return True
            except (KeyError, TypeError, ValueError, InvalidOperation, UnicodeError):
                return False

    @contextmanager
    def broadcast_guard(self, local_id: str, details: dict[str, Any], prepared: object):
        """Verify the order and create the native future within one synchronous critical section, with no await across the network."""
        engine = self.engine
        with engine._dydx_order_gate, engine.journal.write_lock:
            if (self.invalid or not self.committed or self.account_frozen
                    or self.store is None or self.gateway is None or engine._journal_broken
                    or engine._stopping.is_set() or engine.held()):
                raise ValueError("dYdX account session unavailable")
            if (self._prepared_handles.get(local_id) is not prepared
                    or not _valid_native_prepared_order(details, prepared)):
                raise ValueError("dYdX prepared order handle unavailable")
            intent = self._intent(local_id)
            instance_id = intent.get("instance_id")
            origin = intent.get("origin")
            if origin not in {"strategy", "platform"} or intent.get("state") != "submitting":
                raise ValueError("dYdX order intent unavailable")
            # Risk-control changes take the journal lock first; the risk object is locked only briefly for reading and must not be held across callbacks.
            with engine.journal.transaction() as tx:
                current = intents_store.by_client_order_id(tx, local_id)
                saved = tx.meta(f"dydx_prepared:{intent['intent_id']}")
                saved_record = json.loads(saved) if saved else None
                if (current != intent or intent.get("order_type") != "MARKET"
                        or saved_record is None or saved_record.get("details") != details
                        or saved_record.get("intent_id") != intent["intent_id"]
                        or saved_record.get("local_id") != local_id or saved_record.get("fingerprint") != self.fingerprint):
                    raise ValueError("dYdX prepared order authorization changed")
                entitled = False
                if origin == "platform":
                    if engine.platform_blocked():
                        raise ValueError("dYdX platform order is blocked")
                else:
                    from algorover.trading_engine.rules.entitlements import expired
                    from algorover.trading_engine.rules.risk import decide_strategy_intent

                    row = instances_store.by_id(tx, instance_id)
                    reasons = engine._risk.get(instance_id)
                    if (not instance_id or row is None or reasons is None or row.get("deleted_at") is not None
                            or row.get("desired") != "running" or row.get("actual") not in {"starting", "running"}
                            or row.get("risk_reasons") != reasons.to_list() or instance_id in self.gateway._stopping
                            or engine.platform_blocked()
                            or decide_strategy_intent(reasons, intent["instrument_id"],
                                                      reduce_only=bool(intent["reduce_only"]), is_cancel=False)):
                        raise ValueError("dYdX strategy order is blocked")
                    # An instance without an entitlement record is not restricted; a record that exists but cannot be read or has expired is refused.
                    entitlement = engine._entitlements.get(instance_id, ...)
                    entitled = entitlement is not ...
                    if entitled and (entitlement is None or expired(entitlement, engine.clock())):
                        raise ValueError("dYdX strategy entitlement is unavailable")
                pair = self.store.lookup(intent["intent_id"], local_id)
                if pair != (details.get("client_order_id"), details.get("client_metadata")):
                    raise ValueError("dYdX prepared order identity changed")
            # Confirm the execution entitlement once more; no lock is held during a network wait.
            if entitled:
                with engine._lock:
                    entitlement = engine._entitlements.get(instance_id)
                if entitlement is None or expired(entitlement, engine.clock()):
                    raise ValueError("dYdX strategy entitlement expired before dispatch")
            # Consume the in-process handle grant, so the same prepared message enters the broadcast path at most once.
            self._prepared_handles.pop(local_id)
            # Yield here so the adapter creates the native future synchronously; an await is allowed only after exiting.
            yield

    def close(self) -> None:
        self.invalid = True
        self._prepared_handles.clear()
        if self.store is not None:
            self.store.close()
            self.store = None
