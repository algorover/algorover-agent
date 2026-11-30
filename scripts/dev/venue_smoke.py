#!/usr/bin/env python3
"""Demo-account smoke test of what a venue's adapter really does (ADR 0024).

For each venue it measures, on the venue's demo account only:

1. ``rest``      a signed account read (the credential check, read-only);
2. ``bars``      a live 1-minute ``LAST`` ``EXTERNAL`` bar arrives within ``--bar-wait`` seconds;
3. ``order``     a far-from-market limit buy is accepted, then cancelled;
4. ``lookup``    the adapter answers "where is this client order id?" while the order is open and
                 after it is cancelled, and how it answers for an id that never existed (None or an
                 error: the evidence behind the unresolved-order rule, 07 section 5).
5. ``fill``      (``--fill`` only) a minimum-size market buy fills, the single lookup reports it filled,
                 a reduce-only market sell closes it, every fill arrives once and the position ends flat.
                 This trades on the demo account; it is off by default.

Credentials are read at run time from a YAML file the user provides (``--accounts``, section
``test`` only; the ``pro`` section is never read) and exported into this process only. Nothing
is written to the repo or printed except pass/fail and the adapter's own error text. A failed
step is evidence for a ``GAPS`` entry in the venue's ``algorover/venues/<venue>/capabilities.py``; a
fully passing venue needs none.

    python scripts/dev/venue_smoke.py --accounts /path/account.yaml BINANCE GATEIO ...
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from algorover.venues.capabilities import live_bar_type
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import GenerateOrderStatusReport, GenerateOrderStatusReports
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import ClientId, ClientOrderId, InstrumentId
from nautilus_trader.trading.strategy import Strategy

# yaml section -> venue, and the credential fields each yaml entry fills (apiPassword is the passphrase).
SECTIONS = {"binance": "BINANCE", "okex5": "OKX", "bybit5": "BYBIT", "bitget": "BITGET", "bitget3": "BITGET", "gateio": "GATEIO",
            "hyperliquid": "HYPERLIQUID", "alpaca": "ALPACA", "lighter": "LIGHTER", "kalshi": "KALSHI", "dydx": "DYDX",
            "deribit": "DERIBIT"}
FIELDS = {"apiKey": "api_key", "apiSecret": "api_secret", "apiPassword": "api_passphrase"}
# Hyperliquid: apiKey is the main account address (it holds the funds; the key is an agent wallet), apiSecret the key.
VENUE_FIELDS = {"HYPERLIQUID": {"apiKey": "account_address", "apiSecret": "private_key"},
                # YAML fields are mapped only at run time; real keys are never printed or persisted.
                "LIGHTER": {"privateKey": "private_key", "apiSecret": "private_key",
                            "accountIndex": "account_index", "apiKeyIndex": "api_key_index"},
                # dYdX: apiSecret is the signing private key; walletAddress/subaccount are optional (default: key's address, 0).
                "DYDX": {"apiSecret": "private_key", "privateKey": "private_key",
                         "walletAddress": "wallet_address", "subaccount": "subaccount"}}
# Instruments to probe when the catalog has none (verified at run time by the adapter loading them).
EXTRA_INSTRUMENTS = {"BYBIT": "BTCUSDT-LINEAR.BYBIT", "BITGET": "BTCUSDT-USDT-FUTURES.BITGET",
                     "LIGHTER": "BTC-PERP.LIGHTER", "KALSHI": "BTC-USD-PERP.KALSHI", "DYDX": "BTC-USD-PERP.DYDX", "HYPERLIQUID": "BTC-USD-PERP.HYPERLIQUID", "ALPACA": "SPY:ARCA.ALPACA",
                     "DERIBIT": "BTC_USDC-PERPETUAL.DERIBIT"}
REQUEST_INSTRUMENT_VENUES = {"ALPACA"}
FIXED_PRICE_VENUES = {"ALPACA": Decimal("100")}   # SPY trades far above this price
ACCOUNT_TYPES = {"BINANCE": "USDT_FUTURES"}
NOTIONAL = Decimal("150")      # quote units per probe order: above typical minimum notionals
DISCOUNT = Decimal("0.93")     # the probe buy rests this fraction of the bid, far enough not to fill


def read_mapping(text: str) -> dict[str, Any]:
    """The nested ``key: value`` mappings of a simple YAML file (no lists, anchors or multi-line values)."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = line.strip().partition(":")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        value = value.strip().strip("'\"")
        if value:
            stack[-1][1][key.strip().strip("'\"")] = value
        else:
            child: dict[str, Any] = {}
            stack[-1][1][key.strip().strip("'\"")] = child
            stack.append((indent, child))
    return root


