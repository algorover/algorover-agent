"""dYdX demo historical fill recovery transaction; after the backfill the account verification stays pending."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any

from algorover.trading_engine.venue_specific.dydx.demo_session import (
    _complete_persisted_prepared,
    _prepared_amounts_match,
)
from algorover.trading_engine.venue_specific.dydx.client_ids import DydxClientIdError, DydxClientIdStore
from algorover.trading_engine.venue_specific.dydx.recovery_evidence import compare_journal_fills
from algorover.trading_engine.venue_specific.dydx.recovery_preview import _preview
from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
from algorover.trading_engine.store.journal import JournalUnavailable
from algorover.trading_engine.venue_specific.dydx import engine as dydx_engine
from algorover_core.trading.accounts import DEMO


def _prepared_provenance(details: dict[str, Any]) -> str | None:
    """Old versions lack the original proto; validate only the fields the old version actually kept, and never fabricate the original bytes."""
    if _complete_persisted_prepared(details):
        return "persisted_proto"
    keys = {"account_address", "subaccount_number", "instrument_id", "client_order_id", "client_metadata",
            "order_flags", "submission_block_height", "good_til_block", "clob_pair_id", "side", "quantums",
            "subticks", "quantity", "reduce_only", "price", "size", "atomic_resolution",
            "quantum_conversion_exponent", "time_in_force"}
    if (set(details) == keys and type(details["submission_block_height"]) is int and details["submission_block_height"] > 0
            and type(details["good_til_block"]) is int and details["good_til_block"] == details["submission_block_height"] + 40
            and details["good_til_block"] <= 0xffffffff and type(details["order_flags"]) is int and details["order_flags"] == 0
            and _prepared_amounts_match(details)):
        return "legacy_public_fields"
    return None


def _commit_verified_order_fills(engine: Any, fingerprint: str, store: DydxClientIdStore,
                                 local: dict[str, Any], rounds: list[dict[str, Any]]) -> bool:
    """Record the independently verified real order and fills in one transaction, always keeping the account verification pending marker.

    The caller must separately prove the independent chain identity, complete pagination and a continuous
    private stream; a read-only preview or a historical baseline candidate alone is no proof for writing the ledger.
    Returns True for a new write and False for an idempotent replay of the same evidence; on an exception the
    whole transaction rolls back.
    """
    local, rounds = deepcopy(local), deepcopy(rounds)
    scope = hashlib.sha256(f"dydx-testnet-4\0{fingerprint}".encode()).hexdigest()
    if (engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO or engine.node is not None
            or not isinstance(store, DydxClientIdStore) or store._scope != scope):
        raise JournalUnavailable("dYdX recovery evidence or account guard unavailable")
    try:
        intent, mapping, prepared = local["intent"], local["mapping"], local["prepared"]
        details = prepared["details"]
        provenance = _prepared_provenance(details)
        if provenance is None:
            raise ValueError("incomplete prepared order")
        candidates = [order for order in rounds[-1]["orders"] if order["numeric_id"] == details["client_order_id"]
                      and order["client_metadata"] == details["client_metadata"] and order["good_til_block"] == details["good_til_block"]]
        if len(candidates) != 1:
            raise ValueError("numeric order id is not unique")
        order = candidates[0]
        venue_id = order["venue_order_id"]
        selected = [fill for fill in rounds[-1]["fills"] if fill["venue_order_id"] == venue_id]
        if not selected or order["status"] not in {"CANCELED", "FILLED"}:
            raise ValueError("verified terminal order unavailable")
        # The local terminal state follows the actual fills: fully filled is recorded as filled (the Indexer may
        # report a fully filled IOC as CANCELED), cancelled after a partial fill is recorded as cancelled.
        fully_filled = Decimal(str(order["total_filled"])) == Decimal(str(intent["quantity"]))
        terminal = "filled" if order["status"] == "FILLED" or fully_filled else "cancelled"
        # The receipt is bound to the stable order and per-fill identities; an advancing sample time or height should not break idempotency.
        stable_keys = ("venue_order_id", "numeric_id", "client_metadata", "subaccount_id", "subaccount_number", "market",
                       "clob_pair_id", "order_flags", "side", "size", "price", "time_in_force", "good_til_block",
                       "status", "created_at_height", "reduce_only", "post_only", "order_type", "total_filled")
        digest = hashlib.sha256(json.dumps({"order": {key: order[key] for key in stable_keys},
                                           "fills": sorted(selected, key=lambda fill: fill["trade_id"]),
                                           "mapping": mapping, "prepared": prepared,
                                           "instance_id": intent["instance_id"],
                                           "package_digest": local["instance"]["package_digest"],
                                           "strategy_spec": local["instance"]["spec"]}, sort_keys=True,
                                          separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        marker_key = f"dydx_recovery_pending:{intent['intent_id']}"
        marker = json.dumps({"version": 1, "fingerprint": fingerprint, "intent_id": intent["intent_id"],
                             "venue_order_id": venue_id, "evidence_sha256": digest,
                             "prepared_provenance": provenance}, sort_keys=True)
        # gate -> account lock object -> journal: the account flock must not be closed concurrently during the commit.
        with recovery_journal_access(engine), engine._dydx_order_gate, store._mutex, engine.journal.transaction() as tx:
            # Engine.close sets the stop flag inside the same journal lock, which prevents further commits to the recovery ledger after the close.
            if (engine._stopping.is_set() or engine.node is not None or tx.meta("venue_account_id") != fingerprint
                    or not store.verify_reserved_mapping(intent["intent_id"], intent["client_order_id"],
                                                         mapping["numeric_id"], mapping["metadata"])):
                raise JournalUnavailable("dYdX recovery account changed")
            if (tx.one("SELECT 1 FROM meta WHERE key LIKE 'dydx_pending_operation:%' "
                       "OR key LIKE 'dydx_absence_pending:%' OR key LIKE 'dydx_terminal_pending:%' LIMIT 1")
                    or tx.one("SELECT 1 FROM intents WHERE client_order_id != ? AND state NOT IN "
                              "('filled','cancelled','expired','rejected') LIMIT 1", (intent["client_order_id"],))):
                raise JournalUnavailable("dYdX recovery has other unverified operations")
            current = tx.one("SELECT * FROM intents WHERE intent_id = ?", (intent["intent_id"],))
            raw_instance = tx.execute("SELECT * FROM instances WHERE instance_id = ?", (intent["instance_id"],)).fetchone()
            raw_exposure = tx.execute("SELECT * FROM exposures WHERE instrument_id = ?", (intent["instrument_id"],)).fetchone()
            instance = dict(raw_instance) if raw_instance else None
            exposure = dict(raw_exposure) if raw_exposure else None
            if (instance is None or instance != local["instance"] or exposure != local["exposure"]
                    or instance["deleted_at"] is not None or instance["mode"] != DEMO
                    or intent["instrument_id"] not in json.loads(instance["spec"]).get("instruments", [])):
                raise JournalUnavailable("dYdX recovery instance or exposure changed")
            if exposure is not None:
                qty = Decimal(str(exposure["position_qty"]))
                if (not qty.is_finite() or exposure["state"] not in {"flat", "syncing", "owned"}
                        or exposure["instance_id"] not in {None, intent["instance_id"]}
                        or (exposure["state"] == "flat" and qty != 0)
                        or (qty != 0 and exposure["instance_id"] != intent["instance_id"])):
                    raise JournalUnavailable("dYdX recovery exposure ownership unresolved")
            if (current is None or current["client_order_id"] != intent["client_order_id"]
                    or current["instance_id"] != intent["instance_id"] or current["instrument_id"] != intent["instrument_id"]
                    or current["side"] != intent["side"] or current["quantity"] != intent["quantity"]
                    or current["order_type"] != intent["order_type"] or current["reduce_only"] != intent["reduce_only"]
                    or json.loads(tx.meta(f"dydx_client_id:{intent['intent_id']}") or "null") != mapping
                    or json.loads(tx.meta(f"dydx_prepared:{intent['intent_id']}") or "null") != prepared):
                raise JournalUnavailable("dYdX recovery journal identity changed")
            rows = tx.all("SELECT * FROM fills WHERE venue='DYDX' AND client_order_id=? ORDER BY trade_id", (intent["client_order_id"],))
            comparison = compare_journal_fills(rows, selected, local_id=intent["client_order_id"], venue_id=venue_id,
                                               instance_id=intent["instance_id"], instrument_id=intent["instrument_id"], side=intent["side"])
            if comparison is None:
                raise JournalUnavailable("dYdX recovery journal fill conflict")
            existing_marker = tx.meta(marker_key)
            if (current != intent or rows != local["fills"]
                    or _preview(local, rounds, allow_cancelled=existing_marker is not None,
                                allow_missing_journal=True).get("matched") is not True):
                raise JournalUnavailable("dYdX recovery journal or observation changed")
            if existing_marker is not None:
                if (existing_marker != marker or comparison["missing_ids"] or current["venue_order_id"] != venue_id
                        or current["state"] != terminal or Decimal(current["filled_quantity"]) != Decimal(order["total_filled"])):
                    raise JournalUnavailable("dYdX recovery replay conflict")
                return False
            # The first commit must match the local intent and existing fills from sampling time exactly, to avoid overwriting concurrent writes.
            if intent["state"] != "unresolved" or not comparison["missing_ids"]:
                raise JournalUnavailable("dYdX recovery journal snapshot changed")
            tx.set_meta(marker_key, marker)
            engine.ledger._apply_intent_state(tx, current, "unresolved", venue_order_id=venue_id)
            bound = tx.one("SELECT * FROM intents WHERE intent_id = ?", (intent["intent_id"],))
            if bound is None or bound["venue_order_id"] != venue_id:
                raise JournalUnavailable("dYdX recovery venue identity conflict")
            entries = [{"venue": "DYDX", "trade_id": fill["trade_id"], "instrument_id": fill["instrument_id"],
                        "client_order_id": intent["client_order_id"], "venue_order_id": venue_id,
                        "instance_id": intent["instance_id"], "side": fill["side"], "quantity": fill["quantity"],
                        "price": fill["price"], "commission": fill["commission"], "order_type": intent["order_type"],
                        "liquidity_side": fill["liquidity_side"],
                        "ts_event": datetime.fromtimestamp(fill["ts_event_ns"] / 1e9, timezone.utc).isoformat().replace("+00:00", "Z")}
                       for fill in selected]
            for fill in entries:
                dydx_engine.insert_fill_tx(engine, tx, fill)
            dydx_engine.reconcile_fill_tx(engine, tx, intent["client_order_id"], venue_id)
            bound = tx.one("SELECT * FROM intents WHERE intent_id = ?", (intent["intent_id"],))
            if bound is None or Decimal(bound["filled_quantity"]) != Decimal(order["total_filled"]):
                raise JournalUnavailable("dYdX recovery cumulative fill conflict")
            engine.ledger._apply_intent_state(tx, bound, terminal, filled=order["total_filled"], venue_order_id=venue_id)
            bound = tx.one("SELECT * FROM intents WHERE intent_id = ?", (intent["intent_id"],))
            if bound is None or bound["state"] != terminal:
                raise JournalUnavailable("dYdX recovery terminal state conflict")
            engine._refresh_unresolved_risk_tx(tx)
            tx.emit("dydx.recovery.fills_recorded", intent["intent_id"], {"venue_order_id": venue_id,
                    "trade_count": len(selected), "account_verification": "pending"})
        return True
    except JournalUnavailable:
        raise
    except (AttributeError, DydxClientIdError, KeyError, TypeError, ValueError, OverflowError) as error:
        raise JournalUnavailable("dYdX recovery evidence invalid") from error
