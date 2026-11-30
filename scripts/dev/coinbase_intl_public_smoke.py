import argparse
import asyncio
import json
import time

from nautilus_trader.adapters.coinbase_intl.config import CoinbaseIntlDataClientConfig
from nautilus_trader.adapters.coinbase_intl.factories import CoinbaseIntlLiveDataClientFactory
from nautilus_trader.common.actor import Actor
from nautilus_trader.config import InstrumentProviderConfig, LiveExecEngineConfig, LoggingConfig, TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId, TraderId


class PublicFeed(Actor):
    def __init__(self, identity):
        super().__init__()
        self.identity = identity
        self.bar_type = BarType.from_str(f"{identity}-1-MINUTE-LAST-EXTERNAL")
        self.started_ns = time.time_ns()
        self.received = {}
        self.closed_bars = []
        self.trade_ts = 0
        self.ready = asyncio.Event()

    def on_start(self):
        self.subscribe_quote_ticks(self.identity)
        self.subscribe_trade_ticks(self.identity)
        self.subscribe_bars(self.bar_type)

    def on_stop(self):
        self.unsubscribe_bars(self.bar_type)
        self.unsubscribe_trade_ticks(self.identity)
        self.unsubscribe_quote_ticks(self.identity)

    def _received(self, kind, value):
        self.received[kind] = value
        if self.received.keys() >= {"quote", "trade", "closed_bar"}:
            self.ready.set()

    def on_quote_tick(self, tick):
        if tick.instrument_id == self.identity and 0 < tick.bid_price <= tick.ask_price:
            self._received("quote", tick.ts_event)

    def on_trade_tick(self, tick):
        if tick.instrument_id == self.identity and tick.size.as_decimal() > 0:
            self.trade_ts = tick.ts_event
            self._received("trade", str(tick.trade_id))

    def on_bar(self, bar):
        if bar.bar_type == self.bar_type and self.started_ns < bar.ts_event <= time.time_ns():
            self.closed_bars.append(bar.ts_event)
            self._received("closed_bar", bar.ts_event)


async def verify_reopen(node, probe, timeout):
    # The caller interrupts only the dedicated proxy this acceptance node uses; market data always comes from the exchange.
    client = next(iter(node.kernel.data_engine._clients.values()))
    socket = client._stream.client
    reader = socket._reader
    generation = socket.generation
    await asyncio.to_thread(socket._ws.close)
    async with asyncio.timeout(timeout):
        while socket.generation == generation or not client.opening_health_ok():
            await asyncio.sleep(0.1)
    assert socket._reader is reader
    print(json.dumps({"stage": "connected", "last_close": probe.closed_bars[-1]}), flush=True)
    async with asyncio.timeout(timeout):
        while reader.is_alive():
            await asyncio.sleep(0.1)
        assert not client.opening_health_ok()
        print(json.dumps({"stage": "sdk_stopped"}), flush=True)
        while socket._reader is reader or not client.opening_health_ok():
            await asyncio.sleep(0.1)
        recovered = time.time_ns()
        while min(probe.received["quote"], probe.trade_ts, probe.closed_bars[-1]) <= recovered:
            await asyncio.sleep(0.1)
    assert all(b - a == 60_000_000_000 for a, b in zip(probe.closed_bars, probe.closed_bars[1:]))
    with socket._sub_lock:
        assert all(len(callbacks) == 1 for callbacks in socket._subscriptions.values())
    print(json.dumps({"stage": "recovered", "consecutive_bars": len(probe.closed_bars)}), flush=True)
    return client._stream


async def observe(node, probe, timeout, expect_reopen):
    task = asyncio.create_task(node.run_async())
    ready = asyncio.create_task(probe.ready.wait())
    try:
        done, _ = await asyncio.wait({ready, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
        if not probe.ready.is_set():
            raise RuntimeError("Coinbase TradingNode did not receive a quote, trade and closed one-minute bar")
        if expect_reopen:
            recovered_stream = await verify_reopen(node, probe, timeout)
        print(json.dumps({"instrument": str(probe.identity), **probe.received}), flush=True)
    finally:
        ready.cancel()
        await node.stop_async()
        await task
    if expect_reopen:
        recovered_stream.schedule_restore()
        assert not recovered_stream.client._reader.is_alive() and recovered_stream._repair.done()


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--instrument", default="BTC_USDC-PERPETUAL.COINBASE_INTL")
    args.add_argument("--proxy-url")
    args.add_argument("--expect-reopen", action="store_true", help="Wait for the test proxy outage and recovery")
    args.add_argument("--timeout", type=int, default=145)
    values = args.parse_args()
    if values.expect_reopen and not values.proxy_url:
        args.error("--expect-reopen requires an isolated --proxy-url")
    identity = InstrumentId.from_str(values.instrument)
    probe = PublicFeed(identity)
    loop = asyncio.new_event_loop()
    node = TradingNode(config=TradingNodeConfig(
        trader_id=TraderId("COINBASE-PUBLIC-001"), logging=LoggingConfig(log_level="WARNING"),
        exec_engine=LiveExecEngineConfig(reconciliation=False),
        data_clients={"COINBASE_INTL": CoinbaseIntlDataClientConfig(
            instrument_provider=InstrumentProviderConfig(load_ids=frozenset({identity})),
            proxy_url=values.proxy_url,
        )}, timeout_connection=25, timeout_disconnection=10, timeout_post_stop=1,
    ), loop=loop)
    node.trader.add_actor(probe)
    node.add_data_client_factory("COINBASE_INTL", CoinbaseIntlLiveDataClientFactory)
    node.build()
    try:
        loop.run_until_complete(observe(node, probe, values.timeout, values.expect_reopen))
    finally:
        node.dispose()


if __name__ == "__main__":
    main()
