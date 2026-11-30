"""Resolve the effective strategy capital for one trading segment."""

from __future__ import annotations

import asyncio
from decimal import Decimal, InvalidOperation
import math
from typing import Any

from algorover.venues.account_readers import AccountSnapshotError, read_initial_balances
from algorover.venues.registry import venue_hook

READ_TIMEOUT_SECONDS = 10.0
HTTP_TIMEOUT_SECONDS = 5
STARTING_CAPITAL_POLICY = "exchange_account_total_at_start_v1"


class StartingCapitalError(ValueError):
    """A credential-free reason why a segment cannot use exchange capital.

    ``evidence`` carries what the account read learned from the exchange (``venue_code``,
    ``venue_message``, ``recv_window_ms``, ``request_age_ms``; see ``AccountSnapshotError``)
    so the instance failure can show it instead of a bare ``query_failed``.
    """

    def __init__(self, reason: str, evidence: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.evidence = dict(evidence or {})

    @classmethod
    def from_read(cls, error: AccountSnapshotError) -> StartingCapitalError:
        evidence = {name: value for name in ("venue_code", "venue_message", "recv_window_ms", "request_age_ms")
                    if (value := getattr(error, name, None)) is not None}
        return cls(str(error), evidence)


async def read_starting_capital(
    venue: str, mode: str, config: Any, currency: str,
) -> float:
    """Read one positive account total without creating an execution client."""
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            # A venue may narrow the read to what a starting capital needs (``STARTING_CAPITAL_OPTIONS``).
            options = venue_hook(venue, "account", "STARTING_CAPITAL_OPTIONS") or {}
            rows = await read_initial_balances(
                venue, config, mode, currency, timeout_seconds=HTTP_TIMEOUT_SECONDS, **options,
            )
        matches = [row for row in rows if str(row.get("currency", "")).upper() == currency.upper()]
        if not matches:
            raise StartingCapitalError("balance_empty")  # none of the currency in this account
        if len(matches) != 1:
            raise StartingCapitalError("missing_or_ambiguous_currency")
        raw = matches[0].get("total")
        if raw is None or isinstance(raw, bool):
            raise StartingCapitalError("invalid_response")
        total = Decimal(str(raw))
        amount = float(total)
        if not total.is_finite() or not math.isfinite(amount):
            raise StartingCapitalError("invalid_response")
        if total <= 0 or amount <= 0:
            # Funds held in the spot or funding account are not this futures account's.
            raise StartingCapitalError("balance_empty")
        return amount
    except (InvalidOperation, ValueError, OverflowError) as error:
        if isinstance(error, StartingCapitalError):
            raise
        if isinstance(error, AccountSnapshotError):
            raise StartingCapitalError.from_read(error) from None
        raise StartingCapitalError("invalid_response") from None
    except TimeoutError:
        raise StartingCapitalError("timeout") from None
