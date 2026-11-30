"""Build a bar the venue does not list from a finer bar it does.

A target such as 2 hours is the open, high, low, close and volume of the finer
bars whose opens fall inside that window (two 1-hour bars). Months have no
fixed length, so they are never built this way. The live node uses the result
for venues that stream candles. A venue that streams none (Kraken) still
aggregates the running bar from trades; only its history uses these candles.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from algorover.venues.capabilities import venue_trading
from algorover.venues.registry import venue_hook


_UNIT_NS = {
    "SECOND": 1_000_000_000,
    "MINUTE": 60 * 1_000_000_000,
    "HOUR": 3_600 * 1_000_000_000,
    "DAY": 86_400 * 1_000_000_000,
    "WEEK": 7 * 86_400 * 1_000_000_000,
}

# A venue's ``capabilities`` module may add to what the historical download can request:
# ``HISTORY_EXTRA_BARS``: chart intervals fetched in addition to its ``live_bars``;
# ``HISTORY_ONLY_BARS``: the intervals of a venue whose live stream has not been measured.


@dataclass(frozen=True)
class ParsedBar:
    """``<instrument>-<step>-<aggregation>-<price>-<source>``, composite suffix removed."""

    instrument: str
    step: int
    aggregation: str
    price: str
    source: str

    @property
    def spec(self) -> str:
        return f"{self.step}-{self.aggregation}"


def parse_bar(bar_type: str) -> ParsedBar | None:
    """The standard bar type, or None when it is not ``step-aggregation-price-source``."""
    standard = str(bar_type).split("@", 1)[0]
    parts = standard.rsplit("-", 4)
    if len(parts) != 5 or not parts[1].isdigit():
        return None
    instrument, step, aggregation, price, source = parts
    if not instrument:
        return None
    return ParsedBar(instrument, int(step), aggregation.upper(), price.upper(), source.upper())


def duration_ns(step: int, aggregation: str) -> int | None:
    """Length of ``step`` ``aggregation`` units, or None for tick, month and year bars."""
    unit = _UNIT_NS.get(aggregation.upper())
    if unit is None or step < 1:
        return None
    return step * unit


def duration_seconds(bar_type: str) -> int | None:
    """The bar's length in seconds, or None when it has no fixed length."""
    parsed = parse_bar(bar_type)
    if parsed is None:
        return None
    span = duration_ns(parsed.step, parsed.aggregation)
    return None if span is None else span // 1_000_000_000


def history_specs(venue: str) -> frozenset[str] | None:
    """Intervals a historical download can request, or None when the venue was not measured."""
    venue = venue.upper()
    trading = venue_trading(venue)
    history_only = venue_hook(venue, "capabilities", "HISTORY_ONLY_BARS")
    if trading.live_bars is None and history_only is None:
        return None
    specs = set(trading.live_bars or ())
    specs.update(venue_hook(venue, "capabilities", "HISTORY_EXTRA_BARS") or ())
    specs.update(history_only or ())
    return frozenset(specs)


def _coarsest_divisor(step: int, aggregation: str, specs: frozenset[str]) -> str | None:
    target = duration_ns(step, aggregation)
    if target is None:
        return None
    best_spec = None
    best_span = 0
    for spec in specs:
        parsed_step, _, parsed_aggregation = spec.partition("-")
        if not parsed_step.isdigit():
            continue
        span = duration_ns(int(parsed_step), parsed_aggregation)
        if span is None or span >= target or target % span != 0:
            continue
        if span > best_span:
            best_span = span
            best_spec = f"{int(parsed_step)}-{parsed_aggregation.upper()}"
    return best_spec


def _source_bar_type(parsed: ParsedBar, spec: str) -> str:
    return f"{parsed.instrument}-{spec}-LAST-EXTERNAL"


def stream_source_bar_type(venue: str, bar_type: str) -> str | None:
    """A finer streamed candle to aggregate into ``bar_type``, or None to subscribe it as-is.

    Venues that stream no candles return None: the running bar is built from trades.
    """
    parsed = parse_bar(bar_type)
    trading = venue_trading(venue)
    if (parsed is None or parsed.price != "LAST" or parsed.source != "EXTERNAL"
            or trading.live_bars is None or trading.external_bars_as == "internal"):
        return None
    if parsed.spec in trading.live_bars:
        return None
    spec = _coarsest_divisor(parsed.step, parsed.aggregation, trading.live_bars)
    return None if spec is None else _source_bar_type(parsed, spec)


def history_source_bar_type(venue: str, bar_type: str) -> str | None:
    """A finer historical candle to download and aggregate into ``bar_type``, or None."""
    parsed = parse_bar(bar_type)
    specs = history_specs(venue)
    if parsed is None or parsed.price != "LAST" or specs is None or parsed.spec in specs:
        return None
    spec = _coarsest_divisor(parsed.step, parsed.aggregation, specs)
    return None if spec is None else _source_bar_type(parsed, spec)


def aggregate_ohlc(
    rows: list[tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal]],
    source_ns: int,
    target_ns: int,
) -> list[tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal]]:
    """Complete target windows from close-stamped source rows ``(close_ns, o, h, l, c, v)``.

    A window is emitted only when every source bar is present. Its close is the
    window end, aligned to the Unix epoch the same way a Nautilus time bar is.
    """
    if source_ns < 1 or target_ns < source_ns or target_ns % source_ns != 0:
        return []
    need = target_ns // source_ns
    windows: dict[int, dict[int, tuple[int, Decimal, Decimal, Decimal, Decimal, Decimal]]] = {}
    for row in rows:
        close_ns = int(row[0])
        open_ns = close_ns - source_ns
        window = (open_ns // target_ns + 1) * target_ns
        windows.setdefault(window, {})[close_ns] = row
    aggregated = []
    first_close_offset = target_ns - source_ns
    for window in sorted(windows):
        items = windows[window]
        if len(items) != need or window not in items:
            continue
        ordered = [items[close] for close in sorted(items)]
        if ordered[0][0] != window - first_close_offset:
            continue
        aggregated.append((
            window,
            ordered[0][1],
            max(item[2] for item in ordered),
            min(item[3] for item in ordered),
            ordered[-1][4],
            sum(item[5] for item in ordered),
        ))
    return aggregated
