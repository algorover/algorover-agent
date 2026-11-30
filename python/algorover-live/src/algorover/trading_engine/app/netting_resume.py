"""Quiescent keep-position checkpoint for the netting DCA/grid strategies only; other strategies' state protocol is unchanged."""
from __future__ import annotations

import base64
import hashlib
import json
from decimal import Decimal
from typing import Any

from algorover.trading_engine.node import strategy_state
from algorover.trading_engine.venue_specific import engine_venue_of
from algorover.trading_engine.store import exposures as exposures_store
from algorover.trading_engine.store import fills as fills_store
from algorover.trading_engine.store import intents as intents_store

KIND = "stateful"  # Reuses the existing table constraint; the dedicated envelope is told apart by its version/identity fields.
SLUGS = frozenset({"netting-dca-test", "netting-grid-test"})


def enabled(spec: dict[str, Any]) -> bool:
    """Only the two explicitly stateful strategies are wired in; dYdX keeps its existing resume block."""
    return (spec.get("strategy_slug") in SLUGS and spec.get("resume") == "stateful"
            and engine_venue_of(str(spec.get("venue", ""))).supports_netting_resume)


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def decode(saved: tuple[str, bytes] | None, instance: dict[str, Any]) -> dict[str, Any]:
    """Read the dedicated envelope and verify its identity; old auto/stateful state cannot pass for a verified checkpoint."""
    try:
        if saved is None or saved[0] != KIND:
            raise ValueError("verified keep checkpoint missing")
        value = json.loads(saved[1])
        if (not isinstance(value, dict) or set(value) != {"version", "instance_id", "package_digest",
                                                          "spec_sha256", "initial_capital", "state", "proof"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["proof"], dict) or value["instance_id"] != instance["instance_id"]
                or value["package_digest"] != instance["package_digest"]
                or value["spec_sha256"] != hashlib.sha256(_json(instance["spec"])).hexdigest()):
            raise ValueError("checkpoint identity changed")
        capital = Decimal(value["initial_capital"])
        if not capital.is_finite() or capital <= 0:
            raise ValueError("invalid starting capital")
        base64.b64decode(value["state"], validate=True)
        return value
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise strategy_state.StateError(f"netting checkpoint invalid: {error}") from error


def ledger(engine: Any, instance_id: str) -> str:
    """Read this instance's ledger only at the stop/resume boundary, to avoid scanning historical fills every second."""
    intents = intents_store.ledger_of_instance(engine.journal, instance_id)
    if any(row["state"] not in {"filled", "cancelled", "rejected", "expired"} for row in intents):
        raise strategy_state.StateError("orders require reconciliation")
    fills = fills_store.of_instance(engine.journal, instance_id)
    return hashlib.sha256(_json([intents, fills])).hexdigest()


def evidence(session: Any, declared: Any, snapshot: Any) -> dict[str, Any]:
    """Accept only a healthy whole-account snapshot, an exclusively owned position, and no open or in-flight orders."""
    cache = session.node.kernel.cache
    identifier = str(declared.strategy.config.instrument_id)
    if (not snapshot.healthy or snapshot.open_orders or cache.orders_open() or cache.orders_inflight()
            or any(Decimal(q) != 0 for i, q in snapshot.positions.items() if i != identifier)):
        raise strategy_state.StateError("account is not quiescent and verified")
    # An empty REST result cannot erase local unresolved intents; unresolved intents of other instances or the
    # platform on a standalone account must be verified first as well.
    if intents_store.any_open(session.engine.journal):
        raise strategy_state.StateError("account has unresolved intents")
    positions = cache.positions_open()
    if any(str(p.instrument_id) != identifier or p.strategy_id != declared.strategy.id for p in positions):
        raise strategy_state.StateError("foreign or unattributed position")
    actual = sum((Decimal(str(p.quantity)) * (1 if p.is_long else -1) for p in positions), Decimal(0))
    if len(positions) > 1 or actual != Decimal(snapshot.positions.get(identifier, "0")):
        raise strategy_state.StateError("cache and venue positions differ")
    if actual:
        exposure = exposures_store.by_instrument(session.engine.journal, identifier)
        if (not exposure or exposure["state"] != "owned"
                or exposure["instance_id"] != declared.instance["instance_id"]
                or Decimal(exposure["position_qty"]) != actual or exposure["unconfirmed_cycles"]):
            raise strategy_state.StateError("position ownership unverified")
    # The Binance wallet total excludes unrealized P&L; on other venues a changed total is also refused
    # conservatively, without guessing at funding fees or transfers.
    totals = sorted((str(row["currency"]), str(Decimal(str(row["total"])).normalize())) for row in snapshot.account)
    if not totals or any(not Decimal(total).is_finite() for _, total in totals):
        raise strategy_state.StateError("account totals missing")
    return {"instrument_id": identifier, "quantity": str(actual),
            "average_price": str(positions[0].avg_px_open) if positions else "0",
            "totals": totals, "ledger": ledger(session.engine, declared.instance["instance_id"])}


def capture(session: Any, declared: Any, snapshot: Any) -> bytes:
    """Save after a keep-position stop is confirmed; the strategy's on_save verifies that its model matches the cache."""
    proof = evidence(session, declared, snapshot)
    state = strategy_state.save_stateful(declared.strategy)
    value = {"version": 1, "instance_id": declared.instance["instance_id"],
             "package_digest": declared.instance["package_digest"],
             "spec_sha256": hashlib.sha256(_json(declared.instance["spec"])).hexdigest(),
             "initial_capital": str(declared.strategy.config.initial_capital),
             "state": base64.b64encode(state).decode(), "proof": proof}
    payload = _json(value)
    if len(payload) > strategy_state.MAX_STATE_BYTES:
        raise strategy_state.StateError("netting checkpoint too large")
    return payload


def restore(session: Any, declared: Any, snapshot: Any, saved: tuple[str, bytes] | None) -> str:
    """Re-verify the evidence before resuming; return the state digest for the strategy's read-only context."""
    try:
        value = decode(saved, declared.instance)
        # JSON turns tuples into lists, so compare the canonical bytes of both sides.
        if _json(value["proof"]) != _json(evidence(session, declared, snapshot)):
            raise strategy_state.StateError("checkpoint account or ledger changed")
        payload = base64.b64decode(value["state"], validate=True)
        raw = base64.b64decode(json.loads(payload)["netting_keep_v1"], validate=True)
        strategy_state.load_stateful(declared.strategy, payload)
        return hashlib.sha256(raw).hexdigest()
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise strategy_state.StateError(f"netting restore refused: {error}") from error
