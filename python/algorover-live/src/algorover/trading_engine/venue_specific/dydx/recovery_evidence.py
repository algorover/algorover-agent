"""Read-only evidence comparison for dYdX recovery; the results grant no permission to trade or to modify the ledger."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from collections import Counter
import hashlib
import json
from typing import Any
from uuid import UUID, uuid5

from algorover.trading_engine.venue_specific.dydx.demo_session import (
    _account_signature,
    _read_anchor_record,
    _same_dydx_commission,
)
from algorover.trading_engine.venue_specific.dydx.funding_diagnostics import compare_funding_history


def historical_baseline_candidate(events: list[dict[str, Any]], *, incident_seq: int,
                                  fingerprint: str, subject: str) -> dict[str, Any]:
    """Verify invalidated historical baseline events read-only; returns candidate or unavailable and never grants recovery permission.

    The input must be all consecutive event rows, from provisional to the target invalidation event, taken
    from one read-only journal snapshot; payload may be a parsed object or a JSON string. A missing sequence
    number or other baseline events of the same account mixed in both make it unavailable.
    The returned fill IDs only mean they were observed at that time; they prove neither the attribution of
    historical fills nor that funding or external transfers are complete.
    """
    unavailable = {"status": "unavailable", "executable": False}
    try:
        if (any(not isinstance(value, str) or not value for value in (fingerprint, subject))
                or type(incident_seq) is not int or not isinstance(events, list) or len(events) < 3
                or len(events) > 100000):
            return unavailable
        if (any(not isinstance(row, dict) or type(row.get("seq")) is not int or row["seq"] <= 0
                or not isinstance(row.get("type"), str) or not isinstance(row.get("subject"), str) for row in events)
                or events[-1]["seq"] != incident_seq
                or any(right["seq"] != left["seq"] + 1 for left, right in zip(events, events[1:]))):
            return unavailable
        # Accept only this account's single group of baseline events within the range, so that another round's invalidation is not linked to this commit.
        baseline_events = [row for row in events if row["subject"] == subject and row["type"].startswith("dydx.baseline.")]
        if (len(baseline_events) != 3 or baseline_events[0] is not events[0] or baseline_events[-1] is not events[-1]
                or [row["type"] for row in baseline_events] != ["dydx.baseline.provisional", "dydx.baseline.committed", "dydx.baseline.invalidated"]):
            return unavailable
        def event(row: dict[str, Any], kind: str) -> tuple[int, datetime, dict[str, Any]]:
            payload = row["payload"]
            if isinstance(payload, str):
                if len(payload.encode("utf-8")) > 2_000_000:
                    raise ValueError("event too large")
                payload = json.loads(payload)
            timestamp = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
            if (row["type"] != kind or row["subject"] != subject or type(row["seq"]) is not int
                    or row["seq"] <= 0 or timestamp.utcoffset() is None or not isinstance(payload, dict)):
                raise ValueError("invalid event")
            return row["seq"], timestamp, payload
        pseq, pts, evidence = event(baseline_events[0], "dydx.baseline.provisional")
        cseq, cts, baseline = event(baseline_events[1], "dydx.baseline.committed")
        iseq, its, invalidation = event(baseline_events[2], "dydx.baseline.invalidated")
        committed_at = datetime.fromisoformat(baseline["committed_at"].replace("Z", "+00:00"))
        if (committed_at.utcoffset() is None or not pseq < cseq < iseq or not pts <= committed_at <= cts <= its
                or not isinstance(invalidation["reason"], str) or not invalidation["reason"]
                or not isinstance(baseline["previous_syncing"], list)
                or baseline["fingerprint"] != fingerprint or evidence["account_fingerprint"] != fingerprint
                or evidence["chain_id"] != "dydx-testnet-4" or baseline["evidence"] != evidence):
            return unavailable
        cursor = baseline["cursor"]
        if (not isinstance(cursor, (tuple, list)) or len(cursor) != 2
                or any(type(value) is not int or value < 0 for value in cursor)
                or any(evidence[key] != cursor for key in ("cursor_before", "cursor_after_first", "cursor_after_second"))):
            return unavailable
        rounds, ids, pairs = evidence["rounds"], evidence["observed_fill_ids"], evidence["observed_numeric_ids"]
        if (not isinstance(rounds, list) or len(rounds) != 2 or not isinstance(ids, list) or len(ids) >= 1000
                or any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids)
                or not isinstance(pairs, list) or len(pairs) >= 1000
                or any(not isinstance(pair, (tuple, list)) or len(pair) != 2
                       or any(type(value) is not int or not 0 <= value <= 0xffffffff for value in pair) for pair in pairs)):
            return unavailable
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        checked_before_us = (pts.astimezone(timezone.utc) - epoch) // timedelta(microseconds=1)
        previous = None
        for row in rounds:
            address, number = row["address"], row["subaccount_number"]
            signature = _account_signature(row)
            if (not isinstance(address, str) or type(number) is not int
                    or hashlib.sha256(f"{address}:{number}".encode("ascii")).hexdigest() != fingerprint
                    or signature is None or (previous is not None and signature != previous)
                    or type(row["checked_at_ns"]) is not int or row["checked_at_ns"] <= 0
                    or row["checked_at_ns"] // 1000 > checked_before_us
                    or type(row["indexer_height"]) is not int or row["indexer_height"] <= 0
                    or type(row["chain_height"]) is not int or not 0 <= row["chain_height"] - row["indexer_height"] <= 10
                    or type(row["chain_head_age_ns"]) is not int or not 0 <= row["chain_head_age_ns"] <= 60_000_000_000
                    or (row["response_age_seconds"] is not None and
                        (type(row["response_age_seconds"]) is not int or not 0 <= row["response_age_seconds"] <= 5))
                    or row["account_verified"] is not True or row["history_complete"] is not True
                    or type(row["open_order_count"]) is not int or row["open_order_count"] != 0
                    or type(row["open_position_count"]) is not int or row["open_position_count"] != 0
                    or row["open_orders"] != [] or row["open_positions"] != []):
                return unavailable
            previous = signature
            fills, orders = row["fills"], row["observed_order_identities"]
            if (not isinstance(fills, list) or len(fills) != len(ids) or not isinstance(orders, list)
                    or len(orders) != len(pairs) or len({item["trade_id"] for item in fills}) != len(fills)
                    or {item["trade_id"] for item in fills} != set(ids)
                    or Counter((item["numeric_id"], item["client_metadata"]) for item in orders) != Counter(map(tuple, pairs))):
                return unavailable
            expected_subaccount = str(uuid5(UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d"), f"{address}-{number}"))
            if any(type(item["subaccount_number"]) is not int or item["subaccount_number"] != number
                   or type(item["numeric_id"]) is not int or type(item["client_metadata"]) is not int
                   or item["subaccount_id"] != expected_subaccount for item in orders):
                return unavailable
            for fill in fills:
                quantity, price = Decimal(str(fill["quantity"])), Decimal(str(fill["price"]))
                if (not isinstance(fill["venue_order_id"], str) or fill["venue_order_id"] in {"", "None"}
                        or not isinstance(fill["instrument_id"], str) or not fill["instrument_id"].endswith(".DYDX")
                        or fill["side"] not in {"BUY", "SELL"}
                        or not quantity.is_finite() or quantity <= 0 or not price.is_finite() or price <= 0
                        or not _same_dydx_commission(fill["commission"], fill["commission"])
                        or type(fill["ts_event_ns"]) is not int or not 0 < fill["ts_event_ns"] <= row["checked_at_ns"]):
                    return unavailable
        if (rounds[1]["checked_at_ns"] - rounds[0]["checked_at_ns"] < 1_000_000_000
                or rounds[0]["indexer_height"] > rounds[1]["indexer_height"]
                or sorted(rounds[0]["fills"], key=lambda item: item["trade_id"]) != sorted(rounds[1]["fills"], key=lambda item: item["trade_id"])
                or sorted(json.dumps(item, sort_keys=True) for item in rounds[0]["observed_order_identities"]) !=
                   sorted(json.dumps(item, sort_keys=True) for item in rounds[1]["observed_order_identities"])):
            return unavailable
        return {"status": "candidate", "executable": False, "cursor": list(cursor), "observed_fill_ids": sorted(ids)}
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError, UnicodeError):
        return unavailable


def compare_journal_fills(local: list[dict[str, Any]], remote: list[dict[str, Any]], *,
                          local_id: str, venue_id: str, instance_id: str,
                          instrument_id: str, side: str) -> dict[str, Any] | None:
    """Compare the real fills of the same order one by one; missing journal rows are listed explicitly and not treated as booked.

    Returns for example {"matched_ids": ["a"], "missing_ids": ["b"], "local_total": Decimal("1")};
    an identity conflict, a duplicate, a non-finite number or extra fills in the journal return None.
    This function does not prove the venue pagination is complete, and it writes or creates no fill.
    """
    try:
        if (not isinstance(local, list) or not isinstance(remote, list) or max(len(local), len(remote)) > 26000
                or any(not isinstance(value, str) or not value for value in
                       (local_id, venue_id, instance_id, instrument_id)) or side not in {"BUY", "SELL"}):
            return None
        def index(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
            result = {}
            for row in rows:
                identifier = row["trade_id"]
                if not isinstance(identifier, str) or not identifier or identifier in result:
                    raise ValueError("invalid trade id")
                result[identifier] = row
            return result
        remote_by_id, local_by_id = index(remote), index(local)
        if not local_by_id.keys() <= remote_by_id.keys():
            return None
        def amount(value: Any) -> Decimal:
            raw = str(value)
            if len(raw) > 256:
                raise ValueError("amount too long")
            result = Decimal(raw)
            if not result.is_finite() or result <= 0 or not -256 <= result.adjusted() <= 256:
                raise ValueError("invalid amount")
            return result
        identities = set()
        for observed in remote:
            identity = (observed["venue_order_id"], observed["instrument_id"], observed["side"])
            if (any(not isinstance(part, str) or not part for part in identity)
                    or identity != (venue_id, instrument_id, side)
                    or identity[2] not in {"BUY", "SELL"} or observed["liquidity_side"] not in {"MAKER", "TAKER"}
                    or not _same_dydx_commission(observed["commission"], observed["commission"])
                    or type(observed["ts_event_ns"]) is not int or observed["ts_event_ns"] <= 0):
                return None
            amount(observed["quantity"])
            amount(observed["price"])
            identities.add(identity)
        if len(identities) > 1:
            return None
        local_amounts = []
        for identifier, row in local_by_id.items():
            observed = remote_by_id[identifier]
            quantities = [amount(value) for value in (row["quantity"], observed["quantity"], row["price"], observed["price"])]
            timestamp = row["ts_event"]
            recorded = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            ns = observed["ts_event_ns"]
            if (row["client_order_id"] != local_id or row["instance_id"] != instance_id
                    or recorded.utcoffset() is None or type(ns) is not int or ns <= 0
                    or quantities[0] != quantities[1] or quantities[2] != quantities[3]
                    or row["instrument_id"] != observed["instrument_id"] or row["side"] != observed["side"]
                    or observed["side"] not in {"BUY", "SELL"}
                    or observed["liquidity_side"] not in {"MAKER", "TAKER"}
                    or row["liquidity_side"] != observed["liquidity_side"]
                    or not _same_dydx_commission(row["commission"], observed["commission"])
                    or recorded != datetime.fromtimestamp(ns / 1e9, timezone.utc)):
                return None
            local_amounts.append(quantities[0])
        with localcontext() as context:
            context.prec = 1024
            local_total = sum(local_amounts, Decimal(0))
        return {"matched_ids": sorted(local_by_id), "missing_ids": sorted(remote_by_id.keys() - local_by_id.keys()),
                "local_total": local_total}
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError, OSError):
        return None


def compare_anchor_observations(raw_anchor: str | None, fingerprint: str, history_ids: Any,
                                rounds: list[dict[str, Any]]) -> str:
    """Compare the historical anchor with the samples: returns matched, unavailable or mismatch; none of them allows a direct recovery.

    Only compares whether account assets, positions and observed fill IDs are unchanged relative to the anchor;
    it is not used to explain new fills or position changes. An old instance without an anchor returns
    unavailable; a history unchanged over three rounds still does not prove the absence of late funding or
    external fund operations. Sample completeness and the chain and private-stream watermarks are verified by
    an independent caller.
    """
    if raw_anchor is None:
        return "unavailable"
    try:
        anchor = _read_anchor_record(raw_anchor, fingerprint, history_ids)
        if anchor is None or not isinstance(rounds, list) or len(rounds) != 3:
            return "mismatch"
        if (any(type(row["checked_at_ns"]) is not int or type(row["indexer_height"]) is not int
                or row["indexer_height"] < anchor[0]["indexer_height"]
                or not isinstance(row["fill_ids"], list) or len(row["fill_ids"]) != len(history_ids)
                or set(row["fill_ids"]) != set(history_ids) for row in rounds)
                or any(right["checked_at_ns"] - left["checked_at_ns"] < 60_000_000_000
                       or right["indexer_height"] <= left["indexer_height"]
                       for left, right in zip(rounds, rounds[1:]))):
            return "mismatch"
        changes = compare_funding_history(rounds)
        if changes is None or any(changes.values()):
            return "mismatch"
        for row in rounds:
            account = {"address": row["address"], "subaccount_number": row["subaccount_number"],
                       "equity": row["equity"], "free_collateral": row["free_collateral"],
                       "asset_positions": row["assets"], "open_positions": row["positions"]}
            if _account_signature(account) != anchor[1]:
                return "mismatch"
        return "matched"
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation):
        return "mismatch"
