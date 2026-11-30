"""Read-only abnormal-order preview for dYdX demo accounts; restores neither the ledger nor trading permission."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any
from uuid import UUID, uuid5

from algorover.trading_engine.venue_specific.dydx.demo_session import _prepared_amounts_match
from algorover.trading_engine.venue_specific.dydx.client_ids import acquire_evidence_lease
from algorover.trading_engine.venue_specific.dydx.recovery_guard import recovery_journal_access
from algorover.trading_engine.venue_specific.dydx.recovery_evidence import compare_journal_fills
from algorover_core.trading.accounts import DEMO

_NAMESPACE = UUID("0f9da948-a6fb-4c45-9edc-4685c3f3317d")
_MAX_FILL_ROWS = 26_000
_STANDARD_REPORT_PAGE = 1_000


def _local_snapshot(engine: Any) -> dict[str, Any] | None:
    """Read the same snapshot read-only; with several unresolved or account-verification-pending orders, their individual attribution is not inferred for now."""
    return _local_snapshot_state(engine)[1]


def _local_snapshot_state(engine: Any, *, require_pending: bool = False) -> tuple[int, dict[str, Any] | None]:
    """Return the candidate count from the same read-only transaction; the production gate handles only an existing backfill verification-pending marker."""
    if engine.config.venue.upper() != "DYDX" or engine.config.mode != DEMO:
        return 0, None
    with engine.journal.reading() as db:
        db.execute("BEGIN")
        try:
            # An ordinary unresolved order is handled by the node's existing reconciliation chain; it cannot be inferred to have historical fills.
            pending = db.execute("SELECT 1 FROM meta WHERE key LIKE 'dydx_recovery_pending:%' LIMIT 2").fetchall() if require_pending else []
            if require_pending and len(pending) != 1:
                # Several markers, orphaned records included, must not be sampled or let through as a single order either.
                return len(pending), None
            # An order whose local fill backfill is done but whose account is still pending must also be re-sampled and verified after a restart.
            rows = db.execute("SELECT * FROM intents i WHERE i.state = 'unresolved' OR "
                              "(i.state IN ('cancelled', 'filled') AND EXISTS (SELECT 1 FROM meta m "
                              "WHERE m.key = 'dydx_recovery_pending:' || i.intent_id)) LIMIT 2").fetchall()
            if len(rows) != 1:
                # An orphaned or corrupted pending marker must block the start as well.
                return max(len(rows), 1 if require_pending and pending else 0), None
            intent = dict(rows[0])
            if require_pending and db.execute(
                "SELECT 1 FROM meta WHERE key = ?", (f"dydx_recovery_pending:{intent['intent_id']}",)
            ).fetchone() is None:
                return 1, None
            instance_row = db.execute("SELECT * FROM instances WHERE instance_id = ?", (intent["instance_id"],)).fetchone()
            exposure_row = db.execute("SELECT * FROM exposures WHERE instrument_id = ?", (intent["instrument_id"],)).fetchone()
            keys = ("venue_account_id", f"dydx_client_id:{intent['intent_id']}",
                    f"dydx_prepared:{intent['intent_id']}")
            values = {row[0]: row[1] for row in db.execute(
                "SELECT key, value FROM meta WHERE key IN (?, ?, ?)", keys)}
            fills = [dict(row) for row in db.execute(
                "SELECT * FROM fills WHERE venue = 'DYDX' AND client_order_id = ? ORDER BY trade_id LIMIT 26001",
                (intent["client_order_id"],))]
            if len(fills) > _MAX_FILL_ROWS:
                return 1, None
            return 1, {"intent": intent, "fingerprint": values.get(keys[0]),
                    "mapping": json.loads(values[keys[1]]), "prepared": json.loads(values[keys[2]]),
                    "fills": fills, "instance": dict(instance_row) if instance_row else None,
                    "exposure": dict(exposure_row) if exposure_row else None}
        finally:
            db.execute("ROLLBACK")


def _positive(value: Any) -> Decimal:
    raw = str(value)
    if len(raw) > 256:
        raise ValueError("invalid_amount")
    result = Decimal(raw)
    if not result.is_finite() or result <= 0 or not -256 <= result.adjusted() <= 256:
        raise ValueError("invalid_amount")
    return result


def _position_evidence(position: dict[str, Any]) -> dict[str, Any]:
    """Keep the real cost and lifecycle; None means unknown when upstream does not provide them."""
    if not isinstance(position, dict):
        raise ValueError("invalid_position")
    price, height = position.get("entry_price"), position.get("created_at_height")
    return {**{key: position[key] for key in ("market", "status", "side", "size")},
            "net_funding": position.get("net_funding"), "entry_price": price, "created_at_height": height}


def _compare_position_evidence(rounds: list[dict[str, Any]], fingerprint: str) -> str:
    """Independently compare position side, quantity, cost and lifecycle; proves neither funding nor recovery permission."""
    try:
        if not isinstance(rounds, list) or len(rounds) != 3 or not isinstance(fingerprint, str) or not fingerprint:
            return "unknown"
        signatures = []
        previous_height = previous_checked = None
        for round_ in rounds:
            height = round_["indexer_height"]
            positions = round_["positions"]
            address, subaccount = round_["address"], round_["subaccount_number"]
            checked, age = round_["checked_at_ns"], round_["age"]
            if (type(height) is not int or height <= 0 or not isinstance(positions, list)
                    or type(checked) is not int or checked <= 0 or type(age) is not int or not 0 <= age <= 5
                    or (previous_height is not None and height <= previous_height)
                    or (previous_checked is not None and checked - previous_checked < 60_000_000_000)
                    or not isinstance(address, str) or not address or type(subaccount) is not int or not 0 <= subaccount <= 127
                    or hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest() != fingerprint):
                return "unknown"
            previous_height, previous_checked = height, checked
            seen, signature = set(), []
            for position in positions:
                item = _position_evidence(position)
                market, side, status = item["market"], item["side"], item["status"]
                if (not isinstance(market, str) or not market or market in seen or status != "OPEN"
                        or side not in {"LONG", "SHORT"} or not isinstance(item["size"], str) or len(item["size"]) > 256
                        or not isinstance(item["entry_price"], str) or type(item["created_at_height"]) is not int
                        or item["created_at_height"] <= 0
                        or item["created_at_height"] > height):
                    return "unknown"
                size = Decimal(item["size"])
                if (not size.is_finite() or size == 0 or not -256 <= size.adjusted() <= 256 or (side == "LONG" and size < 0)
                        or (side == "SHORT" and size > 0)):
                    return "unknown"
                seen.add(market)
                signature.append((market, side, size, _positive(item["entry_price"]), item["created_at_height"]))
            signatures.append(sorted(signature))
        return "matched" if signatures[0] == signatures[1] == signatures[2] else "mismatch"
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return "unknown"


def _valid_commission(value: Any) -> bool:
    """The fee is in the settlement currency; a negative value is allowed and means a venue rebate."""
    if not isinstance(value, str):
        return False
    parts = value.split()
    return len(parts) == 2 and parts[1] == "USDC" and Decimal(parts[0]).is_finite()


def _same_commission(left: Any, right: Any) -> bool:
    """Compare amount and currency, allowing the venue response and the report to format decimal places differently."""
    return (_valid_commission(left) and _valid_commission(right)
            and Decimal(left.split()[0]) == Decimal(right.split()[0]))


def _preview(local: dict[str, Any], rounds: list[dict[str, Any]], *, allow_cancelled: bool = False,
             allow_missing_journal: bool = False) -> dict[str, Any]:
    """Check the independent REST evidence; the return value is always explicitly non-executable and cannot serve as grounds for resuming the strategy."""
    result: dict[str, Any] = {"matched": False, "executable": False,
                              "reason": "只读成交比较不能证明缺失记录已归账，也无法确认资金费水位及账户变化归因，无法自动恢复"}
    try:
        intent, mapping, prepared = local["intent"], local["mapping"], local["prepared"]
        details = prepared["details"]
        address, subaccount = details["account_address"], details["subaccount_number"]
        fingerprint = hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest()
        if (fingerprint != local["fingerprint"] or prepared["fingerprint"] != fingerprint
                or prepared["intent_id"] != intent["intent_id"] or prepared["local_id"] != intent["client_order_id"]
                or mapping != {"intent_id": intent["intent_id"], "local_id": intent["client_order_id"],
                               "fingerprint": fingerprint, "numeric_id": details["client_order_id"],
                               "metadata": details["client_metadata"]}
                or intent["state"] not in ({"unresolved", "cancelled", "filled"} if allow_cancelled else {"unresolved"})
                or intent["order_type"] != "MARKET"
                or any(type(details[key]) is not int or not 0 <= details[key] <= 0xFFFFFFFF
                       for key in ("subaccount_number", "client_order_id", "client_metadata", "clob_pair_id"))
                or details["instrument_id"] != intent["instrument_id"]
                or details["side"] != {"BUY": 1, "SELL": 2}.get(intent["side"])
                or type(details["reduce_only"]) is not bool or details["reduce_only"] != bool(intent["reduce_only"])
                or not _prepared_amounts_match(details)
                or _positive(details["size"]) != _positive(intent["quantity"])
                or details["order_flags"] != 0 or type(details["submission_block_height"]) is not int
                or details["submission_block_height"] <= 0
                or details["good_til_block"] != details["submission_block_height"] + 40):
            return result
        if len(rounds) != 3:
            return result
        first, _, third = rounds
        if (any(type(round_["checked_at_ns"]) is not int for round_ in rounds)
                or any(right["checked_at_ns"] - left["checked_at_ns"] < 60_000_000_000
                       for left, right in zip(rounds, rounds[1:]))):
            return result
        for report in rounds:
            if (report["address"] != address or report["subaccount_number"] != subaccount
                    or type(report["indexer_height"]) is not int or report["indexer_height"] <= 0
                    or report["age"] is not None and (type(report["age"]) is not int or not 0 <= report["age"] <= 5)
                    or not isinstance(report["orders"], list) or len(report["orders"]) >= 1000
                    or not isinstance(report["fills"], list) or len(report["fills"]) > _MAX_FILL_ROWS
                    or not isinstance(report["fill_ids"], list) or len(report["fill_ids"]) > _MAX_FILL_ROWS
                    or any(not isinstance(value, str) or not value for value in report["fill_ids"])
                    or len(set(report["fill_ids"])) != len(report["fill_ids"])
                    or {fill["trade_id"] for fill in report["fills"]} != set(report["fill_ids"])
                    or len(report["fills"]) != len(report["fill_ids"])
                    or not isinstance(report["report_ids"], list)
                    or len(set(report["report_ids"])) != len(report["report_ids"])
                    or len(report["report_ids"]) != min(_STANDARD_REPORT_PAGE, len(report["fill_ids"]))
                    or not set(report["report_ids"]).issubset(report["fill_ids"])):
                return result
        if any(right["indexer_height"] <= left["indexer_height"] for left, right in zip(rounds, rounds[1:])):
            return result
        # Three matching rounds are only a read-only observation; they do not mean an atomic cross-endpoint snapshot or that the fills are final.
        for key in ("orders", "fills", "fill_ids", "report_ids"):
            if any(first[key] != round_[key] for round_ in rounds[1:]):
                return result
        orders = third["orders"]
        candidates = [order for order in orders if order["numeric_id"] == details["client_order_id"]
                      and order["client_metadata"] == details["client_metadata"]
                      and order["good_til_block"] == details["good_til_block"]]
        if len(candidates) != 1:
            return result
        order = candidates[0]
        venue_id = order["venue_order_id"]
        if (not isinstance(venue_id, str) or not venue_id or sum(o["venue_order_id"] == venue_id for o in orders) != 1
                or intent["venue_order_id"] not in (None, "", venue_id)
                or order["subaccount_number"] != subaccount
                or any(type(order[key]) is not int or not 0 <= order[key] <= 0xFFFFFFFF
                       for key in ("subaccount_number", "numeric_id", "client_metadata", "clob_pair_id"))
                or order["subaccount_id"] != str(uuid5(_NAMESPACE, f"{address}-{subaccount}"))
                or f"{order['market']}-PERP.DYDX" != intent["instrument_id"] or order["side"] != intent["side"]
                # IOC terminal states: cancelled after a partial fill (CANCELED) or fully filled (FILLED, the cumulative total must equal the order quantity).
                or order["order_type"] not in {"MARKET", "LIMIT"} or order["status"] not in {"CANCELED", "FILLED"}
                or (order["status"] == "FILLED" and _positive(order["total_filled"]) != _positive(order["size"]))
                or order["clob_pair_id"] != details["clob_pair_id"] or order["order_flags"] != 0
                or order["time_in_force"] != "IOC" or order["post_only"] is not False
                or type(order["reduce_only"]) is not bool or order["reduce_only"] != details["reduce_only"]
                or type(order["created_at_height"]) is not int or type(order["updated_at_height"]) is not int
                or not details["submission_block_height"] <= order["created_at_height"] <= details["good_til_block"]
                or order["updated_at_height"] < order["created_at_height"]
                or any(round_["indexer_height"] < order["updated_at_height"] for round_ in rounds)
                or any(round_["indexer_height"] <= details["good_til_block"] for round_ in rounds)
                or _positive(order["size"]) != _positive(details["size"])
                or _positive(order["price"]) != _positive(details["price"])):
            return result
        selected = [fill for fill in third["fills"] if fill["venue_order_id"] == venue_id]
        # The target fills must also be present in the standard report page; other raw rows in the history set serve only the completeness check.
        report_ids = set(third["report_ids"])
        if not selected or any(fill["trade_id"] not in report_ids for fill in selected):
            return result
        if any(fill["instrument_id"] != intent["instrument_id"] or fill["side"] != intent["side"]
                               or type(fill["ts_event_ns"]) is not int or not 0 < fill["ts_event_ns"] <= first["checked_at_ns"]
                               or type(fill["created_at_height"]) is not int
                               or not order["created_at_height"] <= fill["created_at_height"] <= details["good_til_block"]
                               or type(fill["subaccount_number"]) is not int or fill["subaccount_number"] != subaccount
                               or type(fill["client_metadata"]) is not int or fill["client_metadata"] != details["client_metadata"]
                               or fill["liquidity_side"] not in {"MAKER", "TAKER"}
                               or fill["fill_type"] not in {"MARKET", "LIMIT"}
                               or any(fill[key] is not None and (not isinstance(fill[key], str)
                                      or not Decimal(fill[key]).is_finite())
                                      for key in ("builder_fee", "order_router_fee"))
                               or not _valid_commission(fill["commission"])
                               or _positive(fill["quantity"]) <= 0 or _positive(fill["price"]) <= 0
                               or (intent["side"] == "BUY" and _positive(fill["price"]) > _positive(order["price"]))
                               or (intent["side"] == "SELL" and _positive(fill["price"]) < _positive(order["price"]))
                               for fill in selected):
            return result
        with localcontext() as context:
            # Verifying the total filled quantity must not use the default 28-digit precision, or a tiny tail could be rounded away.
            context.prec = 1024
            total = sum((_positive(fill["quantity"]) for fill in selected), Decimal(0))
        if total != _positive(order["total_filled"]) or total > _positive(order["size"]):
            return result
        # Fills already recorded locally must also be found among this round's real venue fills; conflicts cannot be ignored.
        comparison = compare_journal_fills(local["fills"], selected, local_id=intent["client_order_id"], venue_id=venue_id,
                                           instance_id=intent["instance_id"], instrument_id=intent["instrument_id"], side=intent["side"])
        if comparison is None:
            return result
        local_total = comparison["local_total"]
        recorded = Decimal(str(intent["filled_quantity"]))
        accounted = Decimal(str(intent["reconciled_filled"]))
        if (not recorded.is_finite() or not accounted.is_finite()
                or (recorded < local_total if allow_missing_journal else recorded != local_total)
                or not 0 <= accounted <= recorded or recorded > total):
            return result
        result.update(matched=True, quantity=str(total), instrument_id=intent["instrument_id"], order_status=order["status"],
                      indexer_height=third["indexer_height"], trade_count=len(selected),
                      observed_at=datetime.fromtimestamp(third["checked_at_ns"] / 1e9, timezone.utc).isoformat())
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation, OverflowError, UnicodeError):
        pass
    return result


async def _capture_round(client: Any, address: str, subaccount: int, *, include_funding: bool = False,
                         fill_only: bool = False) -> dict[str, Any]:
    """Capture the complete fills; funding is fetched only when an account-evidence caller asks for it explicitly, and is unknown by default."""
    from nautilus_trader.core import nautilus_pyo3 as native
    from nautilus_trader.execution.reports import FillReport
    from nautilus_trader.model.functions import liquidity_side_to_str, order_side_to_str
    orders = await client.request_all_order_identities(address, subaccount)
    ids = await client.request_all_fill_ids(address, subaccount)
    # The raw response keeps the block height that the reports lack; the independent ID list ensures a parse failure cannot pass as absence.
    raw_fills = await client.request_all_fill_evidence(address, subaccount)
    reports = await client.request_fill_reports(address=address, subaccount_number=subaccount,
                account_id=native.AccountId("DYDX-001"))
    if (not isinstance(raw_fills, list) or len(raw_fills) > _MAX_FILL_ROWS or not isinstance(ids, list)
            or len(ids) > _MAX_FILL_ROWS or len(set(ids)) != len(ids)):
        raise ValueError("invalid_fill_collection")
    by_id = {fill["trade_id"]: fill for fill in raw_fills}
    # The standard report endpoint currently returns only one page; the complete set is checked through two
    # paginated paths, the raw fields and the independent IDs. Every visible standard report is still compared
    # field by field; a skipped parse or less than a full page cannot pass as a complete sample.
    if (len(by_id) != len(raw_fills) or set(by_id) != set(ids)
            or len(reports) != min(_STANDARD_REPORT_PAGE, len(ids))):
        raise ValueError("incomplete_fill_collection")
    seen: set[str] = set()
    for raw_report in reports:
        fill = FillReport.from_pyo3(raw_report)
        trade_id = str(fill.trade_id)
        raw = by_id.get(trade_id)
        if (trade_id in seen or raw is None or raw["venue_order_id"] != str(fill.venue_order_id)
                or raw["instrument_id"] != str(fill.instrument_id)
                or raw["side"] != order_side_to_str(fill.order_side)
                or raw["liquidity_side"] != liquidity_side_to_str(fill.liquidity_side)
                or Decimal(str(raw["quantity"])) != Decimal(str(fill.last_qty))
                or Decimal(str(raw["price"])) != Decimal(str(fill.last_px))
                or not _same_commission(raw["commission"], str(fill.commission)) or raw["ts_event_ns"] != fill.ts_event
                or type(raw["created_at_height"]) is not int or raw["created_at_height"] <= 0
                or type(raw["subaccount_number"]) is not int or raw["subaccount_number"] != subaccount):
            raise ValueError("fill_reports_conflict")
        seen.add(trade_id)
    if fill_only and include_funding:
        raise ValueError("fill_only_cannot_include_account_evidence")
    identity_reader = getattr(client, "request_account_identity_evidence", None) if fill_only else None
    if callable(identity_reader):
        # The new native reads only the real identity/height from the same testnet account response and parses no other positions or assets.
        account = await identity_reader(address, subaccount)
    else:
        # The old native continues only when the existing full account snapshot is available; a parse failure stays pending.
        account = await client.request_account_snapshot_evidence(address, subaccount)
    if (not isinstance(account, dict) or account.get("address") != address
            or type(account.get("subaccount_number")) is not int or account["subaccount_number"] != subaccount
            or type(account.get("latest_processed_block_height")) is not int
            or account["latest_processed_block_height"] <= 0
            or (account.get("response_age_seconds") is not None
                and (type(account["response_age_seconds"]) is not int or account["response_age_seconds"] < 0))):
        raise ValueError("invalid_account_identity")
    # The fill backfill does not need the funding pages; unknown must not pass as an empty history or a verified account.
    funding = await client.request_funding_payments_evidence(address, subaccount) if include_funding else None
    positions = assets = None
    try:
        if (isinstance(account.get("open_positions"), list) and type(account.get("open_position_count")) is int
                and account["open_position_count"] == len(account["open_positions"])):
            positions = sorted((_position_evidence(p) for p in account["open_positions"]), key=lambda p: p["market"])
        if isinstance(account.get("asset_positions"), list):
            assets = sorted(({key: p[key] for key in ("asset_id", "symbol", "side", "size")}
                             for p in account["asset_positions"]), key=lambda p: p["asset_id"])
    except (KeyError, TypeError, ValueError):
        # A fault in non-fill fields affects only the independent account/position proof; it is not treated as flat or as zero funding.
        positions = assets = None
    return {"address": account["address"], "subaccount_number": account["subaccount_number"],
            "indexer_height": account["latest_processed_block_height"], "age": account["response_age_seconds"],
            "checked_at_ns": time.time_ns(), "equity": account.get("equity"),
            "free_collateral": account.get("free_collateral"), "funding": funding,
            "positions": positions, "assets": assets,
            "orders": sorted(orders, key=lambda o: json.dumps(o, sort_keys=True)),
            "fills": sorted(raw_fills, key=lambda f: f["trade_id"]), "fill_ids": sorted(ids),
            "report_ids": sorted(seen)}


async def _fetch(address: str, subaccount: int) -> list[dict[str, Any]]:
    """Fixed testnet, three rounds of public HTTP queries; never loads or passes signing credentials."""
    from nautilus_trader.core import nautilus_pyo3 as native
    from algorover.venues.environment import resolve_proxy_url

    client = native.DydxHttpClient(network=native.DydxNetwork.TESTNET, proxy_url=resolve_proxy_url())
    await asyncio.wait_for(client.fetch_and_cache_instruments(), timeout=30)

    rounds = []
    for index in range(3):
        rounds.append(await asyncio.wait_for(_capture_round(client, address, subaccount, fill_only=True), timeout=30))
        if index < 2:
            await asyncio.sleep(60)
    return rounds


class RecoveryPreview:
    """Per-account rate-limited background preview; its data lives only in memory and is discarded once the journal snapshot changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight = False
        self._last_attempt = float("-inf")
        self._delay = 300.0
        self._result: dict[str, Any] | None = None
        self._local: dict[str, Any] | None = None
        # The internal candidate only starts an independent re-check; it never means the fills are booked or trading is allowed.
        self._candidate: dict[str, Any] | None = None
        self._candidate_at = 0.0
        self._position_status = "unknown"
        self._position_at = 0.0

    def get(self, engine: Any) -> dict[str, Any] | None:
        return self._poll(engine)[0]

    def poll_candidate(self, engine: Any) -> str | None:
        """Refresh the preview and take the internal candidate from the same journal snapshot, without changing the shape of the public result."""
        return self._poll(engine)[1]

    def _poll(self, engine: Any) -> tuple[dict[str, Any] | None, str | None]:
        try:
            with recovery_journal_access(engine):
                local = _local_snapshot(engine)
        except Exception:
            local = None
        with self._lock:
            if local != self._local:
                self._local, self._result, self._last_attempt = deepcopy(local), None, float("-inf")
                self._candidate = None
                self._position_status = "unknown"
                self._position_at = 0.0
                self._delay = 300.0
            if local is not None and not self._inflight and time.monotonic() - self._last_attempt >= self._delay:
                self._inflight, self._last_attempt = True, time.monotonic()
                try:
                    threading.Thread(target=self._refresh, args=(engine, local), daemon=True).start()
                except RuntimeError:
                    # When thread resources run out, keep the read-only failure state; the page query must neither raise nor hang forever.
                    self._inflight = False
                    self._delay = min(self._delay * 2, 900.0)
                    self._result = {"matched": False, "executable": False, "reason": "只读证据获取失败，无法自动恢复"}
            candidate = self._candidate
            fingerprint = None
            if (candidate is not None and candidate == local and
                    0 <= time.monotonic() - self._candidate_at <= 300):
                fingerprint = candidate["fingerprint"]
            return deepcopy(self._result), fingerprint

    def has_candidate(self) -> bool:
        """Check memory only, so the control loop notices promptly that the background preview has finished."""
        with self._lock:
            return self._candidate is not None and 0 <= time.monotonic() - self._candidate_at <= 300

    def consume_candidate(self, fingerprint: str) -> bool:
        """Consume the in-memory signal exactly once; the recoverer must re-read the journal and gather its own evidence."""
        with self._lock:
            if (self._candidate is None or self._candidate != self._local
                    or self._candidate.get("fingerprint") != fingerprint
                    or not 0 <= time.monotonic() - self._candidate_at <= 300):
                return False
            self._candidate = None
            return True

    def position_evidence_status(self, engine: Any) -> str:
        """For internal read-only diagnostics only; unknown both when the ledger has changed and when nothing was sampled."""
        try:
            with recovery_journal_access(engine):
                local = _local_snapshot(engine)
        except Exception:
            return "unknown"
        with self._lock:
            return (self._position_status if local is not None and local == self._local
                    and 0 <= time.monotonic() - self._position_at <= 300 else "unknown")

    def _refresh(self, engine: Any, local: dict[str, Any]) -> None:
        result = None
        candidate = None
        position_status = "unknown"
        # Shares the sampling gate with this engine's historical booking task; a running preview must finish before recovery can start.
        evidence_lock = getattr(engine, "_dydx_evidence_lock", None)
        acquired = evidence_lock is not None and evidence_lock.acquire(blocking=False)
        lease = None
        try:
            if not acquired:
                raise ValueError("dYdX evidence sampling busy")
            # The parent process holds the system-level sampling lock until the preview child process exits; mutually exclusive with other Runtimes.
            lease = acquire_evidence_lease(local["fingerprint"])
            details = local["prepared"]["details"]
            address, subaccount = details["account_address"], details["subaccount_number"]
            from algorover.venues.dydx.profile import _valid_dydx_address
            if (not _valid_dydx_address(address) or type(subaccount) is not int or not 0 <= subaccount <= 127
                    or hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest() != local["fingerprint"]):
                raise ValueError("invalid_account")
            # The child process must not drop an unrecognized proxy configuration and silently connect directly; it uses the same selection rule as the recovery sources.
            from algorover.trading_engine.venue_specific.dydx.recovery_coordinator import _strict_recovery_proxy
            _strict_recovery_proxy()
            # The child process inherits only runtime and proxy variables, never venue API keys or signing private keys.
            allowed = ("PATH", "PYTHONPATH", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "NO_PROXY", "no_proxy",
                       "ALGOROVER_PROXY_MODE", "ALGOROVER_PROXY_URL", "ALGOROVER_SYSTEM_PROXY_URL",
                       "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
            child_env = {key: os.environ[key] for key in allowed if key in os.environ}
            # The child process inherits the sampling fd, so the cross-process lock is not released early even if the parent exits abnormally.
            child = subprocess.run([sys.executable, "-B", "-m", __name__], env=child_env,
                                   input=json.dumps({"address": address, "subaccount": subaccount}),
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, timeout=250, check=True, pass_fds=(lease.fileno(),))
            rounds = json.loads(child.stdout)
            result = _preview(local, rounds)
            position_status = _compare_position_evidence(rounds, local["fingerprint"])
            # An old order that has a cumulative quantity but missed recording its individual fills can also be a read-only re-check candidate.
            if _preview(local, rounds, allow_missing_journal=True).get("matched"):
                instance = local.get("instance")
                try:
                    spec = json.loads(instance["spec"]) if instance and isinstance(instance.get("spec"), str) else None
                except (ValueError, TypeError):
                    spec = None
                details = local["prepared"]["details"]
                order = next(row for row in rounds[-1]["orders"]
                             if row["numeric_id"] == details["client_order_id"]
                             and row["client_metadata"] == details["client_metadata"]
                             and row["good_til_block"] == details["good_til_block"])
                remote_ids = {row["trade_id"] for row in rounds[-1]["fills"]
                              if row["venue_order_id"] == order["venue_order_id"]}
                local_ids = {row["trade_id"] for row in local["fills"]}
                if (remote_ids - local_ids and instance and instance.get("mode") == DEMO and instance.get("deleted_at") is None
                        and isinstance(spec, dict) and local["intent"]["instrument_id"] in spec.get("instruments", [])):
                    candidate = deepcopy(local)
            with recovery_journal_access(engine):
                if _local_snapshot(engine) != local:
                    result = None
                    candidate = None
                    position_status = "unknown"
        except Exception:
            result = {"matched": False, "executable": False, "reason": "只读证据获取失败，无法自动恢复"}
        finally:
            if lease is not None:
                lease.close()
            if acquired:
                evidence_lock.release()
        with self._lock:
            if self._local == local and not engine._stopping.is_set():
                self._result = result
                self._candidate = candidate
                self._candidate_at = time.monotonic() if candidate is not None else 0.0
                self._position_status = position_status
                self._position_at = time.monotonic() if position_status != "unknown" else 0.0
                # The three sampling rounds alone take at least two minutes; the rate limit counts from the end of sampling.
                self._last_attempt = time.monotonic()
                self._delay = 900.0 if result and result.get("matched") else min(self._delay * 2, 900.0)
            self._inflight = False


def _main() -> None:
    try:
        from algorover.venues.dydx.profile import _valid_dydx_address
        request = json.loads(sys.stdin.read(512))
        address, subaccount = request["address"], request["subaccount"]
        if not _valid_dydx_address(address) or type(subaccount) is not int or not 0 <= subaccount <= 127:
            raise ValueError("invalid_account")
        print(json.dumps(asyncio.run(asyncio.wait_for(_fetch(address, subaccount), timeout=240))))
    except Exception:
        # The exception may contain the proxy URL; it must not be output to the parent process log.
        raise SystemExit(1) from None


if __name__ == "__main__":
    _main()