def load_credentials(path: Path, venue: str, chosen: dict[str, str] | None = None) -> dict[str, str]:
    """The ``test`` entry for ``venue``; ``chosen`` maps a venue to the yaml entry to use when there are several."""
    section = read_mapping(path.read_text(encoding="utf-8")).get("test") or {}
    for name, target in SECTIONS.items():
        if target == venue and (chosen or {}).get(venue, name) == name and isinstance(section.get(name), dict):
            fields = VENUE_FIELDS.get(target) or FIELDS
            values = {fields[key]: str(value) for key, value in section[name].items() if key in fields and value}
            # A multi-line PEM does not fit this reader's one-line values, so the yaml names its file.
            if section[name].get("apiSecretFile"):
                values["api_secret"] = Path(os.path.expanduser(section[name]["apiSecretFile"])).read_text(encoding="utf-8")
            return values
    return {}


def export(venue: str, credentials: dict[str, str]) -> None:
    for field, value in credentials.items():
        os.environ[f"{venue}_DEMO_{field.upper()}"] = value
        if field == "api_passphrase":
            os.environ[f"{venue}_DEMO_PASSPHRASE"] = value


def instrument_for(venue: str) -> str:
    from algorover_core.venue_catalog import CATALOG, instrument_id

    if venue in EXTRA_INSTRUMENTS:
        return EXTRA_INSTRUMENTS[venue]
    return instrument_id(venue, "BTC", "USDT") if venue in CATALOG else EXTRA_INSTRUMENTS[venue]


def step(results: dict[str, Any], name: str, passed: bool, detail: str = "") -> None:
    results["steps"][name] = {"passed": passed, "detail": detail[:300]}
    print(f"  {'PASS' if passed else 'FAIL'}  {name}  {detail[:200]}", flush=True)


def probe(venue: str, bar_wait: float, fill: bool = False) -> dict[str, Any]:
    results: dict[str, Any] = {"venue": venue, "mode": "demo", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "steps": {}}
    from algorover.venues.credential_check import check_credentials

    checked = check_credentials(venue, "demo")
    step(results, "rest", checked["result"] == "ok",
         checked["result"] if checked["result"] != "ok" else "balances: " + str(len(checked["balances"])))
    if checked["result"] != "ok":
        return results
    try:
        asyncio.run(run_node(venue, results, bar_wait, fill))
    except Exception as error:  # noqa: BLE001 - the adapter's own failure is the measurement
        if not (isinstance(error, RuntimeError) and str(error).startswith("Event loop stopped") and "bars" in results["steps"]):
            step(results, "node", False, f"{type(error).__name__}: {error}")
    return results


