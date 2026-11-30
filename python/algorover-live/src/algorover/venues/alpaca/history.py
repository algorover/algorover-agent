"""Alpaca historical bars: the venue's candle requests, paging limits and interval names."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.persistence.catalog import ParquetDataCatalog
from tqdm import tqdm
from algorover.venues.market_data_availability import NoBarsReturnedError
from algorover.venues.bar_history.bar_store import write_bars
from algorover.venues.adapters import AdapterDescriptor
from algorover.venues.bar_history import bars as history_bars
from algorover.venues.bar_history import clients as history_clients
import logging
from algorover.venues.bar_history.request import HistoryPull
import asyncio

# One logger for every history download, whichever venue serves it.
LOGGER = logging.getLogger("algorover.backtesting.download")


ALPACA_SIP_DELAY = timedelta(minutes=15)


def _alpaca_recent_sip_retry_params(
    params: dict[str, Any],
    interval_end: datetime,
    error: Exception,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Build retry params that let Alpaca choose an entitlement-safe end time."""
    cause = error.__cause__
    current = (now or datetime.now(history_bars.UTC)).astimezone(history_bars.UTC)
    if (
        params.get("feed") != "sip"
        or interval_end <= current - ALPACA_SIP_DELAY
        or not isinstance(cause, HTTPError)
        or cause.code != 403
    ):
        return None
    retry = dict(params)
    # Alpaca resolves an omitted end to the safe boundary allowed by the account entitlement.
    retry.pop("end", None)
    return retry


async def _pull_alpaca_bars(
    *,
    catalog_path: Path,
    adapter: AdapterDescriptor,
    instrument_id: str,
    bar_type: str,
    start: datetime,
    end: datetime,
    adapter_options: dict[str, Any],
) -> None:
    """Download Alpaca bars via the Python HTTP client and write them to the catalog."""
    from nautilus_trader.adapters.alpaca.data import alpaca_interval_from_bar_type
    from nautilus_trader.adapters.alpaca.data import bars_from_alpaca
    from nautilus_trader.adapters.alpaca.factories import get_cached_alpaca_http_client
    from nautilus_trader.adapters.alpaca.providers import instrument_from_asset
    from nautilus_trader.adapters.alpaca.symbol import is_crypto_symbol
    from nautilus_trader.adapters.alpaca.symbol import parse_alpaca_instrument_id
    from urllib.parse import quote

    config = history_clients._client_config(adapter, adapter_options, instrument_id)
    demo = False
    if hasattr(config, "resolved_environment"):
        demo = bool(config.resolved_environment().is_demo)
    client = get_cached_alpaca_http_client(
        api_key=config.api_key,
        api_secret=config.api_secret,
        base_url=config.base_url_http,
        data_url=getattr(config, "base_url_data", None),
        demo=demo,
    )

    native, _listing = parse_alpaca_instrument_id(InstrumentId.from_str(instrument_id))
    asset = await client.request("get", f"/v2/assets/{quote(native, safe='')}")
    instrument = instrument_from_asset(asset, 0)
    if str(instrument.id) != instrument_id:
        raise RuntimeError(f"Alpaca asset {native} resolved to {instrument.id}, not {instrument_id}")

    catalog = ParquetDataCatalog(str(catalog_path))
    catalog.write_data([instrument])

    parsed_bar_type = BarType.from_str(bar_type)
    alpaca_interval_from_bar_type(parsed_bar_type)
    bar_delta = parsed_bar_type.spec.timedelta
    intervals = history_bars.missing_close_intervals(catalog_path, bar_type, start, end)
    existing_events = {bar.ts_event for bar in catalog.bars(bar_types=[bar_type])}
    expected_total = sum(
        max(0, int((interval_end - interval_start) / bar_delta) + 1)
        for interval_start, interval_end in intervals
    )
    crypto = is_crypto_symbol(native)
    path = "/v1beta3/crypto/us/bars" if crypto else "/v2/stocks/bars"
    with tqdm(total=expected_total, unit="bar", desc=f"ALPACA {bar_delta} bars") as progress:
        for interval_start, interval_end in intervals:
            params: dict[str, Any] = {
                "symbols": native,
                "timeframe": alpaca_interval_from_bar_type(parsed_bar_type),
                "start": interval_start.isoformat(),
                "end": interval_end.isoformat(),
                "limit": 10000,
                "sort": "asc",
            }
            if not crypto:
                params["adjustment"] = getattr(config, "adjustment", "all")
                params["feed"] = getattr(config, "feed", "iex")
            page_token = None
            interval_bars: list[Bar] = []
            while True:
                if page_token:
                    params["page_token"] = page_token
                try:
                    payload = await client.request("get", path, params, data=True)
                except Exception as exc:
                    retry_params = _alpaca_recent_sip_retry_params(params, interval_end, exc)
                    if retry_params is None:
                        raise
                    params = retry_params
                    LOGGER.info(
                        "Alpaca recent SIP query retried with the entitlement-safe default end",
                        extra={
                            "event": "data.pull.alpaca_sip_delayed_retry",
                            "params": {"instrument_id": instrument_id, "bar_type": bar_type},
                        },
                    )
                    payload = await client.request("get", path, params, data=True)
                rows = (payload or {}).get("bars", {}).get(native) or []
                interval_bars.extend(
                    bars_from_alpaca(
                        parsed_bar_type,
                        instrument,
                        rows,
                        use_regular_trading_hours=getattr(config, "use_regular_trading_hours", True),
                    ),
                )
                page_token = (payload or {}).get("next_page_token")
                if not page_token:
                    break
            start_ns = int(interval_start.timestamp() * 1_000_000_000)
            end_ns = int(interval_end.timestamp() * 1_000_000_000)
            interval_bars = [
                bar
                for bar in interval_bars
                if start_ns <= bar.ts_event <= end_ns and bar.ts_event not in existing_events
            ]
            progress.update(min(len(interval_bars), max(0, expected_total - progress.n)))
            normalized_bars = []
            for bar in interval_bars:
                values = Bar.to_dict(bar)
                values["ts_init"] = values["ts_event"]
                normalized_bars.append(Bar.from_dict(values))
            if normalized_bars:
                write_bars(catalog, bar_type, normalized_bars)
                existing_events.update(bar.ts_event for bar in normalized_bars)

    start_ns = int(start.timestamp() * 1_000_000_000)
    end_ns = int(end.timestamp() * 1_000_000_000)
    downloaded = [
        bar
        for bar in ParquetDataCatalog(str(catalog_path)).bars(bar_types=[bar_type])
        if start_ns <= bar.ts_event <= end_ns
    ]
    if not downloaded:
        raise NoBarsReturnedError(
            "ALPACA", bar_type, f"Native Alpaca adapter returned no {bar_type} bars for the requested period",
        )


def pull_history(pull: HistoryPull) -> None:
    """The venue's downloader for one ``backtesting`` data pull (``pull_data`` finds it by name)."""
    (catalog_path, adapter, instrument_id, bar_type,
     start, end, adapter_options) = (
        pull.catalog_path, pull.adapter, pull.instrument_id, pull.bar_type,
        pull.start, pull.end, pull.adapter_options)
    if not bar_type:
        raise ValueError("--bar-type is required when --data-type=bars")
    asyncio.run(
        _pull_alpaca_bars(
            catalog_path=catalog_path,
            adapter=adapter,
            instrument_id=instrument_id,
            bar_type=bar_type,
            start=start,
            end=end,
            adapter_options=adapter_options,
        ),
    )
