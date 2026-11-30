"""Upbit historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
import time
from nautilus_trader.model.data import BarType
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import bar_store as history_store
from algorover.venues.bar_history.request import HistoryPull


def _pull_upbit_bars(
    *, catalog_path: Path, instrument_id: str, bar_type: str,
    start: datetime, end: datetime, proxy_url: str | None,
) -> None:
    """Public minute candles. A window that starts before listed history is not a partial series."""
    from nautilus_trader.adapters.upbit.history import closed_candles
    from nautilus_trader.adapters.upbit.history import minute_unit
    from nautilus_trader.adapters.upbit.http import UpbitHttpClient
    from nautilus_trader.adapters.upbit.parsing import instrument_from_market
    from nautilus_trader.adapters.upbit.symbol import market_from_instrument_id
    from nautilus_trader.model.enums import bar_aggregation_to_str

    from algorover.venues.market_data_availability import MarketDataInsufficientError

    parsed = BarType.from_str(bar_type)
    if str(parsed.instrument_id) != instrument_id:
        raise ValueError("Upbit bar type instrument does not match requested instrument")
    unit = minute_unit(parsed.spec.step, bar_aggregation_to_str(parsed.spec.aggregation))
    if unit is None:
        raise ValueError(f"Upbit does not provide {parsed.spec} candles")
    market = market_from_instrument_id(instrument_id)
    client = UpbitHttpClient(proxy_url=proxy_url)
    now = datetime.now(history_bars.UTC)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    rows = closed_candles(client, market, unit, start_ms, end_ms, int(now.timestamp() * 1000))
    if not rows:
        raise NoBarsReturnedError("UPBIT", bar_type)
    step_ms = unit * 60_000
    first_close = datetime.fromtimestamp((rows[0][0] + step_ms) / 1000, history_bars.UTC)
    # USDT minutes omit empty minutes, so a short opening hole is not a late listing.
    # A gap longer than a day still matches the backtest's opening tolerance.
    if first_close - start > timedelta(days=1):
        raise MarketDataInsufficientError(
            "UPBIT", instrument_id, bar_type, start, first_close,
            detail=f"Upbit {market} {unit}-minute history starts at {first_close.isoformat()}",
        )
    instrument = instrument_from_market(market, rows[-1][4], time.time_ns())
    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    existing = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type], start=start_ns, end=end_ns)}
    written = history_store._store_bars(
        catalog, bar_type, history_bars._bars_from_ohlcv(instrument, parsed, rows),
        start_ns=start_ns, end_ns=end_ns, existing_events=existing,
    )
    if not written and not existing:
        raise NoBarsReturnedError("UPBIT", bar_type)


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    _pull_upbit_bars(
        catalog_path=catalog_path, instrument_id=instrument_id, bar_type=bar_type,
        start=start, end=end, proxy_url=adapter_options.get("proxy_url"),
    )
