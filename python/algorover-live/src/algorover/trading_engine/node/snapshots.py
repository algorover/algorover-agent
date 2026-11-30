"""The reconciliation snapshot of a running node: open orders, positions, fills and the account read that proves the venue answered; and the lookup of one order."""

from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
import time
from typing import Any
import uuid
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import GenerateFillReports, GenerateOrderStatusReport, GenerateOrderStatusReports, GeneratePositionStatusReports
from nautilus_trader.execution.reports import OrderStatusReport
from nautilus_trader.model.enums import PositionSide, liquidity_side_to_str, order_side_to_str
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId, VenueOrderId
from algorover.venues.capabilities import supports_order_modification
from algorover_core.trading.states import now_iso
from algorover.trading_engine.errors import NodeUnavailable
from algorover.trading_engine.rules.reconcile import Snapshot, VenueOrder
from algorover.venues.credential_check import classify
from algorover.trading_engine.store import intents as intents_store
from algorover.trading_engine.node import market_view
from algorover.trading_engine.node import session_common


class Snapshots:
    def __init__(self, session: Any) -> None:
        self.session = session

    def _account_read(self, rows: list[dict[str, Any]]) -> None:
        """A successful account read of the running node goes to the trading page (``market.view``).

        Not before the node is ready: until then the venue account is not yet bound to this trading account."""
        if self.session._state == "running" and not session_common._venue(self.session).owns_account_reads(self.session):
            self.session.engine.account_updated(rows)

    async def _snapshot(self, instruments: list[str] | None = None) -> Snapshot:
        """One reconciliation view: reports plus a direct account read as health proof (07 section 6)."""
        client = self.session._exec_client()
        clock = self.session.node.kernel.clock
        covered = tuple(instruments if instruments is not None else self.session.blueprint.instruments)
        taken_at = now_iso()  # before any read: what the venue acknowledges from here on may be missing below
        # Health needs both a direct account read and connected execution clients: REST
        # reads can succeed while the order channel is down (07 section 4).
        healthy = self.session.node.kernel.exec_engine.check_connected()
        problems = [] if healthy else ["execution client not connected"]
        problem = None if healthy else {"step": "connection", "code": "execution_disconnected"}
        account: list[dict[str, Any]] = []
        self.session._account_tried_at = time.monotonic()
        try:
            account = await asyncio.wait_for(self.session.blueprint.account_reader(client), session_common.SNAPSHOT_TIMEOUT)
        except Exception as error:  # noqa: BLE001 - any failure means no health proof
            problem = self._read_failure("account_read", error)
            problems.append(session_common._problem_text(problem))
            healthy = False
        else:
            self._account_read(account)
        report_kind = "orders"
        try:
            read_orders = session_common._venue(self.session).open_order_reader(client)
            orders = await read_orders(GenerateOrderStatusReports(
                instrument_id=None, start=None, end=None, open_only=True, command_id=UUID4(),
                ts_init=clock.timestamp_ns()))
            report_kind = "positions"
            positions = await client.generate_position_status_reports(GeneratePositionStatusReports(
                instrument_id=None, start=None, end=None, command_id=UUID4(), ts_init=clock.timestamp_ns()))
            for order in orders:
                self._record_order_terms(order)
            report_kind = "fills"
            fill_start = clock.utc_now() - session_common.FILL_WINDOW
            if session_common._venue(self.session).strict_reports:
                # The first reconciliation covers every non-terminal intent; looking only at the default two hours
                # would lose fills made while the node was down.
                # Reuse the journal's set of terminal states so a cancelled order is not mistaken for an open one
                # and does not stretch the history window.
                pending = intents_store.created_at_of_open(self.session.engine.journal)
                for row in pending:
                    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                    fill_start = min(fill_start, created)
            fills = await client.generate_fill_reports(GenerateFillReports(
                instrument_id=None, venue_order_id=None, start=fill_start, end=None,
                command_id=UUID4(), ts_init=clock.timestamp_ns()))
        except Exception as error:  # noqa: BLE001
            problem = self._read_failure("report_query", error, report_kind=report_kind)
            self.session._health_detail = "; ".join([*problems, session_common._problem_text(problem)])
            return Snapshot((), {}, frozenset(), False, covered, (), problem, taken_at=taken_at)
        self.session._health_detail = "; ".join(problems)
        # Decided from the whole-account reports already at hand, before instrument filtering; a hedged
        # (long + short) position cannot be treated as flat because its net is zero.
        account_clear = (healthy and not any(r.order_status in session_common._OPEN_STATUSES for r in orders)
                         and all(r.quantity.as_decimal() == 0 for r in positions))
        # The venue's echo of our client order id is not always the id we sent (Gate.io keeps
        # 28 bytes of it): the journal resolves it from the venue order id when it can.
        resolve = getattr(getattr(self.session.engine, "ledger", None), "intent_client_order_id", None) or (lambda client_id, venue_id: client_id)
        open_orders = tuple(
            VenueOrder(client_order_id=resolve(str(r.client_order_id) if r.client_order_id else None,
                                               str(r.venue_order_id) if r.venue_order_id else None),
                       venue_order_id=str(r.venue_order_id) if r.venue_order_id else None,
                       instrument_id=str(r.instrument_id), side=order_side_to_str(r.order_side),
                       quantity=str(r.quantity), filled=str(r.filled_qty), reduce_only=bool(r.reduce_only),
                       status=str(r.order_status))
            for r in orders if r.order_status in session_common._OPEN_STATUSES and (not covered or str(r.instrument_id) in covered))
        signed: dict[str, str] = {}
        sides: dict[str, set[PositionSide]] = {}
        for report in positions:
            instrument = str(report.instrument_id)
            if covered and instrument not in covered:
                continue
            quantity = report.quantity.as_decimal()
            if report.position_side == PositionSide.SHORT:
                quantity = -quantity
            elif report.position_side == PositionSide.FLAT:
                quantity = Decimal(0)
            if quantity != 0:
                sides.setdefault(instrument, set()).add(report.position_side)
            signed[instrument] = str(Decimal(signed.get(instrument, "0")) + quantity)
        # A long and a short leg on one instrument is a hedge-mode account: their net says
        # nothing about what is open (long 1 + short 1 is not flat). Unhealthy until fixed.
        hedged = sorted(instrument for instrument, legs in sides.items() if len(legs) > 1)
        if hedged:
            healthy = False
            self.session._health_detail = "; ".join([*problems, "long and short legs on " + ", ".join(hedged)])
            problem = problem or {"step": "positions", "code": "position_mode_unsupported",
                                  "detail": "long and short legs on " + ", ".join(hedged)}
        # Noted when it appears, not every cycle; once fixed, a new occurrence is noted again.
        for instrument in sorted(set(hedged) - self.session._hedged):
            self.session.engine.note("reconcile.discrepancy", instrument, {"instrument_id": instrument,
                                                                   "kind": "position_mode_unsupported"})
        self.session._hedged = set(hedged)
        if session_common._venue(self.session).requires_position_report_per_instrument and set(covered) - signed.keys():
            # An empty list does not prove a flat position; every target instrument needs an explicit zero or position report.
            healthy, account_clear = False, False
            problem = {"step": "positions", "code": "position_snapshot_incomplete"}
            self.session._health_detail = "; ".join([*problems, f"{self.session.blueprint.venue} position snapshot incomplete"])
        filled = frozenset(client_id for client_id in (
            resolve(str(r.client_order_id) if r.client_order_id else None,
                    str(r.venue_order_id) if r.venue_order_id else None) for r in fills) if client_id)
        # A fill of ours the stream missed or reported under an id no intent had is journaled from the
        # venue's report, before the exposure check counts the intent's filled quantity.
        try:
            self._backfill_fills(fills)
            # Fill reports carry the userTrades fee and its asset. The stream value is only the first write.
            await self._correct_fill_commissions(fills)
        except Exception as error:
            if not session_common._venue(self.session).strict_reports:
                raise
            # Fills or fees are not fully accounted; a "healthy and flat" proof cannot be handed to the control
            # thread.
            healthy, account_clear = False, False
            problem = self._read_failure("fill_reconciliation", error)
            self.session._health_detail = session_common._problem_text(problem)
        return Snapshot(open_orders, signed, filled, healthy, covered, tuple(account), None if healthy else problem,
                        account_clear=account_clear, taken_at=taken_at)

    def _record_order_terms(self, report: OrderStatusReport, client_order_id: str | None = None) -> None:
        # On some venues the account-wide open-order list also holds summaries with only an id and a state; order terms come from complete reports.
        if isinstance(report, OrderStatusReport) and supports_order_modification(self.session.blueprint.venue):
            self.session.engine.ledger.order_terms(str(report.client_order_id) if report.client_order_id else client_order_id,
                                    str(report.venue_order_id), str(report.instrument_id),
                                    report.quantity, report.price, report.ts_last)

    def _backfill_fills(self, fills: list[Any]) -> None:
        """Backfill our own fills; on a strict venue a failure propagates upward, and no healthy snapshot proof can be given any longer."""
        backfill = getattr(getattr(self.session.engine, "ledger", None), "backfill_venue_fills", None)
        if backfill is None or not fills:
            return
        try:
            backfill([{
                "trade_id": str(r.trade_id), "venue": str(r.instrument_id.venue),
                "client_order_id": str(r.client_order_id) if r.client_order_id else None,
                "venue_order_id": str(r.venue_order_id) if r.venue_order_id else None,
                "instrument_id": str(r.instrument_id), "side": order_side_to_str(r.order_side),
                "quantity": str(r.last_qty), "price": str(r.last_px),
                "commission": str(r.commission) if r.commission is not None else None,
                # Venue fill reports do not carry the order type. The engine copies it from the matched intent.
                "order_type": None, "liquidity_side": liquidity_side_to_str(r.liquidity_side),
                "ts_event": market_view._iso_ns(r.ts_event),
            } for r in fills])
        except Exception:
            session_common.LOGGER.exception("fill backfill failed")
            if session_common._venue(self.session).strict_reports:
                self.session.engine.journal_failed()
                raise

    async def _correct_fill_commissions(self, fills: list[Any]) -> None:
        """Verify fees against the real fills; on a strict venue an identity or bookkeeping failure propagates upward."""
        correct = getattr(getattr(self.session.engine, "ledger", None), "apply_venue_fill_commissions", None)
        if correct is None:
            return
        if fills:
            try:
                correct(self.session.blueprint.venue, fills)
            except Exception:
                session_common.LOGGER.exception("fill commission correction failed")
                if session_common._venue(self.session).strict_reports:
                    raise
        backfill = session_common._venue(self.session).commission_backfill(self.session)
        if backfill is None or getattr(self.session, "_commission_history_checked", False):
            return
        try:
            completed = await backfill(self.session, correct)
        except Exception:
            session_common.LOGGER.exception("fill commission backfill failed")
            return
        if completed:
            self.session._commission_history_checked = True

    def _read_failure(self, step: str, error: BaseException, *, report_kind: str | None = None) -> dict[str, Any]:
        """A failed venue read, classified like the credential check, with a reference that
        names this one log line (the page shows it; searching the log finds the line)."""
        failure = classify(self.session.blueprint.venue, error)
        code = failure.code
        if code in {"network_unreachable", "unknown_error"} and (
            isinstance(error, TimeoutError) or type(error).__name__ in {"HttpTimeoutError", "ReadTimeout", "ConnectTimeout"}
            or "timed out" in str(error).lower()
        ):
            code = "read_timeout"
        problem = {"step": step, "stage": "running" if self.session._state == "running" else "startup",
                   "code": code, "venue_code": failure.venue_code, "detail": failure.detail,
                   "diagnostic_ref": uuid.uuid4().hex[:8], "via_company_proxy": self.session._via_company_proxy,
                   **{name: value for name, value in failure.fields().items() if name not in {"missing", "account"}}}
        if report_kind is not None:
            # Keep report_query for compatibility with existing consumers, while letting the log and the
            # snapshot name the kind of report that failed.
            problem["report_kind"] = report_kind
        session_common.LOGGER.warning("%s failed: %s", step.replace("_", " "), code,
                       extra={"params": {"venue": self.session.blueprint.venue, **problem}})
        return problem

    async def _query_order(self, client_order_id: str, instrument_id: str) -> dict[str, Any] | None:
        client = self.session._exec_client()
        venue_order_id = None
        params = None
        venue = session_common._venue(self.session)
        if venue.queries_by_journaled_order_id:
            # After a rebuild the cache may lack the old order mapping; reuse the venue order id persisted from
            # the order acknowledgement, to avoid falling back to a full-history scan.
            row = intents_store.order_identity(self.session.engine.journal, client_order_id)
            if row is not None and row["venue_order_id"]:
                venue_order_id = VenueOrderId(row["venue_order_id"])
            else:
                params = venue.order_query_params(row, instrument_id)
        try:
            report = await client.generate_order_status_report(GenerateOrderStatusReport(
                instrument_id=InstrumentId.from_str(instrument_id), client_order_id=ClientOrderId(client_order_id),
                venue_order_id=venue_order_id, command_id=UUID4(), ts_init=self.session.node.kernel.clock.timestamp_ns(),
                params=params))
        except Exception as error:
            if venue.order_not_found(error):
                return None
            raise
        if report is None:
            if venue.strict_reports:
                raise NodeUnavailable(f"{self.session.blueprint.venue} order query returned no authoritative response")
            return None
        self._record_order_terms(report, client_order_id)
        # The venue declares the state for unmapped report states (NodeVenue.unknown_report_state); an UNTRIGGERED conditional order maps to PENDING_UPDATE.
        state, pending_operation = venue.report_state(
            report, session_common._REPORT_STATES.get(report.order_status, venue.unknown_report_state))
        return {"state": state, "filled": str(report.filled_qty), "pending_operation": pending_operation,
                "venue_order_id": str(report.venue_order_id) if report.venue_order_id else None}
