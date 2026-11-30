"""dYdX behaviour of the node session.

``DydxNodeVenue`` is dYdX in any mode. ``DydxDemoNodeVenue`` attaches the demo account's verified session
(``demo_session.DydxDemoSession``) to the node: it owns the account reads, gates every broadcast and
takes the final checkpoint when the node stops.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from nautilus_trader.model.enums import OrderStatus

from algorover.trading_engine.venue_specific.base import NodeVenue
from algorover.trading_engine.venue_specific.dydx.engine import IDENTITY_MISMATCH
from algorover_core.trading.accounts import DEMO

LOGGER = logging.getLogger("algorover.trading_engine.node")
# Cold-start reconciliation of the demo account; the shared runner and other venues keep theirs.
DEMO_RECONCILIATION_TIMEOUT = 120.0
RECOVERY_HANDOFF = "dydx_recovery_handoff"


def _demo(session: Any) -> Any:
    return getattr(session, "_dydx_demo_session", None)


def request_pretrader_recovery_stop(session: Any, fingerprint: str, intent_id: str, updated_at: str) -> bool:
    """Ask a dYdX demo node to exit, only while its strategies have not started; does not wait and sends
    no trading command.

    The caller must first verify the read-only candidate independently; True only means the stop request
    was enqueued, not that the node exited or the lock was released.
    """
    engine = session.engine
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO:
        return False
    with engine._dydx_order_gate:
        loop, event = session._loop, session._stop_event
        blueprint = session.blueprint
        trader = getattr(getattr(session.node, "kernel", None), "trader", None)
        try:
            bound = engine.journal.query_one("SELECT value FROM meta WHERE key='venue_account_id'")
            unresolved = engine.journal.query_all(
                "SELECT intent_id, updated_at FROM intents WHERE state='unresolved' LIMIT 2")
        except Exception:
            return False
        if (engine._stopping.is_set() or engine.node is not session or session._state != "building"
                or engine.phase not in {"connecting", "syncing"} or session._recovery_trader_start_begun
                or session._recovery_stop_requested or trader is None or getattr(trader, "is_running", None) is not False
                or blueprint is None or str(getattr(blueprint, "venue", "")).upper() != "DYDX"
                or getattr(blueprint, "venue_account_id", None) != fingerprint
                or bound is None or bound.get("value") != fingerprint or not isinstance(fingerprint, str) or not fingerprint
                or not isinstance(intent_id, str) or not intent_id or not isinstance(updated_at, str) or not updated_at
                or len(unresolved) != 1 or unresolved[0] != {"intent_id": intent_id, "updated_at": updated_at}
                or loop is None or event is None or loop.is_closed()):
            return False
        session._recovery_stop_requested = True
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            session._recovery_stop_requested = False
            return False
        return True


def begin_trader_start(session: Any) -> bool:
    """Linearize with the candidate stop request under the same gate; on False the trader is not started."""
    if session.engine.config.venue.upper() != "DYDX" or session.engine.config.mode != DEMO:
        return True
    with session.engine._dydx_order_gate:
        if session._recovery_stop_requested:
            return False
        session._recovery_trader_start_begun = True
        return True


def stream_dirty(session: Any, reason: str) -> None:
    """When the private stream cannot be proven, invalidate the baseline first and synchronously forbid new risk exposure."""
    try:
        demo = getattr(session, "_dydx_demo_session", None)
        if demo is not None:
            demo.invalidate(reason)
    except Exception:
        session.engine.journal_failed()
    finally:
        if session._state == "running":
            session.engine.node_degraded("execution_disconnected", "execution_disconnected")


class DydxNodeVenue(NodeVenue):
    """dYdX in any mode."""

    # The client ID in dYdX live reports is an on-chain numeric id that never matches the platform order
    # id, so the query can only go by venue order id (EP-498). The demo account has its own identity
    # mapping and overrides this.
    queries_by_journaled_order_id = True
    unknown_report_state = "unresolved"

    def configuration_failure_code(self, code: str, parameters: Any) -> str:
        # A frozen identity mismatch must not go through account archive-and-rebind: the account's
        # positions, orders and journal must be kept.
        if code == "venue_account_mismatch" and isinstance(parameters, dict) and parameters.get("cause") == IDENTITY_MISMATCH:
            return IDENTITY_MISMATCH
        return code

    def report_state(self, report: Any, state: str) -> tuple[str, str | None]:
        # A pending cancel or an unknown status is not an explicit confirmation of a resting order.
        if report.order_status == OrderStatus.PENDING_CANCEL:
            return "unresolved", "cancel"
        if report.order_status in {OrderStatus.INITIALIZED, OrderStatus.SUBMITTED}:
            return "unresolved", None
        return state, None


class DydxDemoNodeVenue(DydxNodeVenue):
    """The dYdX demo account."""

    queries_by_journaled_order_id = False

    def node_timeouts(self, timeouts: dict[str, float]) -> dict[str, float]:
        timeouts["reconciliation"] = max(timeouts["reconciliation"], DEMO_RECONCILIATION_TIMEOUT)
        return timeouts

    def node_built(self, session: Any) -> None:
        from algorover.trading_engine.venue_specific.dydx.demo_session import DydxDemoSession

        blueprint = session.blueprint
        client = session._exec_client()
        # Only this demo client enables the execution engine's missing-order guard; it must be set before
        # connecting and before startup reconciliation.
        client.set_dydx_demo_reconciliation_guard(True)
        demo = DydxDemoSession(session.engine, blueprint.venue_account_id, client)
        session._dydx_demo_session = demo
        client.set_dydx_identity_callbacks(
            account_fingerprint=blueprint.venue_account_id, resolve_pair=demo.resolve_pair,
            confirm_baseline=demo.confirm_baseline, on_stream_dirty=lambda reason: stream_dirty(session, reason),
            record_prepared=demo.record_prepared, begin_baseline=demo.begin_baseline,
            broadcast_guard=demo.broadcast_guard, on_account_freeze=demo.freeze_account,
            on_account_change=demo.verify_account_change, on_account_thaw=demo.thaw_account,
            on_order_terminal=demo.confirm_order_terminal,
            are_order_fills_committed=demo.are_order_fills_committed,
            on_zero_fill_account=demo.verify_zero_fill_account,
            on_absent_ioc_account=demo.verify_absent_ioc,
            on_candidate_expiry=demo.verify_candidate_expiry,
            on_candidate_terminal=demo.verify_candidate_terminal,
        )

    def gateway_created(self, session: Any, gateway: Any) -> None:
        demo = _demo(session)
        if demo is not None:
            gateway._reserve_order_id = demo.reserve
            gateway._opening_allowed = demo.allows_new_order
            demo.gateway = gateway

    async def reconcile_startup(self, session: Any, reconcile: Any, args: Any, kwargs: Any) -> bool:
        try:
            # Upstream timeout_secs does not currently bound the native report queries; the host provides
            # an independent, bounded cancellation boundary.
            return await asyncio.wait_for(reconcile(*args, **kwargs), session._reconciliation_timeout)
        except TimeoutError:
            LOGGER.warning("dYdX demo startup reconciliation timed out")
            return False

    def startup_snapshot_instruments(self, session: Any) -> list[str] | None:
        return [] if _demo(session) else None

    def finalize_startup(self, session: Any) -> str | None:
        demo = _demo(session)
        if demo and not demo.finalize():
            session.engine.node_phase("syncing", "account_unavailable", {"detail": "dYdX baseline not verified"})
            return "account_unavailable"
        return None

    def trader_start_refusal(self, session: Any) -> str | None:
        return None if begin_trader_start(session) else RECOVERY_HANDOFF

    def uses_identity_context(self, session: Any) -> bool:
        return _demo(session) is not None

    def before_strategy_start(self, session: Any) -> None:
        if _demo(session) is not None:
            # As soon as the strategy processes market data again, the old quiescent snapshot is invalid;
            # if the commit fails the strategy is not started.
            with session.engine.journal.transaction() as tx:
                tx.set_meta("dydx_checkpoint_quiescent_id", "")

    def owns_account_reads(self, session: Any) -> bool:
        # The demo account is read only inside the verified session.
        return _demo(session) is not None

    async def before_kernel_stop(self, session: Any, kernel: Any) -> None:
        if _demo(session) is None or session.gateway is None or not kernel.is_running():
            return
        try:
            # Stop the strategies first, so bars without fills cannot keep changing the risk state; orders
            # from on_stop are already suppressed by the gateway.
            for declared in session._declared.values():
                if declared.strategy.is_running:
                    kernel.trader.stop_strategy(declared.strategy.id)
            await asyncio.sleep(0)
            from algorover.trading_engine.venue_specific.dydx.checkpoint import capture_checkpoint

            # Live execution events may first be enqueued via call_soon_threadsafe and only then handled by
            # the consumer. Re-verify in a bounded wait; on timeout no final snapshot is produced, and the
            # node shutdown is not hindered.
            deadline = asyncio.get_running_loop().time() + 1.0
            while not capture_checkpoint(session):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.02)
        except Exception:  # noqa: BLE001 - a checkpoint failure must not hinder the node shutdown.
            LOGGER.exception("dYdX final checkpoint could not be captured")

    def session_closed(self, session: Any) -> None:
        demo = _demo(session)
        if demo is not None:
            demo.close()


VENUE = DydxNodeVenue
VENUE_BY_MODE = {"demo": DydxDemoNodeVenue}
