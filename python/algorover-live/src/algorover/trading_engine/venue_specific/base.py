"""What the account engine does when a venue needs nothing special.

The engine, the node session and the intent gateway never name a venue. Wherever one venue behaves
differently they call a hook of the classes below; a venue that differs overrides the hook in its own
module under ``venue_specific/`` and is registered in ``venue_specific/__init__.py``.

The hook objects are stateless and shared: every hook receives the engine, session or gateway it acts
on. State a venue needs on those objects is created by its ``init_*`` hook.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from typing import Any

from algorover.trading_engine.store.journal import JournalUnavailable


class EngineVenue:
    """Hooks of ``app.engine.Engine`` and ``app.operations.OperationRunner``."""

    # A failed (unhealthy) snapshot's empty reports do not replace the last trusted open-order and fill ids.
    strict_snapshots = False
    # A failed snapshot does not advance ownership, confirmation or the counting of fills.
    preserves_unhealthy_claims = False
    # A node that is still starting is left to finish even when no work needs it any more.
    keeps_idle_starting_node = False
    # The unresolved-order risk is refreshed inside the transaction that changed the intents.
    refreshes_unresolved_risk_in_transaction = False
    # Unresolved orders are also queried during a healthy cycle that still shows them open.
    widens_reconciliation_intents = True
    # The stop kinds an exhausted stop may complete on an empty account snapshot alone.
    evidence_confirmed_stops: frozenset[str] = frozenset()
    # A flat position must be reported explicitly; a missing report is not a zero position.
    explicit_flat_positions = False
    # A flatten is confirmed only once the journal's exposure itself has settled to flat.
    confirms_flatten_on_settled_exposure = False
    # The wallet currency the trading page prefers, when the venue registers one.
    preferred_account_currency: str | None = None
    # The trading page adds each position's unrealized P&L to the account rows.
    account_rows_include_position_pnl = True
    # The quiescent keep-position checkpoint of the netting strategies may be used (``app.netting_resume``).
    supports_netting_resume = True
    # Reasons a node gives for stopping that halt the engine at once instead of rebuilding the node.
    fatal_node_stop_reasons: frozenset[str] = frozenset()

    # The engine is closed before the process closes its listeners and the journal.
    closes_engine_with_resources = False
    # Every node build checks the venue account each instance was confirmed for (``blueprint_options``).
    verifies_instance_accounts = False
    # A node without declared strategies is still built with the confirmed instances' markets and leverage.
    builds_first_node_from_pending_instances = False

    def check_journal_rebinding(self) -> None:
        """Raise ``JournalUnavailable`` when this venue's journal must not be archived and rebound."""

    def begin_drain(self, engine: Any, draining: Any) -> bool:
        """Mark the engine process as draining; False when it already was."""
        if draining.is_set():
            return False
        draining.set()
        return True

    def blueprint_options(self, specs: list[dict[str, Any]]) -> dict[str, Any]:
        """Extra arguments of ``venues.node_blueprint.build_blueprint`` from the instances' specs."""
        return {}

    def init_engine(self, engine: Any) -> None:
        """Create the venue's own fields on a new engine."""

    def state_guard(self, engine: Any) -> AbstractContextManager[Any]:
        """Held around changes of the engine's in-memory risk and stop flags."""
        return nullcontext()

    def order_gate(self, engine: Any) -> AbstractContextManager[Any]:
        """Held around the decisions that let an order out or change what is known about one."""
        return nullcontext()

    def stop_background_work(self, engine: Any) -> None:
        """Called while the engine closes, before its node is stopped."""

    def background_work(self, engine: Any, *, failed: bool = False) -> bool:
        """Work the venue does while no node runs; True when the control loop must not go on this tick."""
        return False

    def node_start_blocked(self, engine: Any) -> bool:
        """Whether a new node must not be built now. Called under ``order_gate``."""
        return False

    def stop_node(self, engine: Any) -> None:
        """Stop the node and clear what it reported."""
        node, engine.node = engine.node, None
        with engine._lock:
            engine._market = None
            engine._account = None
            engine._reconciled = None
        if node is not None:
            node.stop()
        engine._clear_session_risk()

    def engine_view(self, engine: Any, view: dict[str, Any]) -> dict[str, Any]:
        """The engine state object shown outside; the venue may withdraw actions it does not support."""
        return view

    def refuse_command(self, engine: Any, name: str) -> None:
        """Raise ``ProtocolError`` for a command this venue does not support."""

    def freeze_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        """Record in a prepared spec which venue account the user confirmed."""

    def require_account_identity(self, engine: Any, spec: dict[str, Any]) -> None:
        """Raise when the credentials no longer point at the account the spec was confirmed for."""

    def bind_venue_account(self, engine: Any, venue_account_id: str, *, verified_snapshot: bool) -> bool | None:
        """Decide the venue account binding; None leaves it to the engine's general rule."""
        return None

    def fast_reconcile(self, engine: Any, now: float) -> Any:
        """A token when a reconciliation is due before the regular interval, else None."""
        return None

    def fast_reconcile_done(self, engine: Any, token: Any) -> None:
        """The cycle requested by ``fast_reconcile`` has run."""

    def resynced(self, engine: Any) -> bool:
        """Whether a healthy cycle completes the resync after a disconnect or a suspend."""
        return True

    def absence_unprovable(self, engine: Any, tx: Any, intent: dict[str, Any], snapshot: Any, now: Any) -> bool:
        """Whether an order the venue query did not find must stay unresolved whatever the cycle count."""
        return False

    def apply_snapshot(self, engine: Any, snapshot: Any) -> list[Any] | None:
        """Apply a venue snapshot the venue's own way; None runs the engine's general claim."""
        return None

    def unresolved_instruments(self, engine: Any, tx: Any) -> set[str]:
        """Instruments that keep the unresolved-order risk beyond those of unresolved intents."""
        return set()

    def confirms_expired_flatten(self, engine: Any) -> bool:
        """Whether an empty account snapshot may release a timed-out flatten now."""
        return True

    def intent_change(self, engine: Any, tx: Any, intent: dict[str, Any], state_name: str, venue_order_id: str | None,
                      pending_operation: str | None, operation_not_sent: str | None
                      ) -> tuple[str, str | None, bool]:
        """Adjust an intent update before it is applied: (state, venue order id, record a late order id)."""
        return state_name, venue_order_id, False

    def after_intent_change(self, engine: Any, tx: Any) -> None:
        """Called in the transaction that applied an order event or a query result."""

    def record_fill(self, engine: Any, fill: dict[str, Any]) -> tuple[bool, bool | None]:
        """Record a streamed fill the venue's own way: (handled, result of ``Engine.fill_recorded``)."""
        return False, None

    def backfill_fill(self, engine: Any, tx: Any, row: dict[str, Any]) -> int | None:
        """Journal one fill of a venue report the venue's own way; None runs the engine's general rule."""
        return None

    def fills_backfilled(self, engine: Any, added: int) -> None:
        """A fill backfill added ``added`` fills."""

    def commission_reports_failed(self, engine: Any) -> None:
        """Applying the commissions of a fill report raised."""

    def check_commission_report(self, trade_id: Any, commission: Any, instrument_id: Any, venue_order_id: Any) -> None:
        """Raise when a commission report lacks the identity this venue requires."""

    def commission_without_fill(self) -> None:
        """A commission report names a fill the journal does not hold."""

    def check_commission_fill(self, tx: Any, current: dict[str, Any], instrument_id: str | None,
                              venue_order_id: str | None) -> None:
        """Raise when a commission report does not belong to the journaled fill."""

    def market_query(self, engine: Any, arguments: dict[str, Any], query: Any) -> dict[str, Any]:
        """Answer ``market.get``; ``query`` is the engine's general reader."""
        return query(engine, arguments)

    def market_positions(self, engine: Any, view: dict[str, Any] | None, add: Any) -> list[dict[str, Any]] | None:
        """The positions of the trading page; None uses the node's view or the journaled exposures."""
        return None

    def market_account(self, engine: Any, snapshot: Any, read_at: Any, stale: bool, reconciled: Any
                       ) -> tuple[Any, Any, bool, Any, dict[str, Any], dict[str, Any]]:
        """Adjust what the trading page says about the account read and the reconciliation.

        Returns the four inputs, then what to add to the answer's ``account`` and to its top level."""
        return snapshot, read_at, stale, reconciled, {}, {}


