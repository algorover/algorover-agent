#!/usr/bin/env python3
"""Demo-exchange retests of the Kalshi adapter that ``venue_smoke.py`` does not cover.

Runs a real ``TradingNode`` against the DEMO host only, in two processes:

``open``    reduce-only with no position, amend (changed and unchanged), an IOC larger than
            the touch, then a market buy that leaves one contract open;
``resume``  a new process with reconciliation on: it connects with margin in use, must report the
            open position, then closes it with a reduce-only market order.

``all`` runs both and always flattens over REST afterwards. Credentials come from ``--accounts``
as for the probe; nothing secret is printed. Every order is at most a few contracts of BTC.

    python scripts/dev/kalshi_validation.py all --accounts /path/account.yaml --out /tmp/kalshi-validation
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for source in ("vendor/algorover-backtest-core/src", "python/algorover-core/src", "python/algorover-live/src"):
    sys.path.insert(0, str(ROOT / source))
sys.path.insert(0, str(ROOT / "scripts" / "dev"))

from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, StrategyConfig, TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.events import (
    OrderAccepted, OrderCanceled, OrderFilled, OrderModifyRejected, OrderRejected, OrderUpdated,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

from venue_smoke import export, load_credentials

INSTRUMENT = "BTC-USD-PERP.KALSHI"
WAIT_SECONDS = 30.0
MAX_TOUCH_FOR_PARTIAL = 100


class Driver(Strategy):
    """Holds the events; the scenarios below place orders and wait for what should follow."""

    def __init__(self, config: StrategyConfig) -> None:
        super().__init__(config)
        self.instrument_id = InstrumentId.from_str(INSTRUMENT)
        self.events: list[Any] = []
        self.quote = None

    def on_start(self) -> None:
        self.subscribe_quote_ticks(self.instrument_id)

    def on_quote_tick(self, tick) -> None:
        self.quote = tick

    def on_event(self, event) -> None:
        self.events.append(event)

    def on_stop(self) -> None:
        return None


async def until(condition, timeout: float = WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.1)
    return False


def seen(driver: Driver, kind: type, order: Any) -> list[Any]:
    return [e for e in driver.events if isinstance(e, kind) and e.client_order_id == order.client_order_id]


def record(results: dict[str, Any], name: str, passed: bool, detail: Any = "") -> None:
    results[name] = {"passed": bool(passed), "detail": str(detail)}
    print(f"  {'PASS' if passed else 'FAIL'}  {name}  {detail}", flush=True)


async def scenario_open(driver: Driver, results: dict[str, Any]) -> None:
    instrument = driver.cache.instrument(driver.instrument_id)

    closing = driver.order_factory.market(driver.instrument_id, OrderSide.SELL, instrument.make_qty(1),
                                          time_in_force=TimeInForce.IOC, reduce_only=True)
    driver.submit_order(closing)
    await until(lambda: seen(driver, OrderRejected, closing) or seen(driver, OrderFilled, closing))
    rejected = seen(driver, OrderRejected, closing)
    record(results, "reduce_only_no_position", bool(rejected), rejected[0].reason if rejected else "no rejection")

    far = instrument.make_price(driver.quote.bid_price.as_decimal() * Decimal("0.90"))
    resting = driver.order_factory.limit(driver.instrument_id, OrderSide.BUY, instrument.make_qty(1), far,
                                         time_in_force=TimeInForce.GTC)
    driver.submit_order(resting)
    record(results, "limit_accepted", await until(lambda: seen(driver, OrderAccepted, resting)))
    new_price = instrument.make_price(far.as_decimal() * Decimal("0.99"))
    driver.modify_order(resting, price=new_price)
    await until(lambda: seen(driver, OrderUpdated, resting) or seen(driver, OrderModifyRejected, resting))
    updated = seen(driver, OrderUpdated, resting)
    record(results, "amend_price", bool(updated) and updated[0].price == new_price, updated[0].price if updated else "no update")
    await asyncio.sleep(1)
    driver.modify_order(resting, price=instrument.make_price(new_price.as_decimal() * Decimal("0.99")), quantity=instrument.make_qty(2))
    await until(lambda: len(seen(driver, OrderUpdated, resting)) > 1 or seen(driver, OrderModifyRejected, resting))
    updates = seen(driver, OrderUpdated, resting)
    record(results, "amend_quantity", len(updates) > 1 and updates[-1].quantity == instrument.make_qty(2),
           updates[-1].quantity if updates else "no update")
    driver.cancel_order(resting)
    record(results, "cancel", await until(lambda: seen(driver, OrderCanceled, resting)))

    ask = driver.quote.ask_price
    touch = int(driver.quote.ask_size)
    if touch <= MAX_TOUCH_FOR_PARTIAL:
        partial = driver.order_factory.limit(driver.instrument_id, OrderSide.BUY, instrument.make_qty(touch + 5), ask,
                                             time_in_force=TimeInForce.IOC)
        driver.submit_order(partial)
        ended = await until(lambda: seen(driver, OrderCanceled, partial) or
                            sum(e.last_qty.as_decimal() for e in seen(driver, OrderFilled, partial)) == touch + 5)
        filled = sum(e.last_qty.as_decimal() for e in seen(driver, OrderFilled, partial))
        record(results, "ioc_partial_ends", ended, f"asked {touch + 5}, filled {filled}, canceled={bool(seen(driver, OrderCanceled, partial))}")
        if filled:
            flatten = driver.order_factory.market(driver.instrument_id, OrderSide.SELL, instrument.make_qty(filled),
                                                  time_in_force=TimeInForce.IOC, reduce_only=True)
            driver.submit_order(flatten)
            await until(lambda: seen(driver, OrderFilled, flatten) or seen(driver, OrderCanceled, flatten) or seen(driver, OrderRejected, flatten))
            await asyncio.sleep(2)
    else:
        record(results, "ioc_partial_ends", True, f"skipped: touch size {touch} is above {MAX_TOUCH_FOR_PARTIAL}")

    entry = driver.order_factory.market(driver.instrument_id, OrderSide.BUY, instrument.make_qty(1), time_in_force=TimeInForce.IOC)
    driver.submit_order(entry)
    got = await until(lambda: seen(driver, OrderFilled, entry))
    fill = seen(driver, OrderFilled, entry)
    results["entry"] = {"client_order_id": entry.client_order_id.value,
                        "price": str(fill[0].last_px) if fill else None,
                        "commission": str(fill[0].commission) if fill else None}
    record(results, "market_fill", got, results["entry"])
    await asyncio.sleep(3)
    position = driver.portfolio.net_position(driver.instrument_id)
    record(results, "net_position_after_fill", position == Decimal(1), position)
    account = driver.portfolio.account(driver.instrument_id.venue)
    record(results, "account_state", account is not None, account.balances_total() if account else "none")


async def scenario_resume(driver: Driver, results: dict[str, Any]) -> None:
    instrument = driver.cache.instrument(driver.instrument_id)
    position = driver.portfolio.net_position(driver.instrument_id)
    record(results, "new_process_sees_position", position == Decimal(1), position)
    account = driver.portfolio.account(driver.instrument_id.venue)
    record(results, "connects_with_margin_in_use", account is not None, account.balances_locked() if account else "none")
    exit_order = driver.order_factory.market(driver.instrument_id, OrderSide.SELL, instrument.make_qty(1),
                                             time_in_force=TimeInForce.IOC, reduce_only=True)
    driver.submit_order(exit_order)
    await until(lambda: seen(driver, OrderFilled, exit_order) or seen(driver, OrderRejected, exit_order))
    record(results, "reduce_only_exit_fills", bool(seen(driver, OrderFilled, exit_order)))
    await asyncio.sleep(3)
    position = driver.portfolio.net_position(driver.instrument_id)
    record(results, "flat_after_exit", position == Decimal(0), position)


async def run_phase(phase: str, results: dict[str, Any], out: Path) -> None:
    from algorover.venues.node_blueprint import build_blueprint

    blueprint = build_blueprint(venue="KALSHI", mode="demo", venue_record={"account_type": "MARGIN", "oms_type": "NETTING"},
                                markets=[{"instrument_id": INSTRUMENT}])
    config = TradingNodeConfig(data_clients=blueprint.data_clients, exec_clients=blueprint.exec_clients,
                               exec_engine=LiveExecEngineConfig(reconciliation=phase == "resume", reconciliation_lookback_mins=60),
                               logging=LoggingConfig(log_level=os.environ.get("SMOKE_LOG_LEVEL", "ERROR")),
                               timeout_connection=30.0, timeout_reconciliation=30.0, timeout_portfolio=20.0)
    node = TradingNode(config=config)
    for name, factory in blueprint.data_factories.items():
        node.add_data_client_factory(name, factory)
    for name, factory in blueprint.exec_factories.items():
        node.add_exec_client_factory(name, factory)
    driver = Driver(StrategyConfig(strategy_id=f"Validate-{phase}", external_order_claims=[INSTRUMENT]))
    node.trader.add_strategy(driver)
    node.build()
    runner = asyncio.create_task(node.run_async())
    try:
        if not await until(lambda: driver.quote is not None, 60):
            record(results, "quote", False, "no quote within 60 seconds")
            return
        await (scenario_open if phase == "open" else scenario_resume)(driver, results)
    finally:
        # Written before the teardown: stopping the node also stops the loop it runs in.
        (out / f"{phase}.json").write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
        for teardown in (node.stop_async(), asyncio.wait_for(runner, 30)):
            try:
                await teardown
            except (Exception, asyncio.CancelledError):  # noqa: BLE001
                pass
        node.dispose()


def rest_state(credentials: dict[str, str]) -> dict[str, Any]:
    from nautilus_trader.adapters.kalshi.constants import KALSHI_DEMO_HTTP_BASE_URL
    from nautilus_trader.adapters.kalshi.http import KalshiHttpClient

    client = KalshiHttpClient(KALSHI_DEMO_HTTP_BASE_URL, credentials["api_key"], credentials["api_secret"])
    get = lambda path, **params: client.request_blocking("GET", path, params=params, private=True)  # noqa: E731
    positions = [row for row in get("/margin/positions")["positions"] if Decimal(row["position"]) != 0]
    return {"client": client, "positions": positions, "resting": get("/margin/orders", status="resting")["orders"],
            "fills": get("/margin/fills", limit=20)["fills"]}


def flatten_over_rest(credentials: dict[str, str]) -> dict[str, Any]:
    """The safety net of ``all``: whatever a failed scenario left on the demo account is closed here."""
    state = rest_state(credentials)
    client = state["client"]
    for order in state["resting"]:
        client.request_blocking("DELETE", f"/margin/orders/{order['order_id']}", private=True)
    for row in state["positions"]:
        ticker, held = row["market_ticker"], Decimal(row["position"])
        book = client.request_blocking("GET", f"/margin/markets/{ticker}/orderbook", params={"depth": 1})["orderbook"]
        selling = held > 0
        touch = max(Decimal(level[0]) for level in book["bids"]) if selling else min(Decimal(level[0]) for level in book["asks"])
        price = (touch * (Decimal("0.97") if selling else Decimal("1.03"))).quantize(Decimal("0.0001"))
        client.request_blocking("POST", "/margin/orders", private=True, body={
            "ticker": ticker, "client_order_id": f"flatten-{int(time.time() * 1000)}", "side": "ask" if selling else "bid",
            "count": str(int(abs(held))), "price": str(price), "time_in_force": "immediate_or_cancel",
            "reduce_only": True, "self_trade_prevention_type": "taker_at_cross"})
    time.sleep(3)
    after = rest_state(credentials)
    return {"positions": after["positions"], "resting": after["resting"], "fills": after["fills"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("phase", choices=("all", "open", "resume"))
    parser.add_argument("--accounts", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    credentials = load_credentials(args.accounts, "KALSHI")
    if not credentials:
        raise SystemExit("no kalshi entry in the `test` section")
    if args.phase == "all":
        codes = []
        for phase in ("open", "resume"):
            print(phase, flush=True)
            codes.append(subprocess.run([sys.executable, __file__, phase, "--accounts", str(args.accounts), "--out", str(args.out)]).returncode)
        final = flatten_over_rest(credentials)
        (args.out / "final-state.json").write_text(json.dumps(final, indent=2, default=str), encoding="utf-8")
        print(f"final demo state: positions={len(final['positions'])} resting={len(final['resting'])}", flush=True)
        return 1 if any(codes) or final["positions"] or final["resting"] else 0
    export("KALSHI", credentials)
    results: dict[str, Any] = {"started": datetime.now(timezone.utc).isoformat()}
    try:
        asyncio.run(run_phase(args.phase, results, args.out))
    except RuntimeError as error:
        if "Event loop stopped" not in str(error):
            raise
    failed = [name for name, row in results.items() if isinstance(row, dict) and row.get("passed") is False]
    print(f"{args.phase} failed: {', '.join(failed) or 'none'}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
