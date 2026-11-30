"""The product's reads of every trading account (``trading_usage``): several accounts run at once
(ADR 0032), so they are read side by side and one silent engine is named, not summed into a long wait."""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from algorover_core.trading.protocol import ProtocolError

from algorover import trading_usage
from algorover.trading_usage import (
    StrategyUsageRefusal, StrategyUsageUnknown, USAGE_CHECK_TIMEOUT_SECONDS, account_trading_snapshots,
    require_strategy_unused,
)

USER = "a" * 64


def engine(venue: str, mode: str = "demo", *, account_ref: str = USER, process: str = "running") -> dict:
    return {"trading_account_key": f"ta_{venue}_{mode}", "account_ref": account_ref, "venue": venue, "mode": mode,
            "process": process}


class FakeClient:
    def __init__(self, engines: list[dict], *, delay: float = 0.0, silent: tuple[str, ...] = (), down: bool = False,
                 refused: int = 0, instances: dict[str, list[dict]] | None = None) -> None:
        self.engines, self.delay, self.silent, self.down = engines, delay, silent, down
        self.refused = refused           # connection attempts the service refuses before it accepts one
        self.instances = instances or {}
        self.asked: list[tuple[str | None, float]] = []
        self.reading = 0
        self.most_reading = 0
        self.closed = False
        self._lock = threading.Lock()

    def request(self, name, *, trading_account_key=None, timeout=10.0, **_options):
        if name == "service.status":
            if self.down:
                raise ProtocolError("trading_service_unavailable", "not reachable", {"delivery": "not_sent"})
            return {"engines": self.engines}
        with self._lock:
            self.reading += 1
            self.most_reading = max(self.most_reading, self.reading)
            self.asked.append((trading_account_key, timeout))
            refused, self.refused = self.refused > 0, max(0, self.refused - 1)
        try:
            if refused:
                raise ProtocolError("trading_service_unavailable", "service is not reachable", {"delivery": "not_sent"})
            time.sleep(self.delay)
            if trading_account_key in self.silent:
                raise ProtocolError("engine_unavailable", "", {"delivery": "sent"})
            return {"trading_account_key": trading_account_key, "instances": self.instances.get(trading_account_key, []),
                    "open_intents": [], "exposures": []}
        finally:
            with self._lock:
                self.reading -= 1

    def close(self) -> None:
        self.closed = True


class AccountSnapshotTests(unittest.TestCase):
    def read(self, client: FakeClient | None, **options):
        with patch.object(trading_usage, "_client", return_value=client):
            return account_trading_snapshots(USER, **options)

    def test_the_users_accounts_are_read_side_by_side_and_keep_their_order(self) -> None:
        engines = [engine("BINANCE"), engine("OKX"), engine("BYBIT", process="backoff"), engine("GATEIO"),
                   engine("BITGET", account_ref="b" * 64)]
        client = FakeClient(engines, delay=0.2)
        began = time.monotonic()
        result = self.read(client)
        self.assertLess(time.monotonic() - began, 0.5)      # three running accounts: one wait, not three
        self.assertGreater(client.most_reading, 1)
        self.assertEqual([item["venue"] for item, _snapshot in result], ["BINANCE", "OKX", "BYBIT", "GATEIO"])
        self.assertEqual([snapshot and snapshot["trading_account_key"] for _item, snapshot in result],
                         ["ta_BINANCE_demo", "ta_OKX_demo", None, "ta_GATEIO_demo"])   # not running: no snapshot
        self.assertTrue(client.closed)

    def test_a_silent_engine_is_named_when_every_account_is_needed(self) -> None:
        client = FakeClient([engine("BINANCE"), engine("OKX", "live")], silent=("ta_OKX_live",))
        with self.assertRaises(StrategyUsageUnknown) as unknown:
            self.read(client)
        self.assertEqual(str(unknown.exception), "engine_unavailable: OKX live")
        self.assertTrue(client.closed)

    def test_a_silent_engine_only_loses_its_own_snapshot_for_a_partial_read(self) -> None:
        client = FakeClient([engine("BINANCE"), engine("OKX", "live")], silent=("ta_OKX_live",))
        result = self.read(client, partial=True)
        self.assertEqual([(item["venue"], snapshot is not None) for item, snapshot in result], [("BINANCE", True), ("OKX", False)])

    def test_no_service_and_an_unreachable_service(self) -> None:
        self.assertEqual(self.read(None), [])                       # the trading service never ran
        self.assertEqual(self.read(FakeClient([])), [])
        with patch.object(trading_usage, "READ_RETRY_SECONDS", (0.0, 0.0)):
            for partial in (False, True):
                with self.assertRaises(StrategyUsageUnknown):
                    self.read(FakeClient([engine("BINANCE")], down=True), partial=partial)

    def test_a_refused_connection_is_tried_again(self) -> None:
        # Reading several accounts at once opens several connections; one the service refused is
        # not "this account cannot be read".
        client = FakeClient([engine("BINANCE"), engine("DYDX", "live")], refused=2)
        with patch.object(trading_usage, "READ_RETRY_SECONDS", (0.0, 0.0)):
            result = self.read(client)
            self.assertEqual([snapshot is not None for _item, snapshot in result], [True, True])
            # Three attempts in all, then the account is named.
            with self.assertRaises(StrategyUsageUnknown) as unknown:
                self.read(FakeClient([engine("DYDX", "live")], refused=3))
        self.assertEqual(str(unknown.exception), "trading_service_unavailable: DYDX live")
        self.assertEqual(unknown.exception.engine["venue"], "DYDX")

    def test_a_request_that_was_sent_is_not_sent_again(self) -> None:
        client = FakeClient([engine("OKX", "live")], silent=("ta_OKX_live",))
        with self.assertRaises(StrategyUsageUnknown):
            self.read(client)
        self.assertEqual(len(client.asked), 1)


