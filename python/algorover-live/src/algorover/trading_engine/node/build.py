"""Building a node for one trading account: the Nautilus node and its clients, the platform strategy, each instance's strategy, and the gate that holds strategy start until the platform has reconciled."""

from __future__ import annotations

import asyncio
import signal
from typing import Any
from nautilus_trader.config import ImportableStrategyConfig, LiveDataEngineConfig, LiveExecEngineConfig, LiveRiskEngineConfig, LoggingConfig, TradingNodeConfig
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, VenueOrderId
from nautilus_trader.trading.config import StrategyFactory
from algorover.venues.capabilities import run_account_type
from algorover.platform.network_proxy import company_proxy_url
from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.app import netting_resume
from algorover.trading_engine.node.gateway import IntentGateway, StrategyBinding
from algorover.venues.environment import hyphens_allowed_in_client_order_ids
from algorover.trading_engine.venue_specific import node_venue
from algorover.trading_engine.node import connect_diagnostics
from algorover.trading_engine.node import market_view
from algorover.trading_engine.node import platform_strategy
from algorover.trading_engine.node import session_common


class Build:
    def __init__(self, session: Any) -> None:
        self.session = session

    def _build(self, loop: asyncio.AbstractEventLoop) -> None:
        # A retry keeps the previous attempt's failure reason (Engine._start_node carried it over).
        self.session.engine.node_phase("connecting", self.session.engine.phase_reason, self.session.engine.phase_parameters)
        from algorover.venues.synthesized_bars import install_synthesized_bars
        install_synthesized_bars()
        session_common.clear_adapter_caches()
        extra = tuple(self.session.engine.node_instruments())
        try:
            self.session.blueprint = self.session.runner._blueprint_factory(self.session._instances, extra)
            self.session._via_company_proxy = bool(company_proxy_url())
        except Exception as error:
            code = getattr(error, "code", None) or "node_configuration_invalid"
            # A frozen identity mismatch must not go through account archive-and-rebind: the account's
            # positions, orders and journal must be kept.
            parameters = getattr(error, "parameters", None)
            venue = getattr(getattr(self.session.engine, "config", None), "venue", "")
            mode = getattr(getattr(self.session.engine, "config", None), "mode", None)
            self.session._end_reason = node_venue(venue, mode).configuration_failure_code(code, parameters)
            raise
        blueprint = self.session.blueprint
        session_common._venue(self.session).init_session(self.session)
        instruments = sorted(set(blueprint.instruments))
        # Each instance claims its instruments' venue orders (_declare); other instances' finished
        # orders there are not replayed into it.
        claims = {instrument: instance["instance_id"] for instance in self.session._instances
                  for instrument in instance["spec"]["instruments"]}
        skipped = self.session.engine.reconciliation_skipped_orders(claims)
        timeouts = session_common._node_timeouts(self.session.runner.timeouts, blueprint.venue, self.session.engine.config.mode)
        self.session._reconciliation_timeout = timeouts["reconciliation"]
        config = TradingNodeConfig(
            data_clients=blueprint.data_clients,
            exec_clients=blueprint.exec_clients,
            data_engine=LiveDataEngineConfig(graceful_shutdown_on_exception=True),
            risk_engine=LiveRiskEngineConfig(bypass=False),
            exec_engine=LiveExecEngineConfig(
                reconciliation=True,
                reconciliation_instrument_ids=[InstrumentId.from_str(value) for value in instruments] or None,
                filtered_client_order_ids=[ClientOrderId(value) for value in skipped] or None,
                reconciliation_lookback_mins=self.session.engine.reconciliation_lookback_mins(self.session.instance_ids, claims),
                inflight_check_interval_ms=2_000, inflight_check_threshold_ms=10_000,
                # Query recent orders, not only open ones: with open_only Nautilus cannot resolve
                # an order that left the open list while its events were missed.
                open_check_interval_secs=timeouts["open_check"], open_check_threshold_ms=1_000,
                open_check_open_only=False,
                # Position check: for every instrument with a cached open position, compare the
                # cache's net quantity with the venue's and net the difference with a synthetic
                # fill (missing fills are queried first). Under NETTING a platform close of a
                # position another strategy or startup reconciliation opened cannot net against
                # it (the fill lands on the platform's own position id and the reduce-only guard
                # drops it); this check is what brings the cache back to the venue (07 section 6).
                # A venue that reports no positions at all (spot wallets) would only be read as flat
                # and have every open spot position closed in the cache (EP-557), so it is not checked.
                position_check_interval_secs=session_common._position_check_interval(blueprint.venue, timeouts),
                reconciliation_startup_delay_secs=timeouts["check_startup_delay"],
                graceful_shutdown_on_exception=True,
            ),
            # The engine owns the process logging guard (D11); a log directory here would
            # make the kernel truncate the engine's log file.
            logging=LoggingConfig(log_level="INFO"),
            timeout_connection=timeouts["connection"], timeout_reconciliation=timeouts["reconciliation"],
            timeout_portfolio=timeouts["portfolio"], timeout_disconnection=timeouts["disconnection"],
            timeout_post_stop=timeouts["post_stop"],
        )
        self.session.node = TradingNode(config=config, loop=loop)
        for name, factory in blueprint.data_factories.items():
            self.session.node.add_data_client_factory(name, factory)
        for name, factory in blueprint.exec_factories.items():
            self.session.node.add_exec_client_factory(name, factory)
        self.session.node.build()
        session_common._venue(self.session).node_built(self.session)
        self._record_connects()
        self._install_signal_handlers(loop)
        trader = self.session.node.kernel.trader
        self.session.platform = platform_strategy.PlatformStrategy.for_venue(blueprint.venue, blueprint.client_order_id_prefix)
        self.session.platform.session = self.session
        trader.add_strategy(self.session.platform)
        bindings = []
        for instance in self.session._instances:
            declared = self._declare(instance)
            if declared is not None:
                self.session._declared[instance["instance_id"]] = declared
                bindings.append(declared.binding)
        self._seed_reconciliation_owners()
        self.session.gateway = IntentGateway(self.session.node.kernel, self.session.engine, bindings,
                                     lambda instance_id, active: self.session.monitoring._snapshot_problem(instance_id, "exposure", active),
                                     opening_health=self.session.startup._opening_probe())
        session_common._venue(self.session).gateway_created(self.session, self.session.gateway)
        self.session.gateway.install()
        for instance_id, declared in self.session._declared.items():
            if declared.instance["actual"] in {"stopping", "flattening"}:
                self.session.gateway.suppress_strategy(instance_id, True)
        self._gate_startup()

    def _seed_reconciliation_owners(self) -> None:
        """Hand the journal's ownership to the execution engine before reconciliation (07 section 9)."""
        strategies = {instance_id: declared.strategy.id for instance_id, declared in self.session._declared.items()}
        owners = self.session.engine.reconciliation_owners(list(strategies))
        self.session.node.kernel.exec_engine.set_reconciliation_owners(
            {ClientOrderId(value): strategies[owner] for value, owner in owners["client_order_ids"].items()},
            {VenueOrderId(value): strategies[owner] for value, owner in owners["venue_order_ids"].items()},
            {InstrumentId.from_str(value): strategies[owner] for value, owner in owners["positions"].items()},
        )

    def _record_connects(self) -> None:
        """Wrap each venue client's connect so a failed startup can say which one failed and how."""
        kernel = self.session.node.kernel
        for channel, engine in (("market data", kernel.data_engine), ("execution", kernel.exec_engine)):
            for client in engine._clients.values():
                original = getattr(client, "_connect", None)
                if original is None:
                    continue
                record = connect_diagnostics._ConnectRecord(channel, str(client.id))
                client._connect = connect_diagnostics._recording_connect(original, record)
                self.session._connects.append((client, record))

    def _install_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        handler = self.session.runner._signal_handler
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGABRT):
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        if handler is not None:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, handler)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass

    def _declare(self, instance: dict[str, Any]) -> session_common._Declared | None:
        """Declare an instance's strategy before reconciliation so it claims its orders (Q1)."""
        spec = instance["spec"]
        record = spec["record"]
        instruments = tuple(spec["instruments"])
        parameters = dict(record["strategy"]["parameters"])
        if instance["actual"] in {"starting", "running"} and "initial_capital" in parameters:
            from algorover.trading_engine.starting_capital import StartingCapitalError, read_starting_capital

            currency = str(record["venues"][0].get("base_currency") or "USDT").upper()
            try:
                assert self.session._loop is not None and self.session.blueprint is not None
                amount = self.session._loop.run_until_complete(read_starting_capital(
                    self.session.blueprint.venue, spec["mode"], self.session.blueprint.exec_clients[self.session.blueprint.venue], currency,
                ))
            except Exception as error:  # SDK errors can include signed URLs or credentials
                reason = str(error) if isinstance(error, StartingCapitalError) else "query_failed"
                evidence = error.evidence if isinstance(error, StartingCapitalError) else {}
                session_common.LOGGER.warning("starting capital read failed", extra={"params": {
                    "instance_id": instance["instance_id"], "venue": self.session.blueprint.venue if self.session.blueprint else "",
                    "currency": currency, "reason": reason, "error_type": type(error).__name__, **evidence,
                }})
                code = ("starting_capital_authentication_failed" if reason == "authentication_failed"
                        else "starting_capital_insufficient" if reason == "balance_empty"
                        else "starting_capital_read_failed")
                venue = self.session.blueprint.venue if self.session.blueprint else ""
                # The page names the account the balance was read from: a CASH run reads the spot wallet,
                # so it must not be told to move funds into a futures account (EP-505).
                account_type = run_account_type(venue, str(record["venues"][0].get("account_type") or ""))
                self.session.engine.instances.instance_failed(instance["instance_id"], code,
                                            {"venue": venue, "currency": currency, "reason": reason,
                                             **({"account_type": account_type} if account_type else {}),
                                             **evidence})
                return None
            parameters["initial_capital"] = amount
            self.session._starting_capital[instance["instance_id"]] = amount
        if netting_resume.enabled(spec) and self.session.engine.instances.resume_context(instance["instance_id"])["resumed"]:
            try:
                saved = self.session.engine.load_strategy_state(instance["instance_id"], instance["package_digest"])
                # Keep the original order-sizing capital base; this run segment's equity is still measured from
                # the balance just read.
                parameters["initial_capital"] = float(netting_resume.decode(saved, instance)["initial_capital"])
            except strategy_state.StateError as error:
                self.session.engine.instances.instance_failed(instance["instance_id"], "strategy_state_invalid", {"detail": str(error)[:300]})
                return None
        parameters["order_id_tag"] = instance["short_code"]
        if self.session.blueprint is not None and self.session.blueprint.client_order_id_prefix:
            parameters["client_order_id_prefix"] = self.session.blueprint.client_order_id_prefix
        if self.session.blueprint is not None and not hyphens_allowed_in_client_order_ids(self.session.blueprint.venue):
            # The venue's id format, whatever the record says (older records predate the rule).
            parameters["use_hyphens_in_client_order_ids"] = False
        plan = spec.get("plan")
        if plan and plan.get("oms_type"):
            # The preset's order management (as in the backtest) instead of the adapter's default
            # (Binance futures: HEDGING). Only for instances prepared with an execution plan: an
            # older instance keeps how its open position is tracked.
            parameters["oms_type"] = str(plan["oms_type"])
        parameters.pop("strategy_id", None)  # strategy_id + order_id_tag would concatenate (Q1)
        try:
            self.session.engine.prepare_strategy_modules(spec)
            strategy = StrategyFactory.create(ImportableStrategyConfig(
                strategy_path=record["strategy"]["strategy_path"], config_path=record["strategy"]["config_path"],
                config=parameters))
            self.session.node.kernel.trader.add_strategy(strategy)
        except Exception as error:  # noqa: BLE001 - strategy code decides what it raises
            session_common.LOGGER.exception("strategy could not be loaded", extra={"instance_id": instance["instance_id"]})
            self.session.engine.instances.instance_failed(instance["instance_id"], "strategy_load_failed",
                                        {"error": type(error).__name__, "detail": str(error)[:300]})
            return None
        from algorover_backtest_core.exposure_gate import exposure_guard_from_parameters

        multi_market = spec.get("multi_market") or {}
        binding = StrategyBinding(instance["instance_id"], str(strategy.id), instruments,
                                  exposure_guard_from_parameters(record["strategy"]["parameters"]),
                                  signal_instruments=frozenset(multi_market.get("signal_instruments") or ()),
                                  opening_requires_all=multi_market.get("opening_requires") == "all_markets")
        for market in record.get("markets", []):
            bar_type = str(market.get("bar_type") or "")
            interval = market_view.bar_interval_seconds(bar_type) if bar_type else None
            if interval is not None:
                self.session._bar_intervals[bar_type] = (str(market["instrument_id"]), interval)
            elif bar_type:
                session_common.LOGGER.warning("bar type has no time interval; not watched for staleness: %s", bar_type,
                               extra={"instance_id": instance["instance_id"]})
        return session_common._Declared(instance, strategy, binding, spec.get("resume", "auto"))

    def _gate_startup(self) -> None:
        """Hold strategy start until the platform has claimed and admitted (07 section 1)."""
        kernel = self.session.node.kernel
        exec_engine = kernel.exec_engine
        original_reconcile = exec_engine.reconcile_execution_state

        async def reconcile(*args: Any, **kwargs: Any) -> bool:
            self.session._reconcile_started = True
            self.session.engine.node_phase("syncing")
            return await session_common._venue(self.session).reconcile_startup(self.session, original_reconcile, args, kwargs)

        exec_engine.reconcile_execution_state = reconcile

        def gated_start() -> None:
            self.session._trader_start_requested = True

        self.session._original_trader_start = kernel.trader.start
        kernel.trader.start = gated_start
