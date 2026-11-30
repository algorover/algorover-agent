import argparse
import asyncio
import json
import sqlite3
from contextlib import AsyncExitStack, ExitStack, closing
from decimal import Decimal
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from algorover.services.identity import IdentityService
from algorover.trading_engine.app.engine import Engine, EngineConfig
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.trading_engine.store.journal import Journal
from algorover.trading_engine.node.node_host import NodeSession
from algorover.trading_engine.prepare import EnginePreparer
from algorover.trading_engine.node.runner import NodeRunner
from algorover.venues.account_environment import load_venue_environment
from algorover.venues.node_blueprint import build_blueprint
from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, StrategyConfig, TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Money
from nautilus_trader.trading.strategy import Strategy


def ledger(journal):
    orders = journal.query_all("SELECT client_order_id, venue_order_id, quantity, filled_quantity, state "
                               "FROM intents ORDER BY client_order_id")
    fills = journal.query_all("SELECT * FROM fills ORDER BY venue, trade_id")
    closes = journal.query_all("SELECT * FROM closed_positions ORDER BY position_id, ts_closed")
    return orders, fills, closes


def replay(journal, instance_id, rounds):
    row = journal.query_one("SELECT short_code, spec FROM instances WHERE instance_id = ?", (instance_id,))
    spec = row["spec"]
    record = spec["record"]
    instruments = tuple(InstrumentId.from_str(value) for value in spec["instruments"])
    meta = {item["key"]: item["value"] for item in journal.query_all("SELECT key, value FROM meta")}
    venue = meta["venue"]
    assert (venue, meta["mode"]) == ("COINBASE_INTL", "live")
    blueprint = build_blueprint(venue=venue, mode=meta["mode"], venue_record=record["venues"][0], markets=record["markets"])
    runner = NodeRunner(lambda instances, extra: blueprint)
    engine = Engine(EngineConfig(meta["environment"], meta["trading_account_key"], meta["account_ref"], venue,
                                 meta["mode"], meta["engine_runtime_id"]),
                    journal, EnginePreparer(venue=venue, mode=meta["mode"]), partial(NodeSession, runner))
    before = ledger(journal)
    engine.start(run_controller=False)
    lookback = engine.reconciliation_lookback_mins([instance_id], list(map(str, instruments)))
    session = NodeSession(runner, engine)
    session.blueprint = blueprint
    session.instance_ids = frozenset({instance_id})
    engine.node = session
    strategy = record["strategy"]
    name = strategy["parameters"].get("strategy_id") or strategy["strategy_path"].rsplit(":", 1)[-1]
    with ExitStack() as cleanup, asyncio.Runner() as event_loop:
        # Use the same strategy start gate as a live start, keeping the strategy and control thread stopped so the node only syncs.
        node = TradingNode(loop=event_loop.get_loop(), config=TradingNodeConfig(
            logging=LoggingConfig(log_level="ERROR"), data_clients=blueprint.data_clients, exec_clients=blueprint.exec_clients,
            exec_engine=LiveExecEngineConfig(reconciliation=True, reconciliation_lookback_mins=lookback), timeout_post_stop=1,
        ))
        cleanup.callback(node.dispose)
        node.add_data_client_factory(venue, blueprint.data_factories[venue])
        node.add_exec_client_factory(venue, blueprint.exec_factories[venue])
        node.build()
        kernel = node.kernel
        claim = Strategy(StrategyConfig(strategy_id=name, order_id_tag=row["short_code"], oms_type="NETTING",
                                       external_order_claims=list(instruments)))
        kernel.trader.add_strategy(claim)
        binding = StrategyBinding(instance_id, str(claim.id), tuple(map(str, instruments)))
        session.node = node
        probe = session._opening_probe()
        assert probe is not None and not probe(require_running=False)
        session.gateway = IntentGateway(kernel, engine, [binding], opening_health=probe)
        session.gateway.install()
        session._gate_startup()

        async def verify():
            async with AsyncExitStack() as connected:
                connected.push_async_callback(kernel.stop_async)
                await kernel.start_async()
                assert kernel.exec_engine.check_connected() and not kernel.trader.is_running and not claim.is_running
                assert await session._wait(lambda: probe(require_running=False), 15), "Coinbase opening health did not become ready"
                client = session._exec_client()
                mass = await client.generate_mass_status(lookback_mins=lookback)
                trade_ids = {fill["trade_id"] for fill in before[1] if fill["instance_id"] == instance_id}
                reported = [fill for trades in mass.fill_reports.values() for fill in trades if str(fill.trade_id) in trade_ids]
                assert trade_ids and {str(fill.trade_id) for fill in reported} == trade_ids, "Incomplete startup fill history"
                entry = next(order for order in kernel.cache.orders() if not order.is_reduce_only)
                assert session.gateway._opening_denial(entry) == "snapshot_unavailable", "Wrong opening denial before admission"
                for _ in range(rounds):
                    await client._sync_account(full=True)
                    snapshot = await session._snapshot()
                    assert snapshot.healthy, snapshot.problem
                    engine.apply_snapshot(snapshot)
                    # Check the real fills in the startup report even when the instance's fills are older than the periodic reconciliation window.
                    session._backfill_fills(reported)
                    await session._correct_fill_commissions(reported)
                    assert engine.platform_blocked() != "journal_unavailable", "Historical fills halted the trading journal"
                    assert ledger(journal) == before, "Historical recovery changed the journaled orders, fills or P&L"
                    for fill in reported:
                        order_id = kernel.cache.client_order_id(fill.venue_order_id)
                        assert order_id is not None and fill.trade_id in kernel.cache.order(order_id).trade_ids, (
                            "A journaled Coinbase fill is missing from its recovered Nautilus order"
                        )
                    for instrument in instruments:
                        expected = sum(position.signed_decimal_qty for position in mass.position_reports[instrument])
                        assert kernel.portfolio.net_position(instrument) == expected, "Recovered position differs from Coinbase"
                return before

        return event_loop.run(verify())


def check(source, instance_id):
    IdentityService().require_account()
    load_venue_environment("COINBASE_INTL", "live")
    scratch = Path(__file__).resolve().parents[2] / ".local"
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=scratch, prefix="coinbase-recovery-") as directory:
        copy = Path(directory) / "journal.sqlite3"
        with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(copy)) as destination:
                original.backup(destination)
        with closing(Journal(copy)) as journal:
            orders, fills, closes = replay(journal, instance_id, rounds=2)
        with closing(Journal(copy)) as journal:
            assert replay(journal, instance_id, rounds=1) == (orders, fills, closes)
    return {"orders": len(orders), "fills": len(fills), "closed_positions": len(closes),
            "fees_usdc": str(sum(Money.from_str(fill["commission"]).as_decimal() for fill in fills)),
            "realized_pnl_usdc": str(sum(Decimal(close["realized_pnl"]) for close in closes)),
            "reconciliations": 3, "cold_starts": 2}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify Coinbase recovery against a read-only copy of an existing live journal.")
    parser.add_argument("journal", type=Path)
    parser.add_argument("instance_id")
    args = parser.parse_args()
    print(json.dumps(check(args.journal, args.instance_id)))
