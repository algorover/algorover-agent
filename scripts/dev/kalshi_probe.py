#!/usr/bin/env python3
"""Probe Kalshi perpetual-futures (margin) API behaviour before writing the adapter.

Every answer the adapter depends on is measured here against the real venue first, so
the adapter is written from evidence and later checked with recorded responses:

``public``   unauthenticated REST: market specs on live and demo, the demo ticker rule,
             orderbook, candle depth / paging / gaps / close time, trades paging, funding.
``private``  signed REST on the DEMO host only: auth, balance, risk, fees, the order
             lifecycle (lookup by order id and client order id, amend, decrease, cancel),
             reduce-only rules, a 1-contract IOC round trip and the venue's error codes.
``ws``       the DEMO margin websocket (auth is required even for market data): message
             shapes and sequence numbers for orderbook, ticker, trades, fills and orders.
``reads``    signed REST on the DEMO host only, for the execution client: how soon reads see a write,
             account reads while a position is open, list filters and paging, IOC partial fills,
             reduce-only capping, and websocket keep-alive, reconnect and snapshot recovery.

Credentials come from a YAML file the user provides (``--accounts``; section ``test``, entry
``kalshi`` with ``apiKey`` = key id and ``apiSecretFile`` = path to the Ed25519 PKCS#8 PEM).
Nothing secret is printed or written; ``--out`` receives the raw responses (no request headers).
Orders are only ever sent to the demo host.

    python scripts/dev/kalshi_probe.py public --out /tmp/kalshi-probe
    python scripts/dev/kalshi_probe.py private --accounts /path/account.yaml --out /tmp/kalshi-probe
    python scripts/dev/kalshi_probe.py reads --accounts /path/account.yaml --out /tmp/kalshi-probe
    python scripts/dev/kalshi_probe.py ws --accounts /path/account.yaml --out /tmp/kalshi-probe
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import uuid

HOSTS = {"live": "https://external-api.kalshi.com", "demo": "https://external-api.demo.kalshi.co"}
WS_DEMO = "wss://external-api-margin-ws.demo.kalshi.co/trade-api/ws/v2/margin"
API = "/trade-api/v2"
PROBE_BASE = "BTC"
# The PKCS#8 wrapper of a raw Ed25519 seed (RFC 8410): this prefix then the 32-byte seed.
ED25519_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")


class Recorder:
    """Writes each raw response to ``--out`` and keeps the per-item conclusions."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.out.mkdir(parents=True, exist_ok=True)
        self.count = 0
        self.findings: dict[str, Any] = {}

    def save(self, name: str, payload: Any) -> None:
        self.count += 1
        path = self.out / f"{self.count:03d}_{name}.json"
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    def finding(self, item: str, key: str, value: Any) -> None:
        self.findings.setdefault(item, {})[key] = value
        print(f"  [{item}] {key}: {json.dumps(value, default=str)[:240]}", flush=True)


class Signer:
    """Ed25519 request signing; prefers the Nautilus native signer the adapter will use."""

    def __init__(self, key_id: str, pem_path: Path) -> None:
        self.key_id = key_id
        self.seed = _ed25519_seed(pem_path.read_text(encoding="utf-8"))
        try:
            from nautilus_trader.core import nautilus_pyo3

            self.backend = "nautilus_pyo3"
            self._sign = lambda text: nautilus_pyo3.ed25519_signature(self.seed, text)
        except ImportError:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

            key = Ed25519PrivateKey.from_private_bytes(self.seed)
            self.backend = "cryptography"
            self._sign = lambda text: base64.b64encode(key.sign(text.encode())).decode()

    def headers(self, method: str, path: str) -> dict[str, str]:
        timestamp = str(int(time.time() * 1000))
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
            "KALSHI-ACCESS-SIGNATURE": self._sign(timestamp + method + path),
        }


def _ed25519_seed(pem: str) -> bytes:
    body = "".join(line for line in pem.strip().splitlines() if not line.startswith("-----"))
    der = base64.b64decode(body)
    if len(der) != 48 or not der.startswith(ED25519_PKCS8_PREFIX):
        raise ValueError("not an Ed25519 PKCS#8 private key (an RSA key needs RSA-PSS, which this probe does not use)")
    return der[len(ED25519_PKCS8_PREFIX):]


