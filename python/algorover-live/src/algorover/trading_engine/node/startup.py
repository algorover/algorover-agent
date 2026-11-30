"""Starting a built node: why a start failed, the leverage check, and starting the trader with the admitted strategies."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
import time
from typing import Any, Callable
from nautilus_trader.model.data import BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy
from algorover.platform.logging import public_text
from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.app import netting_resume
from algorover.trading_engine.node import connect_diagnostics
from algorover.trading_engine.node import session_common


class Startup:
    def __init__(self, session: Any) -> None:
        self.session = session

    def _connection_detail(self) -> str:
        timeout = self.session.runner.timeouts["connection"]
        return "; ".join(f"{record.channel} client {record.client_id}: {connect_diagnostics._connect_outcome(record, timeout)}"
                         for client, record in self.session._connects if not client.is_connected)

    def _connection_cause(self) -> str | None:
        """Why a client did not connect, in the credential check's words (``connection_failed``
        alone reads the same for a refused key, a missing permission and a network that never
        answered). The execution client is asked first: it is the one that signs requests."""
        from algorover.venues.credential_check import classify

        failed = [record for client, record in self.session._connects if not client.is_connected]
        silent = False
        for record in sorted(failed, key=lambda record: record.channel != "execution"):
            if record.error is None or isinstance(record.error, asyncio.CancelledError):
                silent = True  # connecting never finished or was cut off at the timeout
                continue
            code = classify(self.session.blueprint.venue, record.error).code
            if code in connect_diagnostics.CONNECTION_CAUSES:
                return code
        return "no_answer" if silent else None

    def _startup_failed(self) -> str:
        kernel = self.session.node.kernel
        parameters: dict[str, Any] = {}
        if any(connect_diagnostics._HEDGE_MODE_REFUSAL.search(str(record.error or "")) for _client, record in self.session._connects):
            # Binance refuses reduce-only orders in hedge mode at connect (17 section 6).
            reason = "position_mode_unsupported"
            phase = "connecting"
            parameters = {"venue": self.session.blueprint.venue, "required": "one_way"}
        elif not kernel.exec_engine.check_connected() or not kernel.data_engine.check_connected():
            reason = "connection_failed"
            phase = "connecting"
            parameters = {"detail": self._connection_detail()}
            cause = self._connection_cause()
            if cause is not None:
                parameters["cause"] = cause
            if self.session._via_company_proxy:
                parameters["via_company_proxy"] = True
        elif not kernel.portfolio.initialized and self.session._reconcile_started:
            reason = "reconciliation_failed"
            phase = "syncing"
        else:
            reason = "startup_incomplete"
            phase = "syncing"
        session_common.LOGGER.warning("node startup failed: %s", reason, extra={"params": parameters})
        self.session.engine.node_phase(phase, reason, parameters)
        return reason

    def _verify_leverage(self) -> None:
        from nautilus_trader.model.identifiers import Venue

        # Only what this node itself set at connect can be verified (Binance futures_leverages).
        config = (getattr(self.session.blueprint, "exec_clients", None) or {}).get(self.session.blueprint.venue)
        if not getattr(config, "futures_leverages", None):
            return
        account = self.session.node.kernel.cache.account_for_venue(Venue(self.session.blueprint.venue))
        read = getattr(account, "leverage", None)
        for instance_id, declared in list(self.session._declared.items()):
            if self.session.engine.instances.instance_actual(instance_id) not in {"starting", "running"}:
                continue  # a stopping instance is never failed by its settings
            plan = declared.instance["spec"].get("plan") or {}
            for item in plan.get("instruments", []):
                if item.get("leverage_control") != "set_and_verify" or item.get("leverage") is None:
                    continue
                actual = read(InstrumentId.from_str(item["instrument_id"])) if read is not None else None
                if actual is None or Decimal(str(actual)) != Decimal(str(item["leverage"])):
                    self.session.engine.instances.instance_failed(instance_id, "leverage_mismatch", {
                        "instrument_id": item["instrument_id"], "expected": str(item["leverage"]),
                        "actual": str(actual) if actual is not None else None})
                    break

    def _base_currency(self) -> str | None:
        for declared in self.session._declared.values():
            venues = declared.instance["spec"]["record"].get("venues") or []
            if venues and venues[0].get("base_currency"):
                return str(venues[0]["base_currency"])
        return None

    async def _start_trader(self, admitted: set[str], equity: str | None) -> None:
        trader = self.session.node.kernel.trader
        # Start actors and the platform strategy through the trader, then each instance
        # strategy on its own so one failing on_start does not stop the others.
        instance_strategies = {str(d.strategy.id) for d in self.session._declared.values()}
        held = {sid: s for sid, s in trader._strategies.items() if str(sid) in instance_strategies}
        for sid in held:
            del trader._strategies[sid]
        try:
            self.session._original_trader_start()
        finally:
            trader._strategies.update(held)
        for instance_id, declared in list(self.session._declared.items()):
            actual = self.session.engine.instances.instance_actual(instance_id)
            if actual not in {"starting", "running"} or (actual == "starting" and instance_id not in admitted):
                continue
            context = self.session.engine.instances.resume_context(instance_id)
            guarded = netting_resume.enabled(declared.instance.get("spec", {}))
            checkpoint_sha = None
            try:
                saved = self.session.engine.load_strategy_state(instance_id, declared.instance["package_digest"])
                if guarded and context["resumed"]:
                    snapshot = await self.session.snapshots._snapshot([])
                    if not snapshot.healthy:
                        self.session.engine.instances.instance_failed(instance_id, "reconciliation_failed", snapshot.problem or {})
                        continue
                    self.session.engine.reconciler.apply_snapshot(snapshot)
                    checkpoint_sha = netting_resume.restore(self.session, declared, snapshot, saved)
                elif not guarded and saved is not None and declared.resume != "none":
                    strategy_state.restore(declared.strategy, *saved)
            except strategy_state.StateError as error:
                self.session.engine.instances.instance_failed(instance_id, "strategy_state_invalid", {"detail": str(error)[:300]})
                continue
            identity_context = ({"instance_id": instance_id, "package_digest": declared.instance["package_digest"]}
                                if guarded or session_common._venue(self.session).uses_identity_context(self.session) else {})
            if checkpoint_sha is not None:
                identity_context["netting_checkpoint_sha256"] = checkpoint_sha
            strategy_state.set_context(declared.strategy, resumed=context["resumed"], segment_id=context["segment_id"],
                                       adopted_instruments=context["adopted_instruments"], **identity_context)
            try:
                if guarded:
                    # Once running, the old quiescent state is no longer valid; a crash must not reuse the
                    # checkpoint of the previous stop.
                    self.session.engine.save_strategy_state(instance_id, netting_resume.KIND, b"{}", declared.instance["package_digest"])
                session_common._venue(self.session).before_strategy_start(self.session)
                log_mark = connect_diagnostics._nautilus_log_mark(getattr(getattr(self.session, "runner", None), "log_directory", None))
                trader.start_strategy(declared.strategy.id)
            except Exception as error:  # noqa: BLE001 - strategy code decides what it raises
                session_common.LOGGER.exception("strategy failed to start", extra={"instance_id": instance_id})
                self.session.engine.instances.instance_failed(instance_id, "strategy_state_invalid" if guarded else "strategy_error",
                                            {"error": type(error).__name__, "detail": str(error)[:300]})
                continue
            if not declared.strategy.is_running:
                detail = await self._strategy_refusal(declared.strategy, log_mark)
                session_common.LOGGER.warning("strategy did not start", extra={"instance_id": instance_id, "params": detail})
                self.session.engine.instances.instance_failed(instance_id, "strategy_error", detail)
                continue
            capital = self.session._starting_capital.get(instance_id)
            self.session._started.add(instance_id)
            if self.session._monitor_log_mark is None:
                self.session._monitor_log_mark = log_mark  # a stop before the first monitor cycle still finds its reason
            self.session.engine.instances.instance_started(instance_id, segment_id=context["segment_id"],
                                         starting_equity=str(capital) if capital is not None else equity)

    async def _strategy_refusal(self, strategy: Strategy, mark: tuple[Path, int] | None,
                                when: str = "in on_start") -> dict[str, Any]:
        """Why ``strategy`` is not running: the reason it logged after ``mark``, when it stopped itself.

        A strategy that rejects its configuration in on_start usually logs an error and calls ``stop()``;
        start then returns normally. The reason exists only in the Nautilus log (EP-557). ``when`` is
        ``"while running"`` for a strategy that stopped after it started (V4.1 UP-08).
        """
        from nautilus_trader.common.component import component_state_to_str, flush_logger

        state = component_state_to_str(strategy.state).lower()
        if when == "in on_start" and state not in {"stopping", "stopped"}:
            return {"detail": "strategy did not start", "state": state}
        logger_name = getattr(getattr(strategy, "log", None), "name", None) or type(strategy).__name__
        deadline = time.monotonic() + connect_diagnostics._REFUSAL_LOG_WAIT
        reason = None
        while reason is None:
            flush_logger()
            reason = connect_diagnostics._logged_refusal(mark, logger_name)
            if reason is not None or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)
        return {"detail": public_text(f"stopped {when}: {reason}" if reason else f"stopped itself {when}"),
                "state": state}

    def _opening_probe(self) -> Callable[..., bool] | None:
        probe = session_common._venue(self.session).opening_probe(self.session)
        if probe is not None:
            return probe
        kernel = self.session.node.kernel
        data = tuple(kernel.data_engine._clients.values())
        execution = tuple(kernel.exec_engine._clients.values())
        if len(data) == len(execution) == 1 and all(callable(getattr(client, "opening_health_ok", None))
                                                   for client in (*data, *execution)):
            return self._adapter_opening_health
        return None

    def _adapter_opening_health(self, *, require_running: bool = True) -> bool:
        if self.session.node is None or (require_running and self.session._state != "running"):
            return False
        kernel = self.session.node.kernel
        data = next(iter(kernel.data_engine._clients.values()))
        execution = self.session._exec_client()
        if not (data.is_connected and execution.is_connected and data.opening_health_ok() and execution.opening_health_ok()):
            return False
        # After the adapter receives pushed data, the node still has to consume the matching quote and current bar.
        now = kernel.clock.timestamp_ns()
        for instrument in self.session.blueprint.instruments:
            quote = kernel.cache.quote_tick(InstrumentId.from_str(instrument))
            if quote is None or not -5_000_000_000 <= now - quote.ts_event <= 30_000_000_000:
                return False
        for value in self.session.blueprint.data_clients[self.session.blueprint.venue].required_bar_types:
            kind = BarType.from_str(value)
            step = int(kind.spec.timedelta.total_seconds() * 1_000_000_000)
            bar = kernel.cache.bar(kind)
            if bar is None or bar.ts_event != now - now % step:
                return False
        return True
