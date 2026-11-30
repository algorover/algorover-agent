import argparse
import asyncio
import json
import os
import socket
import ssl
import sys
from collections import Counter
from contextlib import AsyncExitStack, ExitStack
from urllib.parse import urlsplit

from nautilus_trader.adapters.coinbase_intl.sdk import CoinbaseRest, certificate_bundle, decoded_secret, key_trade_permission, private_channels, require_sdk
from nautilus_trader.adapters.coinbase_intl.transport import RoutedWebSocket


async def proxy_check():
    from coinbase.deribit._generated.channels import ticker_instrument_name_interval

    # The standalone acceptance process may connect only to the two test proxies; accidental direct connections are blocked before the system call.
    urls = [os.environ["COINBASE_TEST_HTTP_PROXY"], os.environ["COINBASE_TEST_HTTPS_PROXY"]]
    peers = []
    for scheme, url in zip(("http", "https"), urls, strict=True):
        address = urlsplit(url)
        if address.scheme != scheme or not address.hostname:
            raise ValueError(f"A real {scheme} proxy is required")
        port = address.port or (443 if scheme == "https" else 80)
        peers.append({row[4][:2] for row in socket.getaddrinfo(address.hostname, port, type=socket.SOCK_STREAM)})
    if peers[0] & peers[1]:
        raise ValueError("The two proxy endpoints must be distinct")
    counts = Counter()
    def record(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple):
            target = args[1][:2]
            if not any(target in group for group in peers):
                raise PermissionError("Coinbase SDK attempted a connection outside the selected proxies")
            counts[target] += 1
    sys.addaudithook(record)
    loop = asyncio.get_running_loop()
    channel = ticker_instrument_name_interval("BTC_USDC-PERPETUAL", "100ms")
    clients = []
    async with AsyncExitStack() as cleanup:
        for index, url in enumerate(urls):
            before = counts.copy()
            async with CoinbaseRest(url) as rest:
                metadata = await rest.read(rest.client.public_get_instrument, instrument_name="BTC_USDC-PERPETUAL")
                assert metadata["instrument_name"] == "BTC_USDC-PERPETUAL"
            client = RoutedWebSocket(loop, api_key=None, api_secret=None, proxy_url=url,
                                     tls=ssl.create_default_context(cafile=certificate_bundle()))
            cleanup.push_async_callback(asyncio.to_thread, client.close)
            await asyncio.to_thread(client.open)
            ready = asyncio.Event()
            def notified(data, name, event=ready):
                if name == channel and data["instrument_name"] == "BTC_USDC-PERPETUAL":
                    loop.call_soon_threadsafe(event.set)
            ack = await asyncio.to_thread(client.subscribe, [channel], notified)
            assert ack["public"]["result"] == [channel]
            await asyncio.wait_for(ready.wait(), 20)
            assert set(counts - before) <= peers[index] and sum((counts - before).values()) >= 2
            clients.append((client, ready))
        for index, (client, ready) in enumerate(clients):
            before = counts.copy()
            ready.clear()
            await asyncio.to_thread(client._ws.close)
            async with asyncio.timeout(45):
                while client.connection_count < 2:
                    await asyncio.sleep(0.1)
                ready.clear()
                await ready.wait()
            assert set(counts - before) <= peers[index] and sum((counts - before).values()) >= 1
            ack = await asyncio.to_thread(client.unsubscribe, [channel])
            assert ack["public"]["result"] == [channel]
    assert all(not client.connected and not client._reader.is_alive() for client, _ in clients)
    return {"http": "connected_and_reconnected", "https": "connected_and_reconnected", "readers_closed": True}