async def run_node(venue: str, results: dict[str, Any], bar_wait: float, fill: bool = False) -> None:
    from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, StrategyConfig, TradingNodeConfig
    from nautilus_trader.live.node import TradingNode

    from algorover.venues.environment import hyphens_allowed_in_client_order_ids
    from algorover.venues.node_blueprint import build_blueprint

    instrument = instrument_for(venue)
    from algorover_core.venue_catalog import CATALOG

    profile = CATALOG.get(venue)
    record = {"account_type": profile.account_type if profile else ACCOUNT_TYPES.get(venue, "MARGIN"),
              "adapter_options": {"instrument_types": list(profile.instrument_types)} if profile and profile.instrument_types else {}}
    blueprint = build_blueprint(venue=venue, mode="demo", venue_record=record, markets=[{"instrument_id": instrument}])
    config = TradingNodeConfig(data_clients=blueprint.data_clients, exec_clients=blueprint.exec_clients,
                               exec_engine=LiveExecEngineConfig(reconciliation=False),
                               logging=LoggingConfig(log_level=os.environ.get("SMOKE_LOG_LEVEL", "ERROR")), timeout_connection=45.0,
                               timeout_reconciliation=20.0, timeout_portfolio=20.0)
    node = TradingNode(config=config)
    for name, factory in blueprint.data_factories.items():
        node.add_data_client_factory(name, factory)
    for name, factory in blueprint.exec_factories.items():
        node.add_exec_client_factory(name, factory)
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    node.trader.add_strategy(Probe(StrategyConfig(strategy_id=f"Probe-{venue}", use_hyphens_in_client_order_ids=hyphens_allowed_in_client_order_ids(venue)), instrument, results, bar_wait, done, node, fill))
    node.build()
    runner = asyncio.create_task(node.run_async())
    try:
        await asyncio.wait_for(done, bar_wait + (210 if fill else 120))
    except asyncio.TimeoutError:
        step(results, "node", False, "probe did not finish in time")
    finally:
        # Stopping the node also stops the loop it runs in; the measurements are already recorded.
        for teardown in (node.stop_async(), asyncio.wait_for(runner, 30)):
            try:
                await teardown
            except (Exception, asyncio.CancelledError):  # noqa: BLE001
                pass
        node.dispose()


