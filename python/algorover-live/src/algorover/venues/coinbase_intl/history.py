"""Public history download for Coinbase International perpetuals; the catalog is the sole owner
of metadata and cache.

The gateway is Deribit's JSON-RPC API, so requests and paging reuse ``deribit_rpc``; instrument
construction and bar parsing keep the vendor's Coinbase implementation.
"""
from datetime import datetime, timezone
from pathlib import Path
import time
from functools import partial
from typing import Any

from nautilus_trader.adapters.coinbase_intl.constants import CANDLE_MINUTES, HTTP_BASE_URL
from nautilus_trader.adapters.coinbase_intl.parsing import chart_rows, instrument_from_metadata
from nautilus_trader.adapters.coinbase_intl.symbol import instrument_name
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog

from algorover_core.venue_catalog import CATALOG
from algorover.venues.deribit import rpc as deribit_rpc
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.bar_history.request import HistoryPull


PublicRpcError = deribit_rpc.PublicRpcError


def public_request(method: str, params: dict[str, Any], *, proxy_url: str | None = None) -> Any:
    """At most three sequential requests; permission/parameter errors fail immediately, and
    interrupts are not caught."""
    return deribit_rpc.public_request(HTTP_BASE_URL, method, params, label="Coinbase", proxy_url=proxy_url)


def pull_bars(*, catalog_path: Path, instrument_id: str, bar_type: str,
              start: datetime, end: datetime, proxy_url: str | None = None) -> None:
    """Download over a closed range of close times; at most 1000 open points per page, and pages
    already written are reused when a failed run is repeated."""
    request = partial(public_request, proxy_url=proxy_url) if proxy_url else public_request
    name = instrument_name(instrument_id)
    parsed = BarType.from_str(bar_type)
    minutes = int(parsed.spec.timedelta.total_seconds()) // 60
    if str(parsed.instrument_id) != instrument_id or minutes not in CANDLE_MINUTES or parsed.spec.timedelta.total_seconds() != minutes * 60:
        raise ValueError("Coinbase unsupported source bar; synthesize 4h and UTC days from 1h")

    def load_instrument() -> Any:
        try:
            metadata = request("get_instrument", {"instrument_name": name})
        except PublicRpcError as error:
            if error.code == 11050:
                raise InstrumentNotListedError("COINBASE_INTL", instrument_id) from error
            raise
        if not isinstance(metadata, dict) or metadata.get("instrument_name") != name:
            raise ValueError("Coinbase instrument metadata does not match request")
        from nautilus_trader.adapters.coinbase_intl.symbol import eligible_instrument
        if not eligible_instrument(metadata):
            raise InstrumentNotListedError("COINBASE_INTL", instrument_id)
        return instrument_from_metadata(metadata, time.time_ns())

    deribit_rpc.pull_chart_bars(
        request, venue="COINBASE_INTL", name=name, load_instrument=load_instrument, parse_rows=chart_rows,
        catalog_path=catalog_path, instrument_id=instrument_id, bar_type=bar_type, start=start, end=end,
    )

def history_evidence(catalog_path: Path, markets: tuple, start: datetime, end: datetime) -> dict[str, Any]:
    """Freeze the evidence from the actual catalog; a rerun from cache touches no network and does
    not change the fetch time."""
    catalog = ParquetDataCatalog(str(catalog_path))
    evidence = []
    for market in markets:
        if market.venue.upper() != "COINBASE_INTL":
            continue
        instruments = catalog.instruments(instrument_ids=[market.instrument_id])
        bars = catalog.bars(bar_types=[market.bar_type], start=start.isoformat(), end=end.isoformat())
        if not instruments or not bars:
            raise ValueError("Coinbase history evidence is missing")
        info = instruments[-1].info
        evidence.append({"instrument_id": market.instrument_id, "bar_type": market.bar_type,
                         "source": HTTP_BASE_URL, "instrument_snapshot": info,
                         "bar_count": len(bars),
                         "actual_start": datetime.fromtimestamp(bars[0].ts_event/1e9, timezone.utc).isoformat(),
                         "actual_end": datetime.fromtimestamp(bars[-1].ts_event/1e9, timezone.utc).isoformat()})
    return {"markets": evidence, "assumptions": list(CATALOG["COINBASE_INTL"].backtest_assumptions)}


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
