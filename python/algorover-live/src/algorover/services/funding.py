"""``market.funding.opportunities``: single-venue spot/perpetual funding opportunities for chat.

The Server owns the data and every calculation (``/api/v1/funding-opportunities``); this
service only asks for a filtered, bounded slice and renames the fields. It never raises for
a failed read: when the data cannot be fetched the answer says so (``available`` false with a
reason), so the chat tool can tell the user the data is unavailable instead of failing.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any
from algorover.marketplace_client import catalog as marketplace_client_catalog
from algorover.marketplace_client import transport as marketplace_client_transport

LOGGER = logging.getLogger("algorover.services.funding")

DEFAULT_LIMIT = 10
MAX_LIMIT = 30
EXCHANGES = ("binance", "okx", "gate", "bitget", "bybit")
# Why the data is missing; the operation contract lists the same values.
REASONS = ("network_unreachable", "rate_limited", "service_unavailable", "request_rejected",
           "response_invalid", "unexpected_failure")


class FundingService:
    def opportunities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        retrieved_at = int(time.time() * 1000)
        try:
            payload = marketplace_client_catalog.funding_opportunities(
                sort=arguments.get("sort", "currentAnnualized"), order=arguments.get("order", "desc"),
                limit=arguments.get("limit", DEFAULT_LIMIT), asset=_asset(arguments.get("asset")),
                exchange=arguments.get("exchange"), direction=arguments.get("direction"),
                min_open_interest_usd=arguments.get("min_open_interest_usd"))
            return _available(payload, retrieved_at)
        except marketplace_client_transport.MarketplaceRequestError as error:
            reason, retryable = _request_failure(error)
            LOGGER.warning("funding opportunities are unavailable (%s, HTTP %s, %s)", reason, error.status, error.code,
                           extra={"event": "funding.opportunities.unavailable", "code": reason})
            return _unavailable(reason, retryable, retrieved_at, retry_after=error.retry_after)
        except (RuntimeError, ValueError, TypeError, KeyError) as error:
            # A body that is not the published shape: never pass half-read numbers to the model.
            LOGGER.warning("funding opportunities response is invalid: %s", f"{type(error).__name__}: {error}"[:300],
                           extra={"event": "funding.opportunities.unavailable", "code": "response_invalid"})
            return _unavailable("response_invalid", True, retrieved_at)
        except Exception:  # noqa: BLE001 - this read must answer "unavailable", never fail the chat tool
            LOGGER.exception("funding opportunities failed unexpectedly",
                             extra={"event": "funding.opportunities.unavailable", "code": "unexpected_failure"})
            return _unavailable("unexpected_failure", True, retrieved_at)


def _asset(value: object) -> str | None:
    """``btc`` and `` BTC `` mean BTC; the Server matches the base asset exactly."""
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def _request_failure(error: Any) -> tuple[str, bool]:
    if error.status is None:
        return "network_unreachable", True
    if error.status == 429 or error.code == "RATE_LIMITED":
        return "rate_limited", True
    if error.status >= 500:
        # Includes the Server's own answer when every source is older than five minutes.
        return "service_unavailable", True
    # A Server that does not know this request (for example one deployed before the filters).
    return "request_rejected", False


def _unavailable(reason: str, retryable: bool, retrieved_at: int, *, retry_after: int | None = None) -> dict[str, Any]:
    return {"available": False, "reason": reason, "retryable": retryable, "retry_after_seconds": retry_after,
            "retrieved_at": retrieved_at, "calculated_at": None, "updated_at": None, "stale": None,
            "total": 0, "matched_total": 0, "items": []}


def _available(payload: dict[str, Any], retrieved_at: int) -> dict[str, Any]:
    if payload.get("schemaVersion") != "1":
        raise ValueError("unsupported funding schema version")
    rows = payload["items"]
    if not isinstance(rows, list) or len(rows) > MAX_LIMIT or type(payload["stale"]) is not bool:
        raise ValueError("funding response shape is invalid")
    items = [_item(row) for row in rows]
    matched = _integer(payload["matchedTotal"])
    if matched < len(items):
        raise ValueError("funding response counts are inconsistent")
    return {"available": True, "reason": None, "retryable": False, "retry_after_seconds": None,
            "retrieved_at": retrieved_at, "calculated_at": _integer(payload["calculatedAt"]),
            "updated_at": _integer(payload["updatedAt"]), "stale": payload["stale"],
            "total": len(items), "matched_total": matched, "items": items}


def _item(row: object) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("funding item is not an object")
    direction, quote = row["direction"], row["quote"]
    if row["exchange"] not in EXCHANGES or direction not in {"forward", "reverse"} or quote not in {"USDT", "USDC"}:
        raise ValueError("funding item identity is invalid")
    trend = row["trend"]
    if not isinstance(trend, list) or len(trend) != 7:
        raise ValueError("funding trend is invalid")
    rate = _text(row["fundingRate"])
    if not math.isfinite(float(rate)):
        raise ValueError("funding rate is invalid")
    return {
        "exchange": row["exchange"], "symbol": _text(row["symbol"]), "spot_symbol": _text(row["spotSymbol"]),
        "base": _text(row["base"]), "quote": quote, "spot_quote": _text(row["spotQuote"]), "direction": direction,
        "funding_rate": rate, "interval_hours": _number(row["intervalHours"]),
        "next_funding_at": _integer(row["nextFundingAt"]), "current_annualized": _number(row["currentAnnualized"]),
        "spread": _optional_number(row["spread"]), "open_interest_usd": _optional_number(row["openInterestUsd"]),
        "seven_day_annualized": _optional_number(row["sevenDayAnnualized"]),
        "trend": [{"start_at": _integer(point["startAt"]), "end_at": _integer(point["endAt"]),
                   "rate": _optional_number(point["rate"])} for point in trend],
        "history_as_of": None if row["historyAsOf"] is None else _integer(row["historyAsOf"]),
        "history_pending": _boolean(row["historyPending"]), "funding_at": _integer(row["fundingAt"]),
        "spot_at": _integer(row["spotAt"]), "perp_at": _integer(row["perpAt"]),
        "oi_at": None if row["oiAt"] is None else _integer(row["oiAt"]),
    }


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ValueError("funding text field is invalid")
    return value


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("funding flag is invalid")
    return value


def _number(value: object) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("funding number is invalid")
    return value


def _optional_number(value: object) -> float | int | None:
    return None if value is None else _number(value)


def _integer(value: object) -> int:
    """A millisecond timestamp or a count; the Server may write a whole number as a float."""
    number = _number(value)
    if number < 0 or number != int(number):
        raise ValueError("funding integer is invalid")
    return int(number)
