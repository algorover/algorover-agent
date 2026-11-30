"""Aster instruments: the public instrument provider and the venue's listing."""

from __future__ import annotations

from typing import Any
from algorover.venues import live_instruments


# The adapter's instrument provider (confirmed present before the public provider is opened).
PROVIDER_REF = "nautilus_trader.adapters.aster.providers:AsterInstrumentProvider"


def open_public_provider(instrument_id: str) -> Any:
    """Query the given contract with a standalone client that has no credentials; the trading
    node's connection is not reused."""
    from nautilus_trader.adapters.aster.http import AsterHttpClient
    from nautilus_trader.adapters.aster.providers import AsterInstrumentProvider
    from nautilus_trader.adapters.aster.providers import symbol

    target_symbol = symbol(instrument_id)

    class PreflightHttpClient(AsterHttpClient):
        async def request(self, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
            payload = await super().request(method, path, *args, **kwargs)
            if method != "GET" or path != "/fapi/v3/exchangeInfo":
                return payload
            # First validate the fields used to decide missing or halted, so the provider does not
            # take a malformed structure for "not listed".
            rows = payload.get("symbols") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise ValueError("Invalid Aster exchangeInfo symbols")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or not row["symbol"]:
                    raise ValueError("Invalid Aster exchangeInfo symbol")
                if row["symbol"] == target_symbol and any(
                    not isinstance(row.get(field), str) or not row[field]
                    for field in ("status", "quoteAsset", "contractType")
                ):
                    raise ValueError("Invalid Aster exchangeInfo market status or type")
            return payload

    return AsterInstrumentProvider(client=PreflightHttpClient(proxy_url=live_instruments._proxy_url()),
                                   config=live_instruments._load_config(instrument_id))


def reports_missing_instrument(cause: BaseException | None) -> bool:
    """Loading by id, Aster reports a missing instrument explicitly; a failure to parse the response
    format or the contract filters must not be treated as a missing instrument."""
    return isinstance(cause, ValueError) and str(cause) == "Aster requested instrument is not trading"
