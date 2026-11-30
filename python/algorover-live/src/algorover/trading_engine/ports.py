"""What venue code may touch on the engine, the node session and the intent gateway.

The hooks in ``venue_specific/`` receive these three objects. This is the whole surface they use, by member
name; ``tests/test_trading_venue_ports.py`` fails when venue code touches anything else, and when a listed
member is no longer used. Changing one of these members means reading the venue modules that use it.

The second set of each pair is used only by dYdX demo's recovery (``venue_specific/dydx/``).
"""

from __future__ import annotations

ENGINE = frozenset({
    "_account", "_aster_reconcile_generation", "_aster_reconcile_until",
    "_clear_session_risk", "_clients", "_last_reconcile", "_lock", "_market", "_reconciled", "_set_phase",
    "config", "journal", "journal_failed", "ledger", "node", "node_phase", "wake",
})
ENGINE_DYDX_DEMO = frozenset({
    "_dydx_evidence_lock", "_dydx_order_gate", "_dydx_readonly", "_dydx_recovery_journal_gate",
    "_dydx_recovery_preview", "_dydx_recovery_runtime", "_entitlements", "_journal_broken",
    "_refresh_unresolved_risk_tx", "_retiring_dydx_node", "_retiring_dydx_stop_pending", "_risk", "_stopping",
    "clock", "held", "needs_node", "node_degraded", "operations", "phase", "phase_reason", "phase_since",
    "platform_blocked",
})

SESSION = frozenset({
    "_commission_order_failures", "_commission_orders_asked", "_exec_client", "_state", "blueprint", "engine",
    "node",
})
SESSION_DYDX_DEMO = frozenset({
    "_declared", "_dydx_demo_session", "_local_ready", "_loop", "_reconciliation_timeout",
    "_recovery_stop_requested", "_recovery_trader_start_begun", "_stop_event", "allows_new_order", "client",
    "fingerprint", "gateway",
})

GATEWAY = frozenset({
    "_on_exec_execute_checked", "_strict_journal",
})
GATEWAY_DYDX_DEMO = frozenset({
    "_dequeue_guard", "_intent", "_opening_allowed", "_operation_not_sent", "_original_dequeue",
    "_pending_operation_tokens", "_platform", "_record_blocked", "_reserve_order_id", "_strategy_denial",
    "binding_for", "cache", "engine", "kernel",
})