class Probe(Strategy):
    """Subscribes to bars and quotes, rests one far limit buy, looks it up, cancels it."""

    def __init__(self, config, instrument, results, bar_wait, done, node, fill=False):
        super().__init__(config)
        self.fill_enabled = fill
        self.fill_open = None
        self.fill_close = None
        self.fill_trades: dict[str, list[str]] = {}
        self.fill_lookup = None
        self.instrument_id = InstrumentId.from_str(instrument)
        self.results, self.bar_wait, self.done, self.node = results, bar_wait, done, node
        # A venue that streams no candles gets its bars aggregated from trades, as a real run does.
        self.bar_type = BarType.from_str(live_bar_type(self.instrument_id.venue.value, f"{instrument}-1-MINUTE-LAST-EXTERNAL"))
        self.order = None
        self.ro_order = None
        self.ro_done = False
        self.started = time.monotonic()
        self.ordered = False
        self.got_bar = False
        self.finished = False

    def on_start(self) -> None:
        if self.cache.instrument(self.instrument_id) is None and self.instrument_id.venue.value in REQUEST_INSTRUMENT_VENUES:
            # Alpaca's data client loads instruments into its provider but does not publish them to the cache on connect.
            self.request_instrument(self.instrument_id)
            return self._wait_for_instrument(20)
        self._begin()

    def _wait_for_instrument(self, seconds_left: int) -> None:
        if self.cache.instrument(self.instrument_id) is not None:
            return self._begin()
        if seconds_left <= 0:
            return self._begin()
        asyncio.get_running_loop().call_later(1, self._wait_for_instrument, seconds_left - 1)

    def _begin(self) -> None:
        if self.cache.instrument(self.instrument_id) is None:
            step(self.results, "instrument", False, f"{self.instrument_id} not loaded by the adapter")
            return self._finish()
        step(self.results, "instrument", True, str(self.instrument_id))
        self.subscribe_quote_ticks(self.instrument_id)
        self.subscribe_bars(self.bar_type)
        self.clock.set_timer("bar_deadline", timedelta(seconds=self.bar_wait),
                             callback=self._bar_deadline)
        if self.instrument_id.venue.value in FIXED_PRICE_VENUES:
            # No quote stream (Alpaca): rest a limit buy far below any plausible price instead of following the bid.
            self._place_limit(FIXED_PRICE_VENUES[self.instrument_id.venue.value])

    def on_quote_tick(self, tick) -> None:
        if self.ordered:
            return
        self._place_limit(Decimal(str(tick.bid_price)) * DISCOUNT)

    def _place_limit(self, raw_price: Decimal) -> None:
        if self.ordered:
            return
        self.ordered = True
        instrument = self.cache.instrument(self.instrument_id)
        price = instrument.make_price(raw_price)
        quantity = instrument.make_qty(max(NOTIONAL / Decimal(str(price)), Decimal(str(instrument.min_quantity or 0))))
        self.order = self.order_factory.limit(self.instrument_id, OrderSide.BUY, quantity, price,
                                              time_in_force=TimeInForce.GTC)
        self.submit_order(self.order)

    def on_bar(self, bar) -> None:
        if not self.got_bar:
            self.got_bar = True
            step(self.results, "bars", True, f"first bar after {int(time.monotonic() - self.started)}s")
            self._maybe_finish()

    def _bar_deadline(self, _event) -> None:
        if not self.got_bar:
            step(self.results, "bars", False, f"no 1-minute bar within {int(self.bar_wait)}s")
            self.got_bar = True
            self._maybe_finish()

    def _is_fill_probe(self, event) -> bool:
        return any(order is not None and event.client_order_id == order.client_order_id
                   for order in (self.fill_open, self.fill_close))

    def _start_fill(self) -> None:
        instrument = self.cache.instrument(self.instrument_id)
        quantity = instrument.make_qty(Decimal(str(instrument.min_quantity or instrument.size_increment)))
        self.fill_open = self.order_factory.market(self.instrument_id, OrderSide.BUY, quantity, time_in_force=TimeInForce.IOC)
        self.submit_order(self.fill_open)
        asyncio.get_running_loop().call_later(60, self._fill_deadline)

    def on_order_filled(self, event) -> None:
        if not self._is_fill_probe(event):
            return
        self.fill_trades.setdefault(event.client_order_id.value, []).append(event.trade_id.value)
        order = self.cache.order(event.client_order_id)
        if order is None or not order.is_closed:
            return
        if self.fill_open is not None and event.client_order_id == self.fill_open.client_order_id:
            asyncio.ensure_future(self._lookup_fill_then_close())
        elif self.fill_close is not None and event.client_order_id == self.fill_close.client_order_id:
            asyncio.get_running_loop().call_later(3, self._fill_result)

    async def _lookup_fill_then_close(self) -> None:
        client = self.node.kernel.exec_engine._clients.get(ClientId(self.instrument_id.venue.value))
        try:
            report = await client.generate_order_status_report(GenerateOrderStatusReport(
                instrument_id=self.instrument_id, client_order_id=self.fill_open.client_order_id, venue_order_id=None,
                command_id=UUID4(), ts_init=self.clock.timestamp_ns()))
            self.fill_lookup = (f"{report.order_status.name} filled={report.filled_qty}" if report is not None else "none")
        except Exception as error:  # noqa: BLE001
            self.fill_lookup = f"error:{type(error).__name__}"
        self.fill_close = self.order_factory.market(self.instrument_id, OrderSide.SELL, self.fill_open.filled_qty,
                                                    time_in_force=TimeInForce.IOC, reduce_only=True)
        self.submit_order(self.fill_close)

    def _fill_result(self) -> None:
        if "fill" in self.results["steps"]:
            return
        duplicates = {key: trades for key, trades in self.fill_trades.items() if len(trades) != len(set(trades))}
        flat = self.portfolio.is_flat(self.instrument_id)
        lookup_ok = bool(self.fill_lookup and self.fill_lookup.startswith("FILLED"))
        opened = self.fill_open.filled_qty if self.fill_open is not None else None
        step(self.results, "fill", lookup_ok and not duplicates and flat,
             f"opened={opened} lookup={self.fill_lookup} fills={sum(map(len, self.fill_trades.values()))} "
             f"duplicates={len(duplicates)} flat={flat}")
        self.results.setdefault("evidence", {})["fill_trades"] = self.fill_trades
        self._finish()

    def _fill_deadline(self) -> None:
        if "fill" not in self.results["steps"]:
            step(self.results, "fill", False, f"not completed within 60 s; lookup={self.fill_lookup} trades={self.fill_trades}")
            if not self.portfolio.is_flat(self.instrument_id):
                self.close_all_positions(self.instrument_id, reduce_only=True)
            self._finish()

    def _is_reduce_only_probe(self, event) -> bool:
        return self.ro_order is not None and event.client_order_id == self.ro_order.client_order_id

    def on_order_accepted(self, event) -> None:
        if self._is_reduce_only_probe(event):
            step(self.results, "reduce_only", False, "accepted with no position: the adapter did not forward reduce-only")
            self.ro_done = True
            self.cancelled = True
            return self._maybe_finish()
        if "order" in self.results["steps"]:
            return  # an adapter may report the acceptance more than once
        step(self.results, "order", True, "limit buy accepted")
        asyncio.ensure_future(self._lookup("open")).add_done_callback(lambda _f: self.cancel_order(self.order))

    def on_order_rejected(self, event) -> None:
        if self._is_fill_probe(event):
            step(self.results, "fill", False, f"rejected: {event.reason}")
            return self._finish()
        if self._is_reduce_only_probe(event):
            return self._reduce_only_refused(f"rejected: {event.reason}")
        step(self.results, "order", False, f"rejected: {event.reason}")
        self.results["steps"].setdefault("lookup", {"passed": False, "detail": "no order to look up"})
        self.cancelled = True
        self.ro_done = True
        self._maybe_finish()

    def on_order_denied(self, event) -> None:
        if self._is_reduce_only_probe(event):
            self._reduce_only_refused(f"denied: {event.reason}")

    def _reduce_only_refused(self, detail: str) -> None:
        step(self.results, "reduce_only", True, f"refused with no position (forwarded): {detail[:120]}")
        self.ro_done = True
        self.cancelled = True
        self._maybe_finish()

    def on_order_canceled(self, event) -> None:
        if self._is_fill_probe(event) or self._is_reduce_only_probe(event):
            return
        step(self.results, "cancel", True, "cancel acknowledged")
        asyncio.ensure_future(self._lookup("canceled")).add_done_callback(lambda _f: self._after_lookup())

    def _after_lookup(self) -> None:
        """A reduce-only buy with no position must be refused by the venue: an accepted one was sent as a plain order."""
        self.ro_order = self.order_factory.limit(self.instrument_id, OrderSide.BUY, self.order.quantity, self.order.price,
                                                 time_in_force=TimeInForce.GTC, reduce_only=True)
        self.submit_order(self.ro_order)
        asyncio.get_running_loop().call_later(15, self._reduce_only_deadline)

    def _reduce_only_deadline(self) -> None:
        if not self.ro_done:
            step(self.results, "reduce_only", False, "no answer within 15 s")
            self.ro_done = True
            self.cancelled = True
            self._maybe_finish()

    async def _lookup(self, phase: str) -> None:
        """Ask the adapter for the order by client id: found / not found / error."""
        from algorover.venues.capabilities import capabilities

        client = self.node.kernel.exec_engine._clients.get(ClientId(self.instrument_id.venue.value))
        answers = {}

        async def query(client_order_id, remaining: float | None = None) -> str:
            command = GenerateOrderStatusReport(instrument_id=self.instrument_id, client_order_id=client_order_id,
                                                venue_order_id=None, command_id=UUID4(),
                                                ts_init=self.clock.timestamp_ns())
            try:
                request = client.generate_order_status_report(command)
                report = await request if remaining is None else await asyncio.wait_for(request, remaining)
                return "found" if report is not None else "none"
            except Exception as error:  # noqa: BLE001
                return f"error:{type(error).__name__}"

        # Only the known order after its cancel may wait, within the window the capability declares, to become visible in history; the request itself is also limited by the remaining time.
        started = time.monotonic()
        window = float(capabilities(self.instrument_id.venue.value).visibility_delay_seconds) if phase == "canceled" else 0.0
        deadline = started + window
        attempts = 0
        while True:
            attempts += 1
            answers["known"] = await query(self.order.client_order_id, max(0.0, deadline - time.monotonic()) if window > 0 else None)
            if answers["known"] == "found" or window <= 0:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(2.0, remaining))
            if time.monotonic() >= deadline:
                break
        elapsed = round(time.monotonic() - started, 3)
        answers.update(known_attempts=attempts, known_elapsed_seconds=elapsed, visibility_window_seconds=window,
                       known_visible_after_seconds=elapsed if answers["known"] == "found" else None)
        # The unknown ID and the open-order list are each queried only once at the end, so visibility retries do not multiply the request count.
        answers["unknown"] = await query(ClientOrderId("ARSMOKE" + "0" * 12))
        # The engine also reads the open-order and fill lists (07 section 5), and after a restart the
        # single lookup has no cached venue order id: does the list show the order?
        try:
            reports = await client.generate_order_status_reports(GenerateOrderStatusReports(
                instrument_id=self.instrument_id, start=None, end=None, open_only=True,
                command_id=UUID4(), ts_init=self.clock.timestamp_ns()))
            answers["open_list"] = "found" if any(r.client_order_id == self.order.client_order_id for r in reports) else "none"
        except Exception as error:  # noqa: BLE001
            answers["open_list"] = f"error:{type(error).__name__}"
        ok = answers.get("known") == "found"
        key = "lookup" if phase == "open" else "lookup_after_cancel"
        step(self.results, key, ok, f"known={answers['known']} unknown={answers['unknown']} open_list={answers.get('open_list')} "
                                   f"known_attempts={attempts} known_elapsed={elapsed}s")
        self.results.setdefault("evidence", {})[f"lookup_{phase}"] = answers

    def _maybe_finish(self) -> None:
        if self.got_bar and (getattr(self, "cancelled", False)):
            if self.fill_enabled and self.fill_open is None and "order" in self.results["steps"]:
                return self._start_fill()
            if self.fill_open is None:
                self._finish()

    def _finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        for order in (self.order, self.ro_order):
            if order is not None and not order.is_closed:
                try:
                    self.cancel_order(order)
                except Exception:  # noqa: BLE001
                    pass
        if not self.done.done():
            self.done.set_result(None)



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("venues", nargs="+", help="venue names, e.g. BINANCE GATEIO")
    parser.add_argument("--accounts", required=True, type=Path, help="YAML file with a `test:` section of demo API keys")
    parser.add_argument("--entry", action="append", default=[], metavar="VENUE=NAME",
                        help="use this yaml entry for the venue, e.g. BITGET=bitget3")
    parser.add_argument("--bar-wait", type=float, default=90.0)
    parser.add_argument("--fill", action="store_true",
                        help="also open and close a minimum-size position on the demo account (trades)")
    parser.add_argument("--json", type=Path, help="write the results here (no credentials in it)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    for source in ("vendor/algorover-backtest-core/src", "python/algorover-core/src", "python/algorover-live/src"):
        sys.path.insert(0, str(root / source))
    all_results = []
    for venue in (name.upper() for name in args.venues):
        print(f"{venue} (demo)", flush=True)
        chosen = dict(item.upper().split("=", 1)[0:1] + [item.split("=", 1)[1]] for item in args.entry)
        credentials = load_credentials(args.accounts, venue, chosen)
        if not credentials:
            print("  SKIP  no credentials in the `test` section", flush=True)
            all_results.append({"venue": venue, "mode": "demo", "skipped": "no credentials"})
            continue
        export(venue, credentials)
        all_results.append(probe(venue, args.bar_wait, args.fill))
    if args.json:
        args.json.write_text(json.dumps(all_results, indent=2), encoding="utf-8")
    failed = [r["venue"] for r in all_results if any(not s["passed"] for s in r.get("steps", {}).values())]
    print("failed: " + (", ".join(failed) if failed else "none"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
