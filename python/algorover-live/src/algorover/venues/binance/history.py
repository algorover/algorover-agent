"""Binance historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import time
from typing import Any
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from algorover.venues.market_data_availability import InstrumentNotListedError
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import clients as history_clients
from algorover.venues.bar_history import public_http
import logging
from algorover.venues.bar_history.request import HistoryPull

# One logger for every history download, whichever venue serves it.
LOGGER = logging.getLogger("algorover.backtesting.download")


class RetryingBinanceClient:
    """A ``BinanceHttpClient`` whose requests are bounded and retried; everything else is the client's.

    The market API and the instrument provider only call ``send_request``; a request that got no
    answer (or a server error) is logged and sent again after a growing pause, up to ``attempts``.
    A refusal (4xx: a bad symbol, a rate limit the client should back off from) is never retried.
    """

    def __init__(self, inner: Any, *, attempts: int = public_http.CATALOG_HTTP_ATTEMPTS,
                 pauses: tuple[float, ...] = public_http.CATALOG_HTTP_RETRY_PAUSES_SECONDS,
                 timeout_secs: int = public_http.CATALOG_HTTP_TIMEOUT_SECONDS) -> None:
        self._inner, self._attempts, self._pauses = inner, max(1, attempts), pauses
        transport = getattr(inner, "_client", None)
        if transport is not None and not isinstance(transport, public_http._BoundedTransport):
            inner._client = public_http._BoundedTransport(transport, timeout_secs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def send_request(self, http_method: Any, url_path: str, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(1, self._attempts + 1):
            started = time.monotonic()
            try:
                return await self._inner.send_request(http_method, url_path, *args, **kwargs)
            except Exception as error:  # noqa: BLE001 - only transport failures are retried
                if not public_http._transport_failure(error) or attempt == self._attempts:
                    raise
                pause = self._pauses[min(attempt, len(self._pauses)) - 1] if self._pauses else 0
                LOGGER.warning("Binance request got no answer; retrying", extra={
                    "event": "catalog.binance.retry",
                    "params": {"path": url_path.split("?")[0], "attempt": attempt, "attempts": self._attempts,
                               "error": type(error).__name__, "elapsed_ms": int((time.monotonic() - started) * 1000),
                               "pause_seconds": pause}})
                if pause:
                    await asyncio.sleep(pause)
        raise AssertionError("unreachable")


def _binance_request_window(
    start: datetime,
    end: datetime,
    interval_ns: int,
) -> tuple[int, int, int, int]:
    """Map an inclusive close-time gap to Binance's open-time request window."""
    if interval_ns <= 0:
        raise ValueError("Binance bar interval must be positive")
    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    first_close_ns = ((start_ns + interval_ns - 1) // interval_ns) * interval_ns
    last_close_ns = (end_ns // interval_ns) * interval_ns
    if first_close_ns > last_close_ns:
        raise ValueError("Binance request period contains no complete bar close")
    # Weekly, monthly, and multi-day Binance klines use venue-native open
    # boundaries which need not align with Unix-epoch multiples. Their close
    # is normalized below into the canonical slot, so include one leading
    # interval that may contain the first requested canonical close.
    return (
        (first_close_ns - 2 * interval_ns) // 1_000_000,
        (last_close_ns - interval_ns) // 1_000_000,
        first_close_ns,
        last_close_ns,
    )


async def _pull_binance_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Binance Futures bars using its native provider and HTTP market API.

    Binance's backtest download client only serves an instrument after its live
    provider has initialized.  The download-node path does not connect that
    provider first, so use the adapter's own provider and market API directly.
    """
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.adapters.binance.common.enums import BinanceKlineInterval
    from nautilus_trader.adapters.binance.factories import get_cached_binance_http_client
    from nautilus_trader.adapters.binance.futures.enums import BinanceFuturesEnumParser
    from nautilus_trader.adapters.binance.futures.http.market import BinanceFuturesMarketHttpAPI
    from nautilus_trader.adapters.binance.futures.providers import BinanceFuturesInstrumentProvider
    from nautilus_trader.common.component import LiveClock

    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    if not config.account_type.is_futures:
        raise ValueError("Binance bar download currently requires a Futures account type")
    clock = LiveClock()
    environment = config.environment or BinanceEnvironment.LIVE
    client = RetryingBinanceClient(get_cached_binance_http_client(
        clock=clock,
        account_type=config.account_type,
        api_key=config.api_key,
        api_secret=config.api_secret,
        key_type=config.key_type,
        base_url=config.base_url_http,
        environment=environment,
        is_us=config.us,
        proxy_url=config.proxy_url or public_http._https_proxy_url(),
    ))
    catalog = ParquetDataCatalog(str(catalog_path))
    cached_instruments = catalog.instruments(instrument_ids=[instrument_id])
    target = cached_instruments[0] if cached_instruments else None
    if target is None:
        provider = BinanceFuturesInstrumentProvider(
            client=client,
            clock=clock,
            account_type=config.account_type,
            config=config.instrument_provider,
        )
        await provider.initialize()
        target = provider.find(InstrumentId.from_str(instrument_id))
    if target is None:
        raise InstrumentNotListedError("BINANCE", instrument_id, f"Native Binance adapter did not return {instrument_id}")

    native_bar_type = BarType.from_str(bar_type)
    interval_ns = int(native_bar_type.spec.timedelta.total_seconds() * 1_000_000_000)
    request_start_ms, request_end_ms, first_close_ns, last_close_ns = _binance_request_window(
        start,
        end,
        interval_ns,
    )
    _normalize_binance_catalog_bars(catalog, bar_type, interval_ns)
    resolution = BinanceFuturesEnumParser().parse_nautilus_bar_aggregation(
        native_bar_type.spec.aggregation,
    )
    try:
        interval = BinanceKlineInterval(f"{native_bar_type.spec.step}{resolution}")
    except ValueError as exc:
        raise ValueError(f"Unsupported Binance bar interval: {native_bar_type.spec}") from exc
    market = BinanceFuturesMarketHttpAPI(client, account_type=config.account_type)
    downloaded = await market.request_binance_bars(
        bar_type=native_bar_type,
        interval=interval,
        start_time=request_start_ms,
        end_time=request_end_ms,
        limit=1_000,
    )
    now_ns = clock.timestamp_ns()
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    normalized_bars = []
    for bar in downloaded:
        if bar.ts_event >= now_ns:
            continue
        values = Bar.to_dict(bar)
        # Binance reports a completed kline at close - 1 ms.  Nautilus's
        # catalog interval checker expects close-stamped external bars.
        close_ns = ((bar.ts_event + interval_ns - 1) // interval_ns) * interval_ns
        if close_ns < first_close_ns or close_ns > last_close_ns or close_ns in existing_events:
            continue
        values["ts_event"] = close_ns
        values["ts_init"] = close_ns
        normalized_bars.append(Bar.from_dict(values))
    if not normalized_bars and not existing_events:
        raise NoBarsReturnedError("BINANCE", bar_type, f"Native Binance adapter returned no complete {bar_type} bars")
    catalog.write_data([target])
    if normalized_bars:
        write_bars(catalog, bar_type, normalized_bars)


def _normalize_binance_catalog_bars(
    catalog: ParquetDataCatalog,
    bar_type: str,
    interval_ns: int,
) -> None:
    """Migrate Binance's close-minus-one-millisecond klines once in place."""
    files = catalog.filter_files(
        Bar,
        catalog.get_file_list_from_data_cls(Bar),
        identifiers=[bar_type],
    )
    for file_path in files:
        bars = catalog.query(Bar, files=[file_path])
        if not bars or all(bar.ts_event % interval_ns == 0 for bar in bars):
            continue
        normalized = []
        for bar in bars:
            values = Bar.to_dict(bar)
            close_ns = ((bar.ts_event + interval_ns - 1) // interval_ns) * interval_ns
            values["ts_event"] = close_ns
            values["ts_init"] = close_ns
            normalized.append(Bar.from_dict(values))
        catalog.fs.rm(file_path)
        catalog.write_data(normalized)


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_binance_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