class NodeVenue:
    """Hooks of ``node.node_host.NodeSession``."""

    # The venue account is bound only on the full fingerprint of this run's healthy reconciliation.
    binds_on_verified_snapshot = False
    # Reports are the only proof: the first reconciliation asks for the fills of every open intent, a
    # failed fill or fee accounting makes the cycle unhealthy, and a query without an answer is an error.
    strict_reports = False
    # A snapshot is healthy only with an explicit position report (zero or not) for every instrument.
    requires_position_report_per_instrument = False
    # An order is queried by the venue order id the journal holds, not only by the client order id.
    queries_by_journaled_order_id = False
    # What a queried order is when its report status has no mapping.
    unknown_report_state = "accepted"

    def init_session(self, session: Any) -> None:
        """Create the venue's own fields on a new node session."""

    def node_timeouts(self, timeouts: dict[str, float]) -> dict[str, float]:
        """The Nautilus timeouts of the node; ``timeouts`` is a copy the venue may extend."""
        return timeouts

    def configuration_failure_code(self, code: str, parameters: Any) -> str:
        """The reason a node ends with when its configuration could not be built."""
        return code

    def node_built(self, session: Any) -> None:
        """The Nautilus node exists; nothing is connected yet."""

    def gateway_created(self, session: Any, gateway: Any) -> None:
        """The intent gateway exists and is not installed yet."""

    async def ownership_refusal(self, session: Any) -> str | None:
        """A reason to refuse the node before it connects, or None."""
        return None

    async def reconcile_startup(self, session: Any, reconcile: Any, args: Any, kwargs: Any) -> bool:
        """Run Nautilus' startup reconciliation."""
        return await reconcile(*args, **kwargs)

    def startup_snapshot_instruments(self, session: Any) -> list[str] | None:
        """The instruments of the first snapshot when the venue reads it without racing a stop request;
        None reads the node's instruments and lets a stop request abandon the read."""
        return None

    def startup_incomplete_cause(self, session: Any) -> str | None:
        """Why the opening probe did not pass in time, when the venue can tell."""
        return None

    def finalize_startup(self, session: Any) -> str | None:
        """Called after the venue account is bound; a reason ends the startup."""
        return None

    def trader_start_refusal(self, session: Any) -> str | None:
        """Called right before the strategies start; a reason ends the session instead."""
        return None

    def uses_identity_context(self, session: Any) -> bool:
        """Whether every strategy gets its instance id and package digest in its context."""
        return False

    def before_strategy_start(self, session: Any) -> None:
        """Called before each strategy starts; raising keeps it from starting."""

    def owns_account_reads(self, session: Any) -> bool:
        """Whether the venue reads the account itself; the session's periodic read is then off."""
        return False

    def opening_probe(self, session: Any) -> Any:
        """The venue's own proof that strategies may open; None uses the adapters' ``opening_health_ok``."""
        return None

    async def before_kernel_stop(self, session: Any, kernel: Any) -> None:
        """Called while the session stops, after the strategies' own commands are suppressed."""

    def session_closed(self, session: Any) -> None:
        """The node is disposed and its loop closed."""

    async def cancel_uncached_orders(self, session: Any, instrument_ids: Any, keep: Any) -> bool:
        """Cancel orders of the instruments that never entered the Nautilus cache."""
        return True

    def open_order_reader(self, client: Any) -> Any:
        """The call that reports the account's open orders."""
        return client.generate_order_status_reports

    def commission_backfill(self, session: Any) -> Any:
        """A coroutine function ``(session, correct) -> bool`` that reads fees the fill reports lack."""
        return None

    def order_query_params(self, row: dict[str, Any] | None, instrument_id: str) -> dict[str, Any] | None:
        """Adapter parameters of a per-order query when the journal holds no venue order id."""
        return None

    def order_not_found(self, error: BaseException) -> bool:
        """Whether a failed per-order query is the venue's explicit "no such order"."""
        return False

    def report_state(self, report: Any, state: str) -> tuple[str, str | None]:
        """The intent state and the pending operation a queried order report stands for."""
        return state, None


