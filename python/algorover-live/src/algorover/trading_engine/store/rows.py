"""The rows of the account journal, as the store returns them.

One ``TypedDict`` per table, with the column names and types of the current schema (``journal.py``); JSON
columns are already decoded. ``tests/test_trading_store_rows.py`` compares these with the schema, so a
migration that adds a column fails until the row type names it."""

from __future__ import annotations

from typing import Any, TypedDict


class CommandRow(TypedDict):
    """One accepted command and how far it got."""

    command_id: str
    name: str
    arguments_digest: str
    arguments: dict[str, Any]
    state: str
    progress: Any
    reason: str | None
    created_at: str
    updated_at: str


class IdempotencyRow(TypedDict):
    """The command an idempotency key already produced."""

    name: str
    idempotency_key: str
    command_id: str
    expires_at: str


class PreparedRow(TypedDict):
    """A prepared deployment waiting to be started."""

    prepared_ref: str
    mode: str
    spec: dict[str, Any]
    risk_digest: str
    expires_at: str
    consumed_by: str | None
    strategy_entitlement: Any


class InstanceRow(TypedDict):
    """One strategy instance: what the user wants and what it is doing."""

    instance_id: str
    short_code: str
    mode: str
    strategy_slug: str
    strategy_version: str
    package_digest: str
    spec: dict[str, Any]
    desired: str
    stop_policy: str | None
    actual: str
    actual_reason: str | None
    actual_parameters: dict[str, Any]
    risk_mode: str
    risk_reasons: list[dict[str, Any]]
    failure_count: int
    last_failure_at: str | None
    created_at: str
    updated_at: str
    deleted_at: str | None


class SegmentRow(TypedDict):
    """One continuous run of an instance."""

    segment_id: str
    instance_id: str
    started_at: str
    ended_at: str | None
    end_reason: str | None
    starting_equity: str | None


class IntentRow(TypedDict):
    """One order the engine intends, from creation to its terminal state."""

    intent_id: str
    instance_id: str | None
    command_id: str | None
    client_order_id: str
    venue_order_id: str | None
    instrument_id: str
    side: str
    order_type: str
    quantity: str
    price: str | None
    reduce_only: int
    origin: str
    state: str
    filled_quantity: str
    absent_cycles: int
    last_query_at: str | None
    created_at: str
    updated_at: str
    reconciled_filled: str
    absence_first_at: str | None
    absence_last_at: str | None
    time_in_force: str | None
    post_only: int | None


class ExposureRow(TypedDict):
    """What the account holds on one instrument and which instance owns it."""

    instrument_id: str
    state: str
    instance_id: str | None
    position_qty: str
    open_orders: int
    unconfirmed_cycles: int
    detail: dict[str, Any]
    updated_at: str


class FillRow(TypedDict):
    """One fill reported by the venue."""

    trade_id: str
    venue: str
    client_order_id: str | None
    instance_id: str | None
    instrument_id: str
    side: str
    quantity: str
    price: str
    commission: str | None
    ts_event: str
    order_type: str | None
    liquidity_side: str | None


class ClosedPositionRow(TypedDict):
    """The realized P&L of one closed position."""

    position_id: str
    ts_closed: str
    instance_id: str | None
    instrument_id: str
    realized_pnl: str
    currency: str
    closing_trade_id: str | None
    multiplier: str | None
    inverse: int | None
    precision: int | None


class OperationRow(TypedDict):
    """One platform operation (stop, flatten, risk cancel) with its step and attempts."""

    operation_id: str
    kind: str
    instance_id: str | None
    instrument_id: str | None
    command_id: str | None
    state: str
    step: str
    attempts: int
    checks: int
    next_attempt_at: str | None
    wait_reason: str | None
    last_error: str | None
    created_at: str
    updated_at: str


# Table name of each row type (the schema test reads this).
TABLES: dict[str, type] = {
    "commands": CommandRow,
    "idempotency": IdempotencyRow,
    "prepared": PreparedRow,
    "instances": InstanceRow,
    "instance_segments": SegmentRow,
    "intents": IntentRow,
    "exposures": ExposureRow,
    "fills": FillRow,
    "closed_positions": ClosedPositionRow,
    "operations": OperationRow,
}
