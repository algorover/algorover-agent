"""Read-only set comparison of dYdX demo funding payment history; not used for booking the account or unlocking trading."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def compare_funding_history(rounds: list[dict[str, Any]]) -> dict[str, int] | None:
    """Compare adjacent samples and return the counts of added, removed, changed and possibly late entries; proves no finality.

    Each input round contains the account's ``address``, ``subaccount_number``, ``indexer_height``
    and the unmodified ``funding`` query result. Returning None means the identity or data is incomplete.
    """
    try:
        if len(rounds) < 2:
            return None
        histories: list[dict[tuple[str, str], dict[str, Any]]] = []
        for sample in rounds:
            data = sample["funding"]
            height, number = sample["indexer_height"], sample["subaccount_number"]
            rows = data["payments"]
            age = data["response_age_seconds"]
            if (not isinstance(sample["address"], str) or not sample["address"]
                    or type(number) is not int or not 0 <= number <= 127
                    or data["address"] != sample["address"] or type(data["subaccount_number"]) is not int
                    or data["subaccount_number"] != number
                    or type(height) is not int or height <= 0
                    or age is not None and (type(age) is not int or not 0 <= age <= 5)
                    or not isinstance(rows, list) or type(data["total_results"]) is not int
                    or len(rows) != data["total_results"] or len(rows) >= 1000):
                return None
            history: dict[tuple[str, str], dict[str, Any]] = {}
            for row in rows:
                created, ticker = row["created_at"], row["ticker"]
                if (not isinstance(created, str) or datetime.fromisoformat(created.replace("Z", "+00:00")).utcoffset() is None
                        or not isinstance(ticker, str) or not ticker
                        or type(row["subaccount_number"]) is not int or row["subaccount_number"] != number
                        or type(row["created_at_height"]) is not int or not 0 < row["created_at_height"] <= height
                        or type(row["perpetual_id"]) is not int or row["perpetual_id"] < 0
                        or row["side"] not in ("LONG", "SHORT")
                        or any(not isinstance(row[key], str) or not Decimal(row[key]).is_finite()
                               for key in ("oracle_price", "size", "rate", "payment", "funding_index"))
                        or Decimal(row["oracle_price"]) <= 0):
                    return None
                key = (created, ticker)
                if key in history:
                    return None
                history[key] = row
            histories.append(history)
        if any((row["address"], row["subaccount_number"]) !=
               (rounds[0]["address"], rounds[0]["subaccount_number"]) for row in rounds):
            return None
        changes = {"added": 0, "removed": 0, "changed": 0, "possibly_late": 0}
        for index, (old, new) in enumerate(zip(histories, histories[1:])):
            added = new.keys() - old.keys()
            changes["added"] += len(added)
            changes["removed"] += len(old.keys() - new.keys())
            changes["changed"] += sum(old[key] != new[key] for key in old.keys() & new.keys())
            # The account height is not the history watermark; this figure can only hint at a possible delay, it cannot prove a missed entry.
            changes["possibly_late"] += sum(new[key]["created_at_height"] <= rounds[index]["indexer_height"] for key in added)
        return changes
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return None