def call(rec: Recorder, name: str, env: str, method: str, path: str, query: dict[str, Any] | None = None,
         body: dict[str, Any] | None = None, signer: Signer | None = None) -> tuple[int, Any, dict[str, str]]:
    """One REST call; returns (status, parsed body, selected response headers). Never raises on HTTP errors."""
    if method != "GET" and env != "demo":
        raise RuntimeError("probe writes are demo-only")
    full_path = f"{API}{path}"
    url = HOSTS[env] + full_path + (f"?{urlencode(query)}" if query else "")
    headers = {"Accept": "application/json", "User-Agent": "algorover-kalshi-probe/1"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if signer is not None:
        headers.update(signer.headers(method, full_path))   # the pre-sign path excludes the query string
    request = Request(url, method=method, headers=headers,
                      data=json.dumps(body).encode() if body is not None else None)
    started = time.monotonic()
    try:
        with urlopen(request, timeout=30) as response:
            status, raw, response_headers = response.status, response.read(), dict(response.headers)
    except HTTPError as error:
        status, raw, response_headers = error.code, error.read(), dict(error.headers or {})
    elapsed_ms = round((time.monotonic() - started) * 1000)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw.decode(errors="replace")[:2000]
    kept = {k: v for k, v in response_headers.items() if k.lower().startswith(("x-ratelimit", "retry-after", "content-type"))}
    rec.save(name, {"request": {"env": env, "method": method, "path": path, "query": query, "body": body},
                    "status": status, "elapsed_ms": elapsed_ms, "headers": kept, "body": parsed})
    return status, parsed, kept


# ----------------------------------------------------------------------------------------------- public


def probe_public(rec: Recorder) -> None:
    print("P1 markets", flush=True)
    markets: dict[str, list[dict[str, Any]]] = {}
    for env in ("live", "demo"):
        status, body, _ = call(rec, f"p1_markets_{env}", env, "GET", "/margin/markets", {"limit": 1000})
        markets[env] = (body or {}).get("markets", []) if status == 200 else []
        rec.finding("P1", f"{env}_cursor", (body or {}).get("cursor"))
        crypto = [m for m in markets[env] if m.get("asset_class") == "Crypto"]
        rec.finding("P1", f"{env}_crypto", sorted((m["ticker"], m["status"]) for m in crypto))
        rec.finding("P1", f"{env}_fractional_any", any(m.get("fractional_trading_enabled") for m in crypto))
        rec.finding("P1", f"{env}_tick_sizes", sorted({m["tick_size"] for m in crypto}))
        rec.finding("P1", f"{env}_crypto_schedules", sorted({json.dumps(m.get("schedule"), sort_keys=True)[:120] for m in crypto})[:5])
    live = {m["ticker"]: m for m in markets["live"] if m.get("asset_class") == "Crypto"}
    demo = {m["ticker"]: m for m in markets["demo"] if m.get("asset_class") == "Crypto"}
    rec.finding("P1", "demo_not_live_plus_1", sorted(t for t in demo if not (t.endswith("1") and t[:-1] in live)))
    rec.finding("P1", "live_without_demo", sorted(t for t in live if f"{t}1" not in demo))
    rec.finding("P1", "spec_mismatch_live_vs_demo", sorted(
        t for t in live if f"{t}1" in demo and any(
            live[t][k] != demo[f"{t}1"][k] for k in ("contract_size", "tick_size", "underlying_multiplier"))))
    rec.finding("P1", "ticker_shape_ok", all(t.startswith("KX") and t.endswith("PERP") for t in live))
    rec.finding("P1", "title_vs_ticker", sorted((t, live[t]["title"]) for t in live)[:25])

    ticker = f"KX{PROBE_BASE}PERP"
    print("P2 market detail, orderbook, risk parameters, exchange status", flush=True)
    status, body, _ = call(rec, "p2_market_btc", "live", "GET", f"/margin/markets/{ticker}")
    rec.finding("P2", "market_detail_keys", sorted((body or {}).get("market", body or {}).keys()) if status == 200 else status)
    status, body, _ = call(rec, "p2_orderbook_btc", "live", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 5})
    rec.finding("P2", "orderbook", body if status == 200 else status)
    for name, path in (("risk_parameters", "/margin/risk_parameters"), ("exchange_status", "/margin/exchange/status")):
        status, body, _ = call(rec, f"p2_{name}", "live", "GET", path)
        rec.finding("P2", name, status if status != 200 else json.dumps(body)[:400])

    print("P3 candles", flush=True)
    now = int(time.time())
    for interval in (1440, 60, 1):
        span = interval * 60 * 4999
        status, body, _ = call(rec, f"p3_candles_{interval}_max", "live", "GET", f"/margin/markets/{ticker}/candlesticks",
                               {"start_ts": now - span, "end_ts": now, "period_interval": interval})
        candles = (body or {}).get("candlesticks", []) if status == 200 else []
        ends = [c["end_period_ts"] for c in candles]
        rec.finding("P3", f"{interval}m_window_4999", {
            "status": status, "count": len(candles),
            "first_end": _iso(ends[0]) if ends else None, "last_end": _iso(ends[-1]) if ends else None,
            "aligned": all(e % (interval * 60) == 0 for e in ends) if interval < 1440 else sorted({e % 86400 for e in ends})[:3],
            "last_end_after_now": bool(ends and ends[-1] > now),
            "gaps": sum(1 for a, b in zip(ends, ends[1:]) if b - a != interval * 60),
            "null_close": sum(1 for c in candles if (c.get("price") or {}).get("close") is None),
        })
        status, body, _ = call(rec, f"p3_candles_{interval}_over", "live", "GET", f"/margin/markets/{ticker}/candlesticks",
                               {"start_ts": now - interval * 60 * 5001, "end_ts": now, "period_interval": interval})
        rec.finding("P3", f"{interval}m_window_5001", {"status": status, "error": (body or {}).get("error") if status != 200 else None})
    # A thin market shows whether minutes without trades are absent or carry null prices.
    thin = min((m for m in markets["live"] if m.get("asset_class") == "Crypto" and m["status"] == "active"),
               key=lambda m: Decimal(m["volume_24h"]), default=None)
    if thin:
        status, body, _ = call(rec, "p3_candles_thin_1m", "live", "GET", f"/margin/markets/{thin['ticker']}/candlesticks",
                               {"start_ts": now - 86400, "end_ts": now, "period_interval": 1})
        candles = (body or {}).get("candlesticks", []) if status == 200 else []
        rec.finding("P3", "thin_market_1m_day", {
            "ticker": thin["ticker"], "count": len(candles), "expected": 1440,
            "null_close": sum(1 for c in candles if (c.get("price") or {}).get("close") is None),
            "sample_null": next((c for c in candles if (c.get("price") or {}).get("close") is None), None)})
    status, body, _ = call(rec, "p3_candles_include_latest", "live", "GET", f"/margin/markets/{ticker}/candlesticks",
                           {"start_ts": now - 3600, "end_ts": now, "period_interval": 60, "include_latest_before_start": "true"})
    rec.finding("P3", "include_latest_before_start_first", ((body or {}).get("candlesticks") or [None])[0])

    print("P4 trades paging", flush=True)
    status, body, _ = call(rec, "p4_trades_page1", "live", "GET", "/margin/trades", {"ticker": ticker, "limit": 100})
    trades = (body or {}).get("trades", []) if status == 200 else []
    rec.finding("P4", "page1", {"status": status, "count": len(trades), "keys": sorted(trades[0]) if trades else None,
                                "cursor": bool((body or {}).get("cursor")), "first": trades[0] if trades else None})
    if (body or {}).get("cursor"):
        status, body2, _ = call(rec, "p4_trades_page2", "live", "GET", "/margin/trades",
                                {"ticker": ticker, "limit": 100, "cursor": body["cursor"]})
        page2 = (body2 or {}).get("trades", [])
        rec.finding("P4", "page2_older", {"count": len(page2), "overlap": len({json.dumps(t, sort_keys=True) for t in trades}
                                                                                 & {json.dumps(t, sort_keys=True) for t in page2})})
    status, body, _ = call(rec, "p4_trades_window", "live", "GET", "/margin/trades",
                           {"ticker": ticker, "limit": 5, "min_ts": now - 7200, "max_ts": now - 3600})
    rec.finding("P4", "time_filter", {"status": status, "count": len((body or {}).get("trades", []))})

    print("P5 funding", flush=True)
    for name, path, query in (("historical", "/margin/funding_rates/historical", {"ticker": ticker, "limit": 10}),
                              ("estimate", "/margin/funding_rates/estimate", {"ticker": ticker}),
                              ("premium_index", "/margin/funding_rates/premium_index", {"ticker": ticker})):
        status, body, _ = call(rec, f"p5_funding_{name}", "live", "GET", path, query)
        rec.finding("P5", name, status if status != 200 else json.dumps(body)[:400])


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------------------------- private