class GatewayVenue:
    """Hooks of ``node.gateway.IntentGateway``."""

    # The reason an opening is refused with when the opening probe does not pass.
    opening_health_reason = "snapshot_unavailable"
    # Every client order id is reserved in the venue's own store before the order is forwarded.
    reserves_order_ids = False
    # A cancel from a strategy that is stopping or no longer trading is refused, even without targets.
    rejects_cancels_of_stopping_strategy = False

    def install(self, gateway: Any) -> None:
        """Called before the gateway replaces the message bus endpoints."""

    def register_batch(self, engine: Any, intents: list[dict[str, Any]]) -> str | None:
        """Journal a batch of intents in one transaction; the state of a duplicate, else None."""
        raise JournalUnavailable("this venue has no atomic intent batch")

    def blocked_details(self, order: Any, details: dict[str, Any]) -> None:
        """Add to the audit note of a strategy order the gateway refused."""

    def exec_execute(self, gateway: Any, command: Any) -> None:
        """Handle a command arriving at ``ExecEngine.execute``."""
        gateway._on_exec_execute_checked(command)

    def order_event(self, gateway: Any, name: str, event: Any, client_order_id: str) -> bool:
        """Handle an order event the venue's own way; True when nothing more is to be done."""
        return False

    def fatal_fill_error(self, name: str, event_venue: str) -> str | None:
        """A label when a failure while handling this event must stop trading, else None (it is raised)."""
        return None

    def fill_recorded(self, gateway: Any, event: Any, fill: dict[str, Any]) -> bool:
        """Called after a fill was journaled; True when the intent needs no update from the order cache."""
        return False


__all__ = ["EngineVenue", "GatewayVenue", "JournalUnavailable", "NodeVenue"]
