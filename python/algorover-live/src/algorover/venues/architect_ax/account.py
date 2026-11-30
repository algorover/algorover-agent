"""Architect AX account reads: balances and starting capital."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from algorover.venues import account_readers


async def snapshot_rows(client: Any) -> list[dict[str, Any]]:
    """The account rows read through the node's execution client (``account_readers.read_account_snapshot``)."""
    state = await client._http_client.request_account_state(client.pyo3_account_id)
    rows = account_readers._native(state, available=False)
    # The native AX parser synthesizes USD=0 from an empty response, so it cannot prove a
    # real zero balance.
    for row in rows:
        if len(rows) == 1 and row["currency"] == "USD" and Decimal(row["total"] or "0") == 0:
            row["total"] = None
    return rows


async def initial_rows(read: account_readers.InitialRead) -> list[dict[str, Any]]:
    """The account totals read with fresh HTTP clients (``account_readers.read_initial_balances``)."""
    from nautilus_trader.core import nautilus_pyo3 as native

    return await account_readers.native_initial_rows(read, "architect_ax", "get_cached_ax_http_client", native.AxEnvironment.SANDBOX)