def probe_private(rec: Recorder, signer: Signer) -> None:
    ticker = f"KX{PROBE_BASE}PERP1"
    print(f"Q0 auth (signer: {signer.backend})", flush=True)
    status, body, _ = call(rec, "q0_enabled", "demo", "GET", "/margin/enabled", signer=signer)
    rec.finding("Q0", "enabled", {"status": status, "body": body})
    if status != 200:
        return
    status, body, _ = call(rec, "q0_query_signed_without_query", "demo", "GET", "/margin/orders", {"limit": 1}, signer=signer)
    rec.finding("Q0", "query_string_excluded_from_signature", status)

    print("Q1 account", flush=True)
    for name, path, query in (("balance", "/margin/balance", {"compute_available_balance": "true"}),
                              ("risk", "/margin/risk", None), ("positions", "/margin/positions", None),
                              ("fee_tiers", "/margin/fee_tiers", None), ("fee_tier_rates", "/margin/fee_tier_rates", None),
                              ("limits", "/account/limits/perps", None), ("endpoint_costs", "/account/endpoint_costs", None),
                              ("subaccounts", "/portfolio/margin/subaccounts", None),
                              ("event_contract_balance", "/portfolio/balance", None)):
        status, body, _ = call(rec, f"q1_{name}", "demo", "GET", path, query, signer=signer)
        rec.finding("Q1", name, status if status != 200 else json.dumps(body)[:500])

    status, book, _ = call(rec, "q2_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, ask = _best(book)
    rec.finding("Q2", "best_bid_ask", (str(bid), str(ask)))
    if bid is None or ask is None:
        rec.finding("Q2", "skipped", "demo book has no two-sided quote")
        return
    far = (bid * Decimal("0.85")).quantize(Decimal("0.0001"))   # inside the 80% band, far from filling

    print("Q2 order lifecycle", flush=True)
    client_id = f"probe-{uuid.uuid4().hex[:12]}"
    order = _order(ticker, client_id, "bid", far, "good_till_canceled")
    status, body, _ = call(rec, "q2_create", "demo", "POST", "/margin/orders", body=order, signer=signer)
    rec.finding("Q2", "create", {"status": status, "body": body})
    order_id = _order_id(body)
    if order_id:
        for name, path, query in (("get_by_id", f"/margin/orders/{order_id}", None),
                                  ("list_by_client_id", "/margin/orders", {"client_order_id": client_id}),
                                  ("list_resting", "/margin/orders", {"ticker": ticker, "status": "resting"})):
            status, body, _ = call(rec, f"q2_{name}", "demo", "GET", path, query, signer=signer)
            rec.finding("Q2", name, {"status": status, "body": json.dumps(body)[:400]})
        amended = (far - Decimal("0.0010")).quantize(Decimal("0.0001"))
        status, body, _ = call(rec, "q2_amend", "demo", "POST", f"/margin/orders/{order_id}/amend",
                               body={"ticker": ticker, "side": "bid", "price": str(amended), "count": "2",
                                     "client_order_id": client_id, "updated_client_order_id": f"{client_id}-a"}, signer=signer)
        rec.finding("Q2", "amend", {"status": status, "body": json.dumps(body)[:400]})
        order_id = _order_id(body) or order_id
        status, body, _ = call(rec, "q2_decrease", "demo", "POST", f"/margin/orders/{order_id}/decrease",
                               body={"reduce_by": "1"}, signer=signer)
        rec.finding("Q2", "decrease", {"status": status, "body": json.dumps(body)[:400]})
        status, body, _ = call(rec, "q2_cancel", "demo", "DELETE", f"/margin/orders/{order_id}", signer=signer)
        rec.finding("Q2", "cancel", {"status": status, "body": json.dumps(body)[:400]})
        status, body, _ = call(rec, "q2_get_after_cancel", "demo", "GET", f"/margin/orders/{order_id}", signer=signer)
        rec.finding("Q2", "get_after_cancel", {"status": status, "body": json.dumps(body)[:400]})
    status, body, _ = call(rec, "q2_get_unknown_id", "demo", "GET", f"/margin/orders/{uuid.uuid4()}", signer=signer)
    rec.finding("Q2", "get_unknown_id", {"status": status, "body": body})
    status, body, _ = call(rec, "q2_list_unknown_client_id", "demo", "GET", "/margin/orders",
                           {"client_order_id": "probe-never-existed"}, signer=signer)
    rec.finding("Q2", "list_unknown_client_id", {"status": status, "body": body})

    print("Q3 reduce-only", flush=True)
    for tif in ("good_till_canceled", "immediate_or_cancel"):
        status, body, _ = call(rec, f"q3_reduce_only_{tif}", "demo", "POST", "/margin/orders",
                               body=_order(ticker, f"probe-{uuid.uuid4().hex[:12]}", "ask", ask, tif, reduce_only=True),
                               signer=signer)
        rec.finding("Q3", f"reduce_only_{tif}_no_position", {"status": status, "body": body})

    print("Q4 one-contract IOC round trip", flush=True)
    open_id = f"probe-{uuid.uuid4().hex[:12]}"
    status, body, _ = call(rec, "q4_open_ioc", "demo", "POST", "/margin/orders",
                           body=_order(ticker, open_id, "bid", (ask * Decimal("1.02")).quantize(Decimal("0.0001")),
                                       "immediate_or_cancel"), signer=signer)
    rec.finding("Q4", "open_ioc", {"status": status, "body": body})
    time.sleep(1)
    status, body, _ = call(rec, "q4_positions", "demo", "GET", "/margin/positions", {"ticker": ticker}, signer=signer)
    rec.finding("Q4", "position_after_open", json.dumps(body)[:500])
    status, book, _ = call(rec, "q4_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, _ask = _best(book)
    status, body, _ = call(rec, "q4_close_ioc_reduce", "demo", "POST", "/margin/orders",
                           body=_order(ticker, f"probe-{uuid.uuid4().hex[:12]}", "ask",
                                       ((bid or ask) * Decimal("0.98")).quantize(Decimal("0.0001")),
                                       "immediate_or_cancel", reduce_only=True), signer=signer)
    rec.finding("Q4", "close_ioc_reduce_only", {"status": status, "body": body})
    time.sleep(1)
    status, body, _ = call(rec, "q4_fills", "demo", "GET", "/margin/fills", {"ticker": ticker, "limit": 5}, signer=signer)
    rec.finding("Q4", "fills", json.dumps(body)[:800])
    status, body, _ = call(rec, "q4_positions_after", "demo", "GET", "/margin/positions", {"ticker": ticker}, signer=signer)
    rec.finding("Q4", "position_after_close", json.dumps(body)[:300])

    print("Q5 error codes", flush=True)
    dup = f"probe-{uuid.uuid4().hex[:12]}"
    cases = [
        ("duplicate_client_id_1", _order(ticker, dup, "bid", far, "good_till_canceled")),
        ("duplicate_client_id_2", _order(ticker, dup, "bid", far, "good_till_canceled")),
        ("five_decimals", _order(ticker, _cid(), "bid", far + Decimal("0.00005"), "good_till_canceled")),
        ("below_band", _order(ticker, _cid(), "bid", ((bid or far) * Decimal("0.5")).quantize(Decimal("0.0001")),
                              "good_till_canceled")),
        ("zero_count", {**_order(ticker, _cid(), "bid", far, "good_till_canceled"), "count": "0"}),
        ("fractional_count", {**_order(ticker, _cid(), "bid", far, "good_till_canceled"), "count": "0.5"}),
        ("huge_count_margin", {**_order(ticker, _cid(), "bid", far, "good_till_canceled"), "count": "100000000"}),
        ("market_version_mismatch", {**_order(ticker, _cid(), "bid", far, "good_till_canceled"), "market_version": 999}),
        ("client_id_64", _order(ticker, "p" * 64, "bid", far, "good_till_canceled")),
        ("client_id_65", _order(ticker, "p" * 65, "bid", far, "good_till_canceled")),
        ("client_id_charset", _order(ticker, "probe:x/y_z.1", "bid", far, "good_till_canceled")),
        ("unknown_ticker", _order("KXNOPEPERP1", _cid(), "bid", far, "good_till_canceled")),
    ]
    for name, order in cases:
        status, body, _ = call(rec, f"q5_{name}", "demo", "POST", "/margin/orders", body=order, signer=signer)
        rec.finding("Q5", name, {"status": status, "body": body})
        if status in (200, 201) and _order_id(body):
            call(rec, f"q5_{name}_cleanup", "demo", "DELETE", f"/margin/orders/{_order_id(body)}", signer=signer)

    print("Q7/Q8 leverage and limits", flush=True)
    status, body, _ = call(rec, "q7_risk_after", "demo", "GET", "/margin/risk", signer=signer)
    rec.finding("Q7", "risk", json.dumps(body)[:600])
    statuses = [call(rec, "q8_burst", "demo", "GET", "/margin/enabled", signer=signer)[0] for _ in range(30)]
    rec.finding("Q8", "burst_30_statuses", {s: statuses.count(s) for s in set(statuses)})


def _cid() -> str:
    return f"probe-{uuid.uuid4().hex[:12]}"


def _order(ticker: str, client_id: str, side: str, price: Decimal, tif: str, reduce_only: bool = False) -> dict[str, Any]:
    order: dict[str, Any] = {"ticker": ticker, "client_order_id": client_id, "side": side, "count": "1",
                             "price": str(price), "time_in_force": tif, "self_trade_prevention_type": "taker_at_cross"}
    if reduce_only:
        order["reduce_only"] = True
    return order


def _order_id(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    order = body.get("order") if isinstance(body.get("order"), dict) else body
    return order.get("order_id") if isinstance(order, dict) else None


def _best(book: Any) -> tuple[Decimal | None, Decimal | None]:
    """Best bid / ask. Levels are ``[price, size]`` listed from the far side towards the touch (P2)."""
    data = (book or {}).get("orderbook") or {} if isinstance(book, dict) else {}
    bids = [Decimal(level[0]) for level in data.get("bids") or []]
    asks = [Decimal(level[0]) for level in data.get("asks") or []]
    return (max(bids) if bids else None), (min(asks) if asks else None)


# ------------------------------------------------------------------------------------------------ reads


def _visible_after(rec: Recorder, signer: Signer, name: str, path: str, query: dict[str, Any] | None, found: Any,
                   timeout: float = 10.0) -> float | None:
    """Seconds until ``found(body)`` holds for a repeated GET, or None within ``timeout``."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        status, body, _ = call(rec, name, "demo", "GET", path, query, signer=signer)
        if status == 200 and found(body):
            return round(time.monotonic() - started, 3)
        time.sleep(0.1)
    return None


def _held(rec: Recorder, signer: Signer, ticker: str) -> Decimal:
    _status, body, _ = call(rec, "reads_position", "demo", "GET", "/margin/positions", {"ticker": ticker}, signer=signer)
    return sum((Decimal(row["position"]) for row in (body or {}).get("positions") or []), Decimal(0))


def probe_reads(rec: Recorder, signer: Signer, seconds: float) -> None:
    ticker = f"KX{PROBE_BASE}PERP1"
    if _held(rec, signer, ticker) != 0:
        raise SystemExit(f"{ticker} already has a demo position; flatten it before this probe")
    _status, book, _ = call(rec, "reads_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, ask = _best(book)
    if bid is None or ask is None:
        rec.finding("R0", "skipped", "no two-sided book")
        return

    print("R1 how soon reads see a write", flush=True)
    resting = _cid()
    _status, body, _ = call(rec, "r1_rest", "demo", "POST", "/margin/orders",
                            body=_order(ticker, resting, "bid", (bid * Decimal("0.85")).quantize(Decimal("0.0001")),
                                        "good_till_canceled"), signer=signer)
    order_id = _order_id(body)
    rec.finding("R1", "by_id_visible_s", _visible_after(rec, signer, "r1_by_id", f"/margin/orders/{order_id}", None,
                                                        lambda data: bool(data.get("order"))))
    rec.finding("R1", "list_visible_s", _visible_after(rec, signer, "r1_list", "/margin/orders", {"ticker": ticker},
                                                       lambda data: any(row["order_id"] == order_id for row in data["orders"])))

    print("R2 list filters and paging", flush=True)
    for status_filter in ("resting", "open", "executed", "canceled", "filled", "bogus"):
        status, data, _ = call(rec, f"r2_status_{status_filter}", "demo", "GET", "/margin/orders",
                               {"ticker": ticker, "status": status_filter, "limit": 200}, signer=signer)
        rows = (data or {}).get("orders") or []
        rec.finding("R2", f"status_{status_filter}", {"http": status, "rows": len(rows),
                                                      "has_new_order": any(row["order_id"] == order_id for row in rows),
                                                      "remaining_zero": sum(Decimal(row["remaining_count"]) == 0 for row in rows)})
    _status, data, _ = call(rec, "r2_client_id", "demo", "GET", "/margin/orders",
                            {"client_order_id": resting, "limit": 200}, signer=signer)
    rec.finding("R2", "client_order_id_param_rows", len((data or {}).get("orders") or []))
    _status, page1, _ = call(rec, "r2_page1", "demo", "GET", "/margin/orders", {"limit": 2}, signer=signer)
    rec.finding("R2", "orders_page1", {"rows": len(page1["orders"]), "cursor": bool(page1.get("cursor"))})
    if page1.get("cursor"):
        _status, page2, _ = call(rec, "r2_page2", "demo", "GET", "/margin/orders",
                                 {"limit": 2, "cursor": page1["cursor"]}, signer=signer)
        rec.finding("R2", "orders_page2_differs", {row["order_id"] for row in page1["orders"]}
                    != {row["order_id"] for row in page2["orders"]})
    now = int(time.time())
    _status, data, _ = call(rec, "r2_window_past", "demo", "GET", "/margin/orders",
                            {"max_ts": now - 86400 * 30, "limit": 5}, signer=signer)
    rec.finding("R2", "orders_max_ts_in_seconds_rows", len((data or {}).get("orders") or []))
    call(rec, "r2_cancel", "demo", "DELETE", f"/margin/orders/{order_id}", signer=signer)

    print("R3 fill round trip with an open position", flush=True)
    window_start = int(time.time()) - 5
    opened = _cid()
    _status, created, _ = call(rec, "r3_open", "demo", "POST", "/margin/orders",
                               body=_order(ticker, opened, "bid", (ask * Decimal("1.02")).quantize(Decimal("0.0001")),
                                           "immediate_or_cancel"), signer=signer)
    open_id = _order_id(created)
    rec.finding("R3", "open_reply", created)
    rec.finding("R3", "fill_visible_s", _visible_after(rec, signer, "r3_fill", "/margin/fills", {"min_ts": window_start},
                                                       lambda data: any(row["order_id"] == open_id for row in data["fills"])))
    rec.finding("R3", "position_visible_s", _visible_after(rec, signer, "r3_position", "/margin/positions", {"ticker": ticker},
                                                           lambda data: any(Decimal(row["position"]) != 0 for row in data["positions"])))
    for name, path, query in (("positions", "/margin/positions", {"ticker": ticker}),
                              ("balance", "/margin/balance", {"compute_available_balance": "true"}),
                              ("balance_plain", "/margin/balance", None), ("risk", "/margin/risk", None),
                              ("risk_parameters", "/margin/risk_parameters", None)):
        _status, data, _ = call(rec, f"r3_{name}", "demo", "GET", path, query, signer=signer)
        rec.finding("R3", name, json.dumps(data)[:600])
    _status, data, _ = call(rec, "r3_fills_page", "demo", "GET", "/margin/fills", {"limit": 1}, signer=signer)
    rec.finding("R3", "fills_page_cursor", bool(data.get("cursor")))
    _status, data, _ = call(rec, "r3_order_after_fill", "demo", "GET", f"/margin/orders/{open_id}", signer=signer)
    rec.finding("R3", "filled_order_row", json.dumps(data)[:600])

    print("R4 reduce-only above the position is capped", flush=True)
    _status, book, _ = call(rec, "r4_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, ask = _best(book)
    _status, closed, _ = call(rec, "r4_close", "demo", "POST", "/margin/orders",
                              body={**_order(ticker, _cid(), "ask", (bid * Decimal("0.98")).quantize(Decimal("0.0001")),
                                             "immediate_or_cancel", reduce_only=True), "count": "3"}, signer=signer)
    rec.finding("R4", "reply", closed)
    time.sleep(1)
    _status, data, _ = call(rec, "r4_row", "demo", "GET", f"/margin/orders/{_order_id(closed)}", signer=signer)
    rec.finding("R4", "order_row", json.dumps(data)[:600])
    rec.finding("R4", "position_after", str(_held(rec, signer, ticker)))

    print("R5 IOC that cannot fully fill", flush=True)
    _status, book, _ = call(rec, "r5_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, ask = _best(book)
    size = next(Decimal(level[1]) for level in book["orderbook"]["asks"] if Decimal(level[0]) == ask)
    if size <= 5:
        _status, partial, _ = call(rec, "r5_ioc", "demo", "POST", "/margin/orders",
                                   body={**_order(ticker, _cid(), "bid", ask, "immediate_or_cancel"), "count": str(int(size) + 1)},
                                   signer=signer)
        rec.finding("R5", "reply", {"touch_size": str(size), "body": partial})
        time.sleep(1)
        _status, data, _ = call(rec, "r5_row", "demo", "GET", f"/margin/orders/{_order_id(partial)}", signer=signer)
        rec.finding("R5", "order_row", json.dumps(data)[:600])
    else:
        rec.finding("R5", "skipped", f"touch size {size} is too large for a small probe")
    _status, book, _ = call(rec, "r5_book2", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, _ask = _best(book)
    held = _held(rec, signer, ticker)
    if held > 0:
        call(rec, "r5_flatten", "demo", "POST", "/margin/orders",
             body={**_order(ticker, _cid(), "ask", (bid * Decimal("0.97")).quantize(Decimal("0.0001")),
                            "immediate_or_cancel", reduce_only=True), "count": str(int(held))}, signer=signer)
    time.sleep(1)
    rec.finding("R5", "position_after_flatten", str(_held(rec, signer, ticker)))

    print("R6 websocket keep-alive, snapshot recovery, reconnect", flush=True)
    path = urlsplit(WS_DEMO).path
    ws = MiniWebSocket(WS_DEMO, signer.headers("GET", path))
    ws.send_text(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": [ticker]}}))
    ws.sock.settimeout(2)
    pings, by_type, sid, asked, snapshots_seq, messages = 0, {}, None, False, [], []
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        try:
            opcode, payload = ws.receive()
        except (socket.timeout, ssl.SSLError):
            continue
        if opcode == 0x9:
            pings += 1
        elif opcode == 0x8:
            rec.finding("R6", "closed_by_venue", payload[:200].decode(errors="replace"))
            break
        elif opcode == 0x1:
            message = json.loads(payload)
            kind = message.get("type", "?")
            by_type[kind] = by_type.get(kind, 0) + 1
            if kind in ("subscribed", "ok", "error"):
                messages.append(message)
            sid = sid or (message.get("msg") or {}).get("sid")
            if kind == "orderbook_snapshot":
                snapshots_seq.append(message.get("seq"))
            if sid and not asked and time.monotonic() - started > 15:
                asked = True
                ws.send_text(json.dumps({"id": 2, "cmd": "update_subscription",
                                         "params": {"sids": [sid], "market_tickers": [ticker], "action": "get_snapshot"}}))
    rec.finding("R6", "seconds_listened", round(time.monotonic() - started, 1))
    rec.finding("R6", "pings", pings)
    rec.finding("R6", "message_types", by_type)
    rec.finding("R6", "snapshot_seqs", snapshots_seq)
    rec.finding("R6", "control_replies", messages)
    ws.sock.close()
    again = MiniWebSocket(WS_DEMO, signer.headers("GET", path))
    rec.finding("R6", "reconnect_handshake", again.status_line)
    again.send_text(json.dumps({"id": 1, "cmd": "subscribe", "params": {"channels": ["user_orders"]}}))
    again.send_text(json.dumps({"id": 2, "cmd": "subscribe", "params": {"channels": ["fill"]}}))
    again.sock.settimeout(5)
    replies = []
    for _ in range(4):
        try:
            opcode, payload = again.receive()
        except (socket.timeout, ssl.SSLError):
            break
        if opcode == 0x1:
            replies.append(json.loads(payload))
    rec.finding("R6", "resubscribe_replies", replies)
    again.sock.close()


# --------------------------------------------------------------------------------------------- websocket


class MiniWebSocket:
    """A minimal RFC 6455 client (text frames, ping/pong) so the probe needs no extra package."""

    def __init__(self, url: str, headers: dict[str, str]) -> None:
        parts = urlsplit(url)
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:   # tunnel through the HTTP proxy, as urllib does for the REST calls
            proxy_parts = urlsplit(proxy)
            raw = socket.create_connection((proxy_parts.hostname, proxy_parts.port or 80), timeout=15)
            raw.sendall(f"CONNECT {parts.hostname}:443 HTTP/1.1\r\nHost: {parts.hostname}:443\r\n\r\n".encode())
            reply = b""
            while b"\r\n\r\n" not in reply:
                chunk = raw.recv(4096)
                if not chunk:
                    break
                reply += chunk
            if b" 200" not in reply.split(b"\r\n", 1)[0]:
                raise ConnectionError(f"proxy refused CONNECT: {reply[:80]!r}")
        else:
            raw = socket.create_connection((parts.hostname, 443), timeout=15)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {parts.path} HTTP/1.1", f"Host: {parts.hostname}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13", *(f"{k}: {v}" for k, v in headers.items())]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            response += chunk
        self.status_line = response.split(b"\r\n", 1)[0].decode(errors="replace")
        self.buffer = response.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in response else b""
        self.open = " 101 " in self.status_line

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode())

    def _send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header += bytes([0x80 | length])
        elif length < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", length)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", length)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _read(self, size: int) -> bytes:
        while len(self.buffer) < size:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("websocket closed")
            self.buffer += chunk
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def receive(self) -> tuple[int, bytes]:
        first, second = self._read(2)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read(8))[0]
        payload = self._read(length)
        opcode = first & 0x0F
        if opcode == 0x9:
            self._send(0xA, payload)   # answer the venue's heartbeat ping
        return opcode, payload


def _trade_sequence(rec: Recorder, signer: Signer, ticker: str) -> None:
    """Rest, amend and cancel one order, then a 1-contract IOC round trip, so private channels have events."""
    _status, book, _ = call(rec, "ws_trade_book", "demo", "GET", f"/margin/markets/{ticker}/orderbook", {"depth": 1})
    bid, ask = _best(book)
    if bid is None or ask is None:
        rec.finding("Q6", "trade_sequence", "skipped: no two-sided book")
        return
    _status, body, _ = call(rec, "ws_trade_rest", "demo", "POST", "/margin/orders",
                            body=_order(ticker, _cid(), "bid", (bid * Decimal("0.85")).quantize(Decimal("0.0001")),
                                        "good_till_canceled"), signer=signer)
    order_id = _order_id(body)
    if order_id:
        call(rec, "ws_trade_amend", "demo", "POST", f"/margin/orders/{order_id}/amend",
             body={"ticker": ticker, "side": "bid", "count": "2", "client_order_id": body["client_order_id"],
                   "updated_client_order_id": _cid(),
                   "price": str((bid * Decimal("0.84")).quantize(Decimal("0.0001")))}, signer=signer)
        call(rec, "ws_trade_cancel", "demo", "DELETE", f"/margin/orders/{order_id}", signer=signer)
    call(rec, "ws_trade_open", "demo", "POST", "/margin/orders",
         body=_order(ticker, _cid(), "bid", (ask * Decimal("1.02")).quantize(Decimal("0.0001")), "immediate_or_cancel"),
         signer=signer)
    call(rec, "ws_trade_close", "demo", "POST", "/margin/orders",
         body=_order(ticker, _cid(), "ask", (bid * Decimal("0.98")).quantize(Decimal("0.0001")), "immediate_or_cancel",
                     reduce_only=True), signer=signer)


def probe_ws(rec: Recorder, signer: Signer, seconds: float, trade: bool = False) -> None:
    ticker = f"KX{PROBE_BASE}PERP1"
    print("P6/Q6 websocket", flush=True)
    unsigned = MiniWebSocket(WS_DEMO, {})
    rec.finding("P6", "handshake_without_auth", unsigned.status_line)
    path = urlsplit(WS_DEMO).path
    ws = MiniWebSocket(WS_DEMO, signer.headers("GET", path))
    rec.finding("P6", "handshake_with_auth", ws.status_line)
    if not ws.open:
        return
    channels = [("orderbook_delta", {"market_tickers": [ticker]}), ("ticker", {"market_tickers": [ticker]}),
                ("trade", {"market_tickers": [ticker]}), ("fill", {}), ("user_orders", {})]
    for index, (channel, params) in enumerate(channels, start=1):
        ws.send_text(json.dumps({"id": index, "cmd": "subscribe", "params": {"channels": [channel], **params}}))
    ws.sock.settimeout(2)
    messages: list[Any] = []
    pings = 0
    deadline = time.monotonic() + seconds
    trade_at = time.monotonic() + 5 if trade else None
    while time.monotonic() < deadline:
        if trade_at is not None and time.monotonic() >= trade_at:
            trade_at = None
            _trade_sequence(rec, signer, ticker)
        try:
            opcode, payload = ws.receive()
        except (socket.timeout, ssl.SSLError):
            continue
        if opcode == 0x9:
            pings += 1
        elif opcode == 0x1:
            messages.append(json.loads(payload))
        elif opcode == 0x8:
            rec.finding("P6", "closed_by_venue", payload[:200].decode(errors="replace"))
            break
    rec.save("p6_ws_messages", messages)
    by_type: dict[str, int] = {}
    for message in messages:
        by_type[message.get("type", "?")] = by_type.get(message.get("type", "?"), 0) + 1
    rec.finding("P6", "message_types", by_type)
    rec.finding("P6", "pings_in_window", pings)
    rec.finding("P6", "subscribe_replies", [m for m in messages if m.get("type") in ("subscribed", "error", "ok")][:8])
    seqs = [m.get("seq") for m in messages if m.get("type") in ("orderbook_snapshot", "orderbook_delta")]
    rec.finding("P6", "orderbook_seq_contiguous", bool(seqs) and all(b == a + 1 for a, b in zip(seqs, seqs[1:])))
    for kind in ("orderbook_snapshot", "orderbook_delta", "ticker", "trade", "fill", "user_order"):
        sample = next((m for m in messages if m.get("type") == kind), None)
        rec.finding("P6", f"sample_{kind}", sample)
    private = [m for m in messages if m.get("type") not in ("orderbook_snapshot", "orderbook_delta", "ticker", "trade")]
    rec.finding("Q6", "private_messages", private[:20])


# ------------------------------------------------------------------------------------------------- main


def read_mapping(text: str) -> dict[str, Any]:
    """Nested ``key: value`` mappings, as ``venue_smoke.read_mapping`` (which needs Nautilus to import)."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in text.splitlines():
        line = raw.split(" #")[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = line.strip().partition(":")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        value = value.strip().strip("'\"")
        if value:
            stack[-1][1][key.strip().strip("'\"")] = value
        else:
            child: dict[str, Any] = {}
            stack[-1][1][key.strip().strip("'\"")] = child
            stack.append((indent, child))
    return root


def load_signer(accounts: Path) -> Signer:
    entry = (read_mapping(accounts.read_text(encoding="utf-8")).get("test") or {}).get("kalshi") or {}
    if not entry.get("apiKey") or not entry.get("apiSecretFile"):
        raise SystemExit("accounts file needs test.kalshi.apiKey and test.kalshi.apiSecretFile")
    return Signer(entry["apiKey"], Path(os.path.expanduser(entry["apiSecretFile"])))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("public", "private", "reads", "ws"))
    parser.add_argument("--out", type=Path, required=True, help="directory for raw responses (outside the repository)")
    parser.add_argument("--accounts", type=Path, help="YAML with test.kalshi.apiKey and test.kalshi.apiSecretFile")
    parser.add_argument("--seconds", type=float, default=60.0, help="websocket listening window")
    parser.add_argument("--trade", action="store_true",
                        help="ws only: rest/amend/cancel an order and a 1-contract IOC round trip on demo while listening")
    args = parser.parse_args()
    out = args.out / f"{args.command}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    rec = Recorder(out)
    if args.command == "public":
        probe_public(rec)
    else:
        if args.accounts is None:
            raise SystemExit("--accounts is required for private, reads and ws probes")
        signer = load_signer(args.accounts)
        if args.command == "private":
            probe_private(rec, signer)
        elif args.command == "reads":
            probe_reads(rec, signer, args.seconds)
        else:
            probe_ws(rec, signer, args.seconds, args.trade)
    (out / "findings.json").write_text(json.dumps(rec.findings, indent=2, default=str), encoding="utf-8")
    print(f"\nraw responses and findings: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
