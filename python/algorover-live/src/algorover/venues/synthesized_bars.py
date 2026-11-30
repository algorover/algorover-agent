"""Subscribe and request a finer candle when the venue has no bar of the strategy's length.

The strategy keeps the bar type it asked for (``2-HOUR-LAST-EXTERNAL``). Nautilus
would otherwise hand that type to the adapter, which rejects it. This installs
one hook on the live data client: the adapter only ever sees a candle it lists,
and completed windows are published again under the strategy's bar type.
History for a trade-aggregated bar (Kraken) is read from chart candles the same way.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from algorover.venues.bar_synthesis import (
    aggregate_ohlc,
    duration_ns,
    history_source_bar_type,
    parse_bar,
    stream_source_bar_type,
)

_INSTALLED = False


class _Window:
    """One target bar assembled from the finer candles that close inside it."""

    def __init__(self, target: str, source_ns: int, target_ns: int) -> None:
        self.target = target
        self.source_ns = source_ns
        self.target_ns = target_ns
        self.need = target_ns // source_ns
        self._open: dict[int, dict[int, tuple]] = {}
        self._done: set[int] = set()

    def add(self, row: tuple) -> tuple | None:
        close_ns = int(row[0])
        window = ((close_ns - self.source_ns) // self.target_ns + 1) * self.target_ns
        if window in self._done:
            return None
        stale = [item for item in self._open if item < window]
        for item in stale:
            self._open.pop(item, None)
        bucket = self._open.setdefault(window, {})
        bucket[close_ns] = row
        if len(bucket) != self.need or window not in bucket:
            return None
        ordered = [bucket[item] for item in sorted(bucket)]
        if ordered[0][0] != window - (self.target_ns - self.source_ns):
            return None
        self._done.add(window)
        self._open.pop(window, None)
        combined = aggregate_ohlc(ordered, self.source_ns, self.target_ns)
        return combined[-1] if combined else None


def install_synthesized_bars() -> None:
    """Teach ``LiveMarketDataClient`` to aggregate a missing interval. Idempotent."""
    global _INSTALLED
    if _INSTALLED:
        return
    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.data.messages import RequestBars
    from nautilus_trader.data.messages import SubscribeBars
    from nautilus_trader.data.messages import UnsubscribeBars
    from nautilus_trader.live.data_client import LiveMarketDataClient
    from nautilus_trader.model.data import Bar
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    subscribe_bars = LiveMarketDataClient.subscribe_bars
    unsubscribe_bars = LiveMarketDataClient.unsubscribe_bars
    request_bars = LiveMarketDataClient.request_bars
    handle_data = LiveMarketDataClient._handle_data
    handle_bars = LiveMarketDataClient._handle_bars

    def _state(client) -> dict:
        return client.__dict__.setdefault("_synthesized_bars", {
            "targets": {}, "sources": {}, "native": set(), "windows": {}, "requests": {},
        })

    def _row(bar: Bar) -> tuple:
        return (
            int(bar.ts_event), bar.open.as_decimal(), bar.high.as_decimal(), bar.low.as_decimal(),
            bar.close.as_decimal(), bar.volume.as_decimal(), int(bar.open.precision),
            int(bar.volume.precision), int(bar.ts_init),
        )

    def _bar(target: str, row: tuple, ts_init: int) -> Bar:
        price_precision, size_precision = int(row[6]), int(row[7])

        def price(value: Decimal) -> Price:
            return Price(Decimal(f"{value:.{price_precision}f}"), price_precision)

        volume = Decimal(f"{row[5]:.{size_precision}f}")
        size = Quantity.zero(size_precision) if volume == 0 else Quantity(volume, size_precision)
        return Bar(
            bar_type=BarType.from_str(target),
            open=price(row[1]), high=price(row[2]), low=price(row[3]), close=price(row[4]),
            volume=size, ts_event=int(row[0]), ts_init=ts_init,
        )

    def _window(state: dict, target: str, source: str) -> _Window:
        windows = state["windows"]
        if target not in windows:
            target_ns = duration_ns(parse_bar(target).step, parse_bar(target).aggregation)
            source_ns = duration_ns(parse_bar(source).step, parse_bar(source).aggregation)
            windows[target] = _Window(target, source_ns, target_ns)
        return windows[target]

    def _subscribe(self, command) -> None:
        venue = command.bar_type.instrument_id.venue.value
        target = str(command.bar_type)
        source = stream_source_bar_type(venue, target)
        state = _state(self)
        if source is None:
            state["native"].add(target)
            subscribe_bars(self, command)
            return
        state["targets"][target] = source
        users = state["sources"].setdefault(source, set())
        first = not users and source not in state["native"]
        users.add(target)
        _window(state, target, source)
        if not first:
            return
        self._log.info(f"Aggregating {target} from {source}")
        subscribe_bars(self, SubscribeBars(
            bar_type=BarType.from_str(source),
            client_id=command.client_id,
            venue=command.venue,
            command_id=command.id,
            ts_init=command.ts_init,
            params=command.params,
        ))

    def _unsubscribe(self, command) -> None:
        state = _state(self)
        target = str(command.bar_type)
        source = state["targets"].pop(target, None)
        if source is None:
            state["native"].discard(target)
            if state["sources"].get(target):
                return
            unsubscribe_bars(self, command)
            return
        users = state["sources"].get(source, set())
        users.discard(target)
        state["windows"].pop(target, None)
        if users or source in state["native"]:
            return
        state["sources"].pop(source, None)
        unsubscribe_bars(self, UnsubscribeBars(
            bar_type=BarType.from_str(source),
            client_id=command.client_id,
            venue=command.venue,
            command_id=command.id,
            ts_init=command.ts_init,
            params=command.params,
        ))

    def _request(self, request) -> None:
        venue = request.bar_type.instrument_id.venue.value
        target = str(request.bar_type)
        parsed = parse_bar(target)
        source = stream_source_bar_type(venue, target)
        if source is None and parsed is not None and parsed.source == "INTERNAL":
            source = history_source_bar_type(venue, target)
        if source is None:
            request_bars(self, request)
            return
        target_ns = duration_ns(parsed.step, parsed.aggregation)
        source_ns = duration_ns(parse_bar(source).step, parse_bar(source).aggregation)
        ratio = target_ns // source_ns
        limit = request.limit * ratio if request.limit else 0
        if limit > 1000:
            limit = 0
        start = request.start
        if start is not None and target_ns is not None:
            start = start - timedelta(seconds=target_ns // 1_000_000_000)
        child = RequestBars(
            bar_type=BarType.from_str(source),
            start=start,
            end=request.end,
            limit=limit,
            client_id=request.client_id,
            venue=request.venue,
            callback=None,
            request_id=UUID4(),
            ts_init=request.ts_init,
            params=request.params,
        )
        _state(self)["requests"][str(child.id)] = (target, request, source_ns, target_ns)
        self._log.info(f"Requesting {source} to aggregate {target}")
        request_bars(self, child)

    def _publish(self, data) -> None:
        handle_data(self, data)
        bar_type = getattr(data, "bar_type", None)
        if bar_type is None:
            return
        state = _state(self)
        source = str(bar_type)
        for target in list(state["sources"].get(source, ())):
            combined = _window(state, target, source).add(_row(data))
            if combined is not None:
                handle_data(self, _bar(target, (*combined, data.open.precision, data.volume.precision, data.ts_init), int(data.ts_init)))

    def _respond(self, bar_type, bars, correlation_id, start, end, params) -> None:
        pending = _state(self)["requests"].pop(str(correlation_id), None)
        if pending is None:
            handle_bars(self, bar_type, bars, correlation_id, start, end, params)
            return
        target, parent, source_ns, target_ns = pending
        rows = [_row(bar)[:6] for bar in bars]
        aggregated = aggregate_ohlc(rows, source_ns, target_ns)
        start_ns = None if parent.start is None else int(parent.start.timestamp() * 1_000_000_000)
        end_ns = None if parent.end is None else int(parent.end.timestamp() * 1_000_000_000)
        kept = [
            row for row in aggregated
            if (start_ns is None or row[0] >= start_ns) and (end_ns is None or row[0] <= end_ns)
        ]
        if parent.limit:
            kept = kept[-parent.limit:]
        precision = (int(bars[0].open.precision), int(bars[0].volume.precision)) if bars else (0, 0)
        built = [_bar(target, (*row, *precision, row[0]), row[0]) for row in kept]
        handle_bars(self, BarType.from_str(target), built, parent.id, parent.start, parent.end, parent.params)

    LiveMarketDataClient.subscribe_bars = _subscribe
    LiveMarketDataClient.unsubscribe_bars = _unsubscribe
    LiveMarketDataClient.request_bars = _request
    LiveMarketDataClient._handle_data = _publish
    LiveMarketDataClient._handle_bars = _respond
    _INSTALLED = True