def instance(slug: str, actual: str, desired: str = "running") -> dict:
    return {"instance_id": f"si_{slug}_{actual}", "strategy": {"slug": slug}, "desired": {"state": desired},
            "actual": {"state": actual}}


class UsageRefusalTests(unittest.TestCase):
    """What ``require_strategy_unused`` tells the install task: which instances, or which account."""

    def refuse(self, client: FakeClient, action: str = "update") -> StrategyUsageRefusal:
        with patch.object(trading_usage, "_client", return_value=client), \
                patch.object(trading_usage, "active_account_key", return_value=USER), \
                self.assertRaises(StrategyUsageRefusal) as refusal:
            require_strategy_unused("vwap-rsi", action)
        return refusal.exception

    def test_instances_that_are_not_stopped_are_named_with_their_state(self) -> None:
        # A failed instance still wants to run (it is retried): it uses the package like a running one.
        client = FakeClient([engine("BINANCE"), engine("OKX", "live")], instances={
            "ta_BINANCE_demo": [instance("vwap_rsi", "failed"), instance("other", "running")],
            "ta_OKX_live": [instance("vwap-rsi", "stopping", "stopped"), instance("vwap-rsi", "stopped", "stopped")]})
        refusal = self.refuse(client)
        self.assertIsInstance(refusal, ValueError)     # the command line still prints it as a refusal
        self.assertEqual(refusal.code, "strategy_in_use")
        self.assertEqual(refusal.parameters, {"action": "update", "count": 2, "instances": [
            {"venue": "BINANCE", "mode": "demo", "state": "failed"}, {"venue": "OKX", "mode": "live", "state": "stopping"}]})

    def test_an_account_that_cannot_be_read_is_named(self) -> None:
        refusal = self.refuse(FakeClient([engine("BINANCE"), engine("DYDX", "live")], silent=("ta_DYDX_live",)))
        self.assertEqual(refusal.code, "trading_service_unavailable")
        self.assertEqual(refusal.parameters, {"action": "update", "venue": "DYDX", "mode": "live", "process": "running"})
        crashed = self.refuse(FakeClient([engine("GATEIO", process="crash_loop")]))
        self.assertEqual(crashed.parameters, {"action": "update", "venue": "GATEIO", "mode": "demo", "process": "crash_loop"})
        with patch.object(trading_usage, "READ_RETRY_SECONDS", (0.0, 0.0)):
            down = self.refuse(FakeClient([engine("BINANCE")], down=True))
        self.assertEqual((down.code, down.parameters), ("trading_service_unavailable", {"action": "update"}))

    def test_the_check_waits_for_an_engine_that_is_starting(self) -> None:
        # A page read gets no snapshot from a starting engine; the check asks it (the supervisor holds
        # the request until the engine runs) and waits longer for every account.
        client = FakeClient([engine("BINANCE", process="starting"), engine("OKX", process="backoff")])
        with patch.object(trading_usage, "_client", return_value=client), \
                patch.object(trading_usage, "active_account_key", return_value=USER):
            require_strategy_unused("vwap-rsi", "update")
        self.assertEqual(sorted(client.asked), [("ta_BINANCE_demo", USAGE_CHECK_TIMEOUT_SECONDS),
                                                ("ta_OKX_demo", USAGE_CHECK_TIMEOUT_SECONDS)])


if __name__ == "__main__":
    unittest.main()
