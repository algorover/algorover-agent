"""Read-only dYdX testnet display; takes no part in admission, attribution or journal reconciliation."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import hashlib
import json
import logging
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from algorover.platform.paths import account_credentials_path
from algorover.trading_engine.store.journal import now_iso

LOGGER = logging.getLogger(__name__)
# The child process passes on only allowlisted categories, never the raw exception, which may contain proxy, wallet or credential data.
ERROR_CODES = frozenset({"readonly_timeout", "readonly_account_mismatch", "readonly_invalid_response",
                         "readonly_query_failed", "network_unreachable", "venue_rate_limited",
                         "venue_unavailable", "authentication_failed", "account_empty"})


def _failure(error: BaseException) -> dict[str, str]:
    """Return a safe diagnostic, for example {code: readonly_timeout, diagnostic_ref: 8-character reference}."""
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or type(error).__name__ == "HttpTimeoutError":
        code = "readonly_timeout"
    elif isinstance(error, ValueError) and str(error) == "account_mismatch":
        code = "readonly_account_mismatch"
    elif (isinstance(error, (KeyError, TypeError, ArithmeticError, json.JSONDecodeError))
          or isinstance(error, ValueError) and str(error) == "invalid_response"):
        code = "readonly_invalid_response"
    else:
        from algorover.venues.credential_check import classify
        classified = classify("DYDX", error).code
        code = classified if classified in ERROR_CODES else "readonly_query_failed"
    return {"code": code, "diagnostic_ref": uuid.uuid4().hex[:8]}


def _generation() -> tuple[int, int, int, int, int] | None:
    """Detect account or proxy configuration changes by the file generation; never reads or stores the credential contents."""
    try:
        value = account_credentials_path().stat()
        return value.st_dev, value.st_ino, value.st_mtime_ns, value.st_ctime_ns, value.st_size
    except OSError:
        return None


def _bound(engine: Any) -> str | None:
    row = engine.journal.query_one("SELECT value FROM meta WHERE key = 'venue_account_id'")
    return row["value"] if row else None


async def _fetch(bound: str | None) -> dict[str, Any]:
    # Credentials and the proxy are loaded in a separate child process, to avoid changing the trading engine's global environment variables.
    from algorover.venues.dydx.node_config import current_dydx_identity
    from algorover.venues.environment import resolve_proxy_url
    from nautilus_trader.core import nautilus_pyo3 as native

    identity = current_dydx_identity("demo")
    address, subaccount = identity["wallet_address"], identity["subaccount"]
    fingerprint = hashlib.sha256(f"{address}:{subaccount}".encode("ascii")).hexdigest()
    if bound is not None and bound != fingerprint:
        raise ValueError("account_mismatch")
    client = native.DydxHttpClient(network=native.DydxNetwork.TESTNET, proxy_url=resolve_proxy_url())
    try:
        evidence = await asyncio.wait_for(client.request_account_snapshot_evidence(address, subaccount), timeout=20)
        read_at = now_iso()
    finally:
        cancel = getattr(client, "cancel_all_requests", None)
        if callable(cancel):
            cancel()
    if evidence["address"] != address or evidence["subaccount_number"] != subaccount:
        raise ValueError("account_mismatch")
    positions = evidence["open_positions"]
    if not isinstance(positions, list) or evidence["open_position_count"] != len(positions):
        raise ValueError("invalid_response")
    rows = []
    for item in positions:
        size = Decimal(str(item["size"]))
        side = item["side"]
        # The Indexer expresses the side with a signed size; the page shows the side and a positive quantity separately.
        if (not size.is_finite() or item["status"] != "OPEN"
                or not ((side == "LONG" and size > 0) or (side == "SHORT" and size < 0))):
            raise ValueError("invalid_response")
        market = item["market"]
        if not isinstance(market, str) or not market.endswith("-USD") or not market[:-4].isalnum():
            raise ValueError("invalid_response")
        rows.append({"instrument_id": f"{market}-PERP.DYDX", "instance_id": None, "side": item["side"],
                     "quantity": str(size.copy_abs()), "avg_px_open": str(item["entry_price"]), "mark_price": None,
                     "unrealized_pnl": str(item["unrealized_pnl"]), "realized_pnl": None,
                     "currency": "USDC", "ts_opened": None})
    for field in ("equity", "free_collateral"):
        if not Decimal(str(evidence[field])).is_finite():
            raise ValueError("invalid_response")
    age = evidence["response_age_seconds"]
    if age is not None and (type(age) is not int or age < 0):
        raise ValueError("invalid_response")
    return {"fingerprint": fingerprint, "positions": rows, "age": age, "read_at": read_at,
            "indexer_height": evidence["latest_processed_block_height"],
            "account": [{"currency": "USDC", "total": str(evidence["equity"]),
                         "free": str(evidence["free_collateral"]), "margin_used": None,
                         "unrealized_pnl": None, "balance_kind": "reported", "account_scope": "account"}]}


class ReadonlyView:
    """Rate-limited background refresh; the return value is only for market.view display and is not written to the trading journal."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight = False
        self._last_attempt = 0.0
        self._data: dict[str, Any] | None = None
        self._version = None
        self._bound: str | None = None
        self._error: dict[str, str] | None = None
        self._last_success_at: str | None = None

    def get(self, engine: Any) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
        generation = _generation()
        bound = _bound(engine)
        with self._lock:
            if self._version != generation or self._bound != bound:
                self._data, self._error, self._last_attempt = None, None, 0.0
                self._last_success_at = None
                self._version, self._bound = generation, bound
            if generation is None:
                self._error = {"code": "credentials_missing"}
                return None, self._error
            # While running, the account binding in the journal must be checked, so that the account of new credentials is not misreported as the current node's account.
            if engine.node is not None and bound is None:
                self._data, self._last_success_at = None, None
                # A binding that is not complete yet is not an identity mismatch; only the actual identity comparison in _fetch can confirm a mismatch.
                self._error = {"code": "readonly_account_unbound"}
                return None, self._error
            if not self._inflight and time.monotonic() - self._last_attempt >= 15:
                self._inflight, self._last_attempt = True, time.monotonic()
                threading.Thread(target=self._refresh, args=(engine, generation, bound), daemon=True).start()
            return self._data, self._error

    def is_current(self, engine: Any, data: dict[str, Any]) -> bool:
        """Re-check the credential generation and account binding of the read-only result before overlaying it; the result is still only a momentary view."""
        try:
            generation, bound = _generation(), _bound(engine)
            with self._lock:
                is_error = data is self._error
                return bool((data is self._data or data is self._error)
                            and (generation is not None or is_error) and generation == self._version
                            and bound == self._bound and (engine.node is None or bound is not None or is_error)
                            and not engine._stopping.is_set())
        except Exception:
            return False

    def _refresh(self, engine: Any, generation: Any, bound: str | None) -> None:
        data, error = None, None
        try:
            result = subprocess.run([sys.executable, "-B", "-m", __name__, bound or "-"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                    timeout=25, check=False, encoding="utf-8")
            payload = json.loads(result.stdout)
            if not isinstance(payload, dict):
                raise ValueError("invalid_response")
            if "error" in payload:
                failure = payload["error"]
                if (not isinstance(failure, dict) or failure.get("code") not in ERROR_CODES
                        or not isinstance(failure.get("diagnostic_ref"), str)
                        or not re.fullmatch(r"[0-9a-f]{8}", failure["diagnostic_ref"])):
                    raise ValueError("invalid_response")
                error = {key: failure[key] for key in ("code", "diagnostic_ref")}
            elif getattr(result, "returncode", 0) != 0:
                raise RuntimeError("child_failed")
            elif not isinstance(payload.get("read_at"), str):
                raise ValueError("invalid_response")
            elif bound is not None and payload.get("fingerprint") != bound:
                raise ValueError("account_mismatch")
            else:
                data = payload
        except Exception as failure:
            error = _failure(failure)
        if error is not None:
            LOGGER.warning("dYdX readonly account query failed", extra={"params": error})
        with self._lock:
            try:
                if (generation == self._version == _generation() and bound == self._bound == _bound(engine)
                        and (engine.node is None or bound is not None) and not engine._stopping.is_set()):
                    if data is not None:
                        self._last_success_at = data["read_at"]
                    elif error and error["code"] == "readonly_account_mismatch":
                        self._last_success_at = None
                    # The past time is only a hint; on failure no old balance or position is kept and nothing is written to the trading ledger.
                    if error is not None and self._last_success_at is not None:
                        error = {**error, "last_success_at": self._last_success_at}
                    self._data, self._error = data, error
            except Exception:
                # When the journal is closed or unreadable, discard the result and let later requests retry.
                self._data, self._last_success_at = None, None
                self._error = _failure(RuntimeError("journal_unavailable"))
            finally:
                self._inflight = False


def _main() -> None:
    try:
        print(json.dumps(asyncio.run(_fetch(None if sys.argv[1] == "-" else sys.argv[1]))))
    except Exception as error:
        # stdout stays machine-readable; the parent process then writes the same diagnostic reference to the account log.
        print(json.dumps({"error": _failure(error)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    _main()
