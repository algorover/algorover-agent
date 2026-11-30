"""A Nautilus data catalog with the Binance BTCUSDT perpetual and synthetic 1-hour bars.

End-to-end backtests read it instead of downloading market data: the bars cover the
requested period, so the backtest's gap check finds nothing to fetch.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from pathlib import Path

INSTRUMENT_ID = "BTCUSDT-PERP.BINANCE"
BAR_TYPE = f"{INSTRUMENT_ID}-1-HOUR-LAST-EXTERNAL"


def write_catalog(path: Path, *, days: int, ahead_hours: int = 2) -> int:
    """Hourly bars from ``days`` ago until ``ahead_hours`` from now; returns the bar count."""
    from nautilus_trader.model.data import Bar, BarType
    from nautilus_trader.persistence.catalog import ParquetDataCatalog
    from nautilus_trader.test_kit.providers import TestInstrumentProvider

    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    bar_type = BarType.from_str(BAR_TYPE)
    hour = timedelta(hours=1)
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    first, last = now - timedelta(days=days), now + ahead_hours * hour
    bars = []
    moment, index = first, 0
    while moment <= last:
        mid = 60_000 + 1_500 * math.sin(index / 24)
        close = mid + 200 * math.sin(index / 5)
        high, low = max(mid, close) + 50, min(mid, close) - 50
        ts = int(moment.timestamp() * 1_000_000_000)
        bars.append(Bar(bar_type, instrument.make_price(mid), instrument.make_price(high), instrument.make_price(low),
                        instrument.make_price(close), instrument.make_qty(10), ts, ts))
        moment += hour
        index += 1
    path.mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(str(path))
    catalog.write_data([instrument])
    catalog.write_data(bars)
    return len(bars)
