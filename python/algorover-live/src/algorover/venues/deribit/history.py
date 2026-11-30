"""Public history download for Deribit USDC linear perpetuals; requests and paging reuse ``deribit_rpc``, and history comes from mainnet only."""
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
import re
import time
from typing import Any
from urllib.error import HTTPError

from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId, Symbol
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Price, Quantity

from algorover.venues.deribit import rpc as deribit_rpc
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history.request import HistoryPull

VENUE = "DERIBIT"
LABEL = "Deribit"
HTTP_BASE_URL = "https://www.deribit.com/api/v2"
# Only native intervals aligned to UTC are registered: there is no 4-hour interval; 180/360/720
# minutes and 1D align to UTC 08:00 (measured 2026-11-15), so 3, 4, 6 and 12 hours and the UTC
# daily bar are synthesized from 1 or 2 hours.
CANDLE_MINUTES = (1, 3, 5, 10, 15, 30, 60, 120)
_NAME = re.compile(r"[A-Z0-9]+_USDC-PERPETUAL")
# When the name format is valid but the exchange has no such contract, get_instrument answers with
# HTTP 400 carrying -32602 "instrument not found" (measured on mainnet 2026-11-14); HTTP 200 with
# the same error code is also treated as not listed.
_NOT_LISTED_CODES = (-32602,)


def public_request(method: str, params: dict[str, Any], *, proxy_url: str | None = None) -> Any:
    return deribit_rpc.public_request(HTTP_BASE_URL, method, params, label=LABEL, proxy_url=proxy_url)


def instrument_name(instrument_id: str) -> str:
    symbol, separator, venue = instrument_id.rpartition(".")
    if not separator or venue != VENUE or _NAME.fullmatch(symbol) is None:
        raise ValueError(f"Invalid Deribit USDC linear perpetual: {instrument_id}")
    return symbol


def eligible_instrument(row: Mapping[str, Any]) -> bool:
    """Accept only active crypto USDC linear perpetuals; equity, ETF, commodity and index
    perpetuals are excluded by underlying_type."""
    base = row.get("base_currency")
    return (
        isinstance(base, str) and bool(re.fullmatch(r"[A-Z0-9]+", base))
        and row.get("instrument_name") == f"{base}_USDC-PERPETUAL"
        and row.get("is_active") is True and row.get("kind") == "future"
        and row.get("instrument_type") == "linear" and row.get("underlying_type") == "crypto"
        and row.get("quote_currency") == row.get("settlement_currency") == "USDC"
        and row.get("settlement_period") == "perpetual"
    )


def _precision(value: Decimal) -> int:
    return max(0, -int(value.normalize().as_tuple().exponent))


def instrument_from_metadata(row: Mapping[str, Any], ts_init: int) -> CryptoPerpetual:
    """Matches the linear perpetual parsing of the vendor Deribit adapter: the quantity step and
    minimum quantity come from min_trade_amount, and the multiplier is 1."""
    if not eligible_instrument(row):
        raise ValueError("Deribit instrument is not an active crypto USDC linear perpetual")
    value = partial(deribit_rpc.decimal_value, label=LABEL)
    tick = value(row.get("tick_size"), "tick_size", positive=True)
    # A linear contract's amount is in the base coin; contract_size is the step of amount and is
    # not multiplied into the notional value again.
    step = value(row.get("min_trade_amount"), "min_trade_amount", positive=True)
    contract = value(row.get("contract_size"), "contract_size", positive=True)
    if step % contract:
        raise ValueError("Deribit min_trade_amount is not a multiple of contract_size")
    maker = value(row.get("maker_commission"), "maker_commission")
    taker = value(row.get("taker_commission"), "taker_commission")
    if abs(maker) > 1 or not 0 <= taker <= 1:
        raise ValueError("Deribit invalid commission rate")
    price_precision, size_precision = _precision(tick), _precision(step)
    usdc = Currency.from_str("USDC")
    name = row["instrument_name"]
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{name}.{VENUE}"), raw_symbol=Symbol(name),
        base_currency=Currency.from_str(row["base_currency"]), quote_currency=usdc, settlement_currency=usdc,
        is_inverse=False, price_precision=price_precision, size_precision=size_precision,
        price_increment=Price(tick, price_precision), size_increment=Quantity(step, size_precision),
        min_quantity=Quantity(step, size_precision), multiplier=Quantity.from_int(1),
        margin_init=Decimal(0), margin_maint=Decimal(0), maker_fee=maker, taker_fee=taker,
        ts_event=0, ts_init=ts_init,
        info={"source": HTTP_BASE_URL, "fetched_at_ns": ts_init, "metadata": dict(row),
              "fee_assumption": "public_instrument_rate"},
    )


def pull_bars(*, catalog_path: Path, instrument_id: str, bar_type: str,
              start: datetime, end: datetime, proxy_url: str | None = None) -> None:
    """Download a native interval over a closed range of close times; 4-hour, UTC daily and
    similar bars are synthesized by the layer above from finer native intervals."""
    request = partial(public_request, proxy_url=proxy_url) if proxy_url else public_request
    name = instrument_name(instrument_id)
    parsed = BarType.from_str(bar_type)
    seconds = parsed.spec.timedelta.total_seconds()
    if str(parsed.instrument_id) != instrument_id or seconds % 60 or int(seconds) // 60 not in CANDLE_MINUTES:
        raise ValueError("Deribit unsupported source bar; synthesize 3h, 4h, 6h, 12h and UTC days from 1h or 2h")

    def load_instrument() -> CryptoPerpetual:
        try:
            metadata = request("get_instrument", {"instrument_name": name})
        except deribit_rpc.PublicRpcError as error:
            if error.code in _NOT_LISTED_CODES:
                raise InstrumentNotListedError(VENUE, instrument_id) from error
            raise
        except HTTPError as error:
            # The name was already validated against the template, so a parameter error can only
            # mean the exchange has no such contract.
            if error.code == 400:
                raise InstrumentNotListedError(VENUE, instrument_id) from error
            raise
        if not isinstance(metadata, dict) or metadata.get("instrument_name") != name:
            raise ValueError("Deribit instrument metadata does not match request")
        if not eligible_instrument(metadata):
            raise InstrumentNotListedError(VENUE, instrument_id)
        return instrument_from_metadata(metadata, time.time_ns())

    deribit_rpc.pull_chart_bars(
        request, venue=VENUE, name=name, load_instrument=load_instrument,
        parse_rows=partial(deribit_rpc.chart_rows, label=LABEL),
        catalog_path=catalog_path, instrument_id=instrument_id, bar_type=bar_type, start=start, end=end,
    )


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    pull_bars(catalog_path=catalog_path, instrument_id=instrument_id, bar_type=bar_type, start=start, end=end,
              proxy_url=adapter_options.get("proxy_url"))