async def account_check():
    from algorover.venues.environment import resolve_proxy_url
    from nautilus_trader.adapters.coinbase_intl.reports import account_amounts

    key = os.environ["COINBASE_INTL_LIVE_API_KEY"]
    secret = decoded_secret(os.environ["COINBASE_INTL_LIVE_API_SECRET"])
    route = resolve_proxy_url()
    async with CoinbaseRest(route, api_key=key, api_secret=secret) as rest:
        summary = await rest.read(rest.client.private_get_account_summary, currency="USDC", extended=True)
        account_amounts(summary)
        positions = await rest.read(rest.client.private_get_positions, currency="USDC", kind="future")
        orders = await rest.read(rest.client.private_get_open_orders_by_currency, currency="USDC", kind="future")
        assert isinstance(positions, list) and isinstance(orders, list)
    client = RoutedWebSocket(asyncio.get_running_loop(), api_key=key, api_secret=secret, proxy_url=route,
                             tls=ssl.create_default_context(cafile=certificate_bundle()))
    try:
        await asyncio.to_thread(client.open)
        channels = private_channels()
        ack = await asyncio.to_thread(client.subscribe, list(channels))
        assert set(ack["private"]["result"]) == set(channels)
        allowed = await key_trade_permission(client)
        return {"account_read": True, "positions_read": True, "orders_read": True, "private_channels": True,
                "trade_permission": allowed, "orders_sent": 0}
    finally:
        await asyncio.to_thread(client.close)


def connection_check(instrument):
    from algorover.venues.node_blueprint import build_blueprint
    from nautilus_trader.adapters.coinbase_intl.reports import account_amounts
    from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, TradingNodeConfig
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.identifiers import InstrumentId, TraderId

    venue = "COINBASE_INTL"
    identity = InstrumentId.from_str(instrument)
    bar = BarType.from_str(f"{identity}-1-MINUTE-LAST-EXTERNAL")
    blueprint = build_blueprint(venue=venue, mode="live", venue_record={"account_type": "MARGIN", "oms_type": "NETTING"},
                                markets=[{"venue": venue, "instrument_id": str(identity), "bar_type": str(bar)}])
    loop = asyncio.new_event_loop()
    with ExitStack() as cleanup:
        node = TradingNode(loop=loop, config=TradingNodeConfig(
            trader_id=TraderId("COINBASE-READ-001"), logging=LoggingConfig(log_level="ERROR"),
            data_clients=blueprint.data_clients, exec_clients=blueprint.exec_clients,
            exec_engine=LiveExecEngineConfig(reconciliation=True, reconciliation_lookback_mins=120),
            timeout_connection=25, timeout_disconnection=10, timeout_post_stop=1,
        ))
        cleanup.callback(node.dispose)
        node.add_data_client_factory(venue, blueprint.data_factories[venue])
        node.add_exec_client_factory(venue, blueprint.exec_factories[venue])
        node.build()

        async def observe():
            # This node has its own cache and no registered strategy. Connect in live order and read the same recovery report.
            assert not node.trader.strategy_ids()
            kernel = node.kernel
            async with AsyncExitStack() as connected:
                connected.push_async_callback(kernel.stop_async)
                await kernel.start_async()
                if not (kernel.data_engine.check_connected() and kernel.exec_engine.check_connected()
                        and kernel.portfolio.initialized and node.trader.is_running):
                    raise RuntimeError("Coinbase market or execution client failed to start or reconcile")
                data, = kernel.data_engine._clients.values()
                execution, = kernel.exec_engine._clients.values()
                async with asyncio.timeout(20):
                    while not (execution.opening_health_ok() and data.opening_health_ok()
                               and kernel.cache.quote_tick(identity) and kernel.cache.bar(bar)):
                        await asyncio.sleep(0.1)
                # Hold the history-query lock on this standalone node and check that the real balance still returns within the reconciliation time limit.
                async with execution._rest._lock, asyncio.timeout(20):
                    started = loop.time()
                    account_amounts(await execution.account_summary())
                    balance_read_ms = round((loop.time() - started) * 1000)
                await execution.generate_mass_status(lookback_mins=120)
                return {"instrument": str(identity), "account_registered": True, "trading_permission": execution.trading_permission,
                        "quote": True, "closed_bar": True, "order_fill_position_reports": True,
                        "balance_while_history_busy_ms": balance_read_ms, "strategies": 0}

        return loop.run_until_complete(observe())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify Coinbase routes or an explicitly supplied read-only account.")
    parser.add_argument("check", choices=("proxy", "account", "connection"))
    parser.add_argument("--instrument", default="SOL_USDC-PERPETUAL.COINBASE_INTL")
    args = parser.parse_args()
    require_sdk()
    result = connection_check(args.instrument) if args.check == "connection" else asyncio.run(
        proxy_check() if args.check == "proxy" else account_check())
    print(json.dumps(result))
