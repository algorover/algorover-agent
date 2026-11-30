"""Graded risk as a set of reasons (docs/architecture/design/08).

Each reason has a level and a scope (an instrument id or ``*``). The effective level of
an instrument is the highest level among its own and the ``*`` reasons. Every reason is
cleared by the condition that raised it, so a flag can never be left behind with nobody
responsible for clearing it (the old ``ExceptionProtectionGuard`` failure mode).
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Any, Iterable

# reason -> level. L1 reasons apply to a single intent and are never stored.
LEVELS: dict[str, int] = {
    "market_data_stale": 2,
    "market_data_disconnected": 2,
    "snapshot_unavailable": 2,
    "strategy_state_unavailable": 2,
    "order_unresolved": 2,
    "resync_pending": 2,
    # The strategy's entitlement no longer lets it run (redeem-code entitlement lapsed or revoked):
    # the instance may close and stop but opens nothing new (trading_engine/rules/entitlements.py).
    "entitlement_expired": 2,
    "instrument_not_trading": 3,
    "execution_disconnected": 3,
    "manual_halt": 3,
    "strategy_stopping": 3,
    "journal_unavailable": 3,
}
L1_REASONS = frozenset({"exposure_limit", "retry_of_rejected", "invalid_order"})
MODES = {0: "normal", 1: "normal", 2: "reduce_only", 3: "halted"}
# Platform intents (stop/flatten orders issued for a user command) are refused only when
# they cannot be sent or journalled (08 section 3).
PLATFORM_BLOCKING = frozenset({"execution_disconnected", "journal_unavailable"})
ALL = "*"

# Who raises and clears each reason (08 section 1.1). Session reasons are facts of the
# current node session: a new session (or none) starts without them and reports them again,
# and they are never restored from the journal. Derived reasons are recomputed from journal
# facts. Only the user's halt survives an engine restart; journal_unavailable lives in memory.
SESSION_REASONS = frozenset({"market_data_stale", "market_data_disconnected", "snapshot_unavailable", "strategy_state_unavailable",
                             "execution_disconnected", "resync_pending", "instrument_not_trading"})
DERIVED_REASONS = frozenset({"order_unresolved", "strategy_stopping", "entitlement_expired"})
USER_REASONS = frozenset({"manual_halt"})
PROCESS_REASONS = frozenset({"journal_unavailable"})
# Readiness after a healthy reconciliation proves the connection and the resync.
READY_CLEARS = frozenset({"execution_disconnected", "resync_pending"})
# L3 reasons under which the platform cancels an instance's opening orders (08 section 1.3);
# strategy_stopping is handled by the stop operation, and nothing can be cancelled while
# the execution connection is down. L2 only blocks new opening orders.
CANCEL_OPENING_REASONS = frozenset({"manual_halt", "instrument_not_trading"})


@dataclass(frozen=True)
class Reason:
    code: str
    scope: str = ALL

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "scope": self.scope}


class RiskReasons:
    """Thread-safe reason set of one instance; callers persist ``to_list()`` on change."""

    def __init__(self, reasons: Iterable[dict[str, str]] = ()) -> None:
        self._lock = Lock()
        self._reasons: set[Reason] = set()
        for item in reasons:
            self._reasons.add(Reason(item["code"], item.get("scope", ALL)))

    def add(self, code: str, scope: str = ALL) -> bool:
        if code not in LEVELS:
            raise ValueError(f"unknown risk reason {code!r}")
        reason = Reason(code, scope)
        with self._lock:
            if reason in self._reasons:
                return False
            self._reasons.add(reason)
            return True

    def clear(self, code: str, scope: str | None = None) -> bool:
        """Remove ``code`` for ``scope`` (all scopes when ``scope`` is None)."""
        with self._lock:
            matches = {r for r in self._reasons if r.code == code and (scope is None or r.scope == scope)}
            self._reasons -= matches
            return bool(matches)

    def has(self, code: str) -> bool:
        with self._lock:
            return any(reason.code == code for reason in self._reasons)

    def level(self, instrument_id: str | None = None) -> int:
        with self._lock:
            levels = [LEVELS[r.code] for r in self._reasons if r.scope == ALL or instrument_id is None or r.scope == instrument_id]
        return max(levels, default=0)

    def mode(self, instrument_id: str | None = None) -> str:
        return MODES[self.level(instrument_id)]

    def top(self, instrument_id: str | None = None) -> Reason | None:
        """The highest-level reason in effect for ``instrument_id``, or anywhere when None (deterministic)."""
        with self._lock:
            active = [r for r in self._reasons if r.scope == ALL or instrument_id is None or r.scope == instrument_id]
        if not active:
            return None
        return sorted(active, key=lambda r: (-LEVELS[r.code], r.code, r.scope))[0]

    def top_reason(self, instrument_id: str | None = None) -> str | None:
        """Code of the highest-level reason in effect for ``instrument_id`` (deterministic)."""
        reason = self.top(instrument_id)
        return reason.code if reason is not None else None

    def codes(self) -> frozenset[str]:
        with self._lock:
            return frozenset(reason.code for reason in self._reasons)

    def cancels_opening(self, instrument_id: str) -> bool:
        """Whether an L3 reason in effect for ``instrument_id`` requires cancelling opening orders."""
        with self._lock:
            return any(r.code in CANCEL_OPENING_REASONS and r.scope in {ALL, instrument_id} for r in self._reasons)

    def blocks_platform_intent(self) -> bool:
        with self._lock:
            return any(r.code in PLATFORM_BLOCKING for r in self._reasons)

    def to_list(self) -> list[dict[str, str]]:
        with self._lock:
            return [r.to_dict() for r in sorted(self._reasons, key=lambda r: (r.code, r.scope))]


def decide_strategy_intent(reasons: RiskReasons, instrument_id: str, *, reduce_only: bool,
                           is_cancel: bool, all_markets: bool = False) -> str | None:
    """Return the blocking reason code for a strategy intent, or None when allowed.

    L2 (reduce_only) allows reduce-only orders and cancels; L3 (halted) refuses every
    strategy intent including cancels (the platform performs required cancels itself).
    ``all_markets``: an opening also needs every other market of the instance below L2.
    """
    level = reasons.level(instrument_id)
    if level >= 3:
        return "opening_blocked" if not is_cancel else "strategy_halted"
    if reduce_only or is_cancel:
        return None
    if level == 2 or (all_markets and reasons.level() >= 2):
        return "opening_blocked"
    return None


def summary(reasons: RiskReasons, *, instruments: Iterable[str], all_markets: bool = False) -> dict[str, Any]:
    """``restrictions`` is what each market may do; with ``all_markets`` a market that is fine itself is
    reduce-only while any other market of the instance is restricted (the gateway's rule above)."""
    markets = set(instruments)
    applicable = RiskReasons(item for item in reasons.to_list() if item["scope"] == ALL or item["scope"] in markets)
    coupled = all_markets and applicable.level() >= 2

    def level(instrument: str) -> int:
        return max(applicable.level(instrument), 2 if coupled else 0)

    restrictions = [{"scope": instrument, "mode": MODES[level(instrument)]}
                    for instrument in sorted(markets or {ALL}) if level(instrument) >= 2]
    return {"mode": applicable.mode(), "reasons": applicable.to_list(), "restrictions": restrictions}
