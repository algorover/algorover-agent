"""The Host's one client to the trading service is shared by every trading account (ADR 0032):
an engine that stops answering must not take the connections the other accounts need."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from algorover_core.trading.endpoints import ensure_auth_token
from algorover_core.trading.protocol import ProtocolError

from algorover_runtime_host.bindings import trading
from algorover_runtime_host.bindings.trading import ACCOUNT_QUERY_LIMIT, POOL_SIZE, TradingServiceClient

FROZEN, HEALTHY = "ta_" + "1" * 32, "ta_" + "2" * 32


class FakeTradingClient:
    """Requests for the frozen account never answer until released."""

    created: list["FakeTradingClient"] = []

    def __init__(self, *_address, pool_size: int, **_options) -> None:
        self.pool_size = pool_size
        self.release = threading.Event()
        self.waiting = 0
        self.sent: list[tuple[str, str | None]] = []
        self._lock = threading.Lock()
        FakeTradingClient.created.append(self)

    def request(self, name, *, trading_account_key=None, arguments=None, idempotency_key=None, timeout=10.0):
        with self._lock:
            self.sent.append((name, trading_account_key))
        if trading_account_key == FROZEN and name != "instance.set_desired":
            with self._lock:
                self.waiting += 1
            self.release.wait(10)
        return {"name": name}

    def close(self) -> None:
        self.release.set()


class AccountIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        ensure_auth_token(root)
        FakeTradingClient.created.clear()
        for patcher in (patch.object(trading, "TradingClient", FakeTradingClient),
                        patch.object(trading, "ACCOUNT_QUERY_WAIT_SECONDS", 0.05)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TradingServiceClient(root, "local", "sha256:test")
        self.addCleanup(self.client.close)

    def ask(self, name: str, key: str | None, timeout: float = 5.0):
        return self.client.request(name, trading_account_key=key, arguments={}, idempotency_key=None, timeout=timeout)

    def test_an_account_whose_engine_does_not_answer_holds_only_its_own_places(self) -> None:
        stuck = [threading.Thread(target=self.ask, args=("market.view", FROZEN), daemon=True) for _ in range(ACCOUNT_QUERY_LIMIT)]
        for thread in stuck:
            thread.start()
        fake = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (FakeTradingClient.created and FakeTradingClient.created[0].waiting == ACCOUNT_QUERY_LIMIT):
            time.sleep(0.01)
        fake = FakeTradingClient.created[0]
        self.assertEqual(fake.waiting, ACCOUNT_QUERY_LIMIT)
        self.assertEqual(fake.pool_size, POOL_SIZE)
        self.assertGreater(POOL_SIZE, ACCOUNT_QUERY_LIMIT)   # connections are left for the other accounts

        # One more query of the same account is answered as not sent, quickly, and never reaches the service.
        began = time.monotonic()
        with self.assertRaises(ProtocolError) as refused:
            self.ask("state.snapshot", FROZEN)
        self.assertEqual((refused.exception.code, refused.exception.parameters), ("trading_service_busy", {"delivery": "not_sent"}))
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertNotIn(("state.snapshot", FROZEN), fake.sent)

        # Another account, service-wide reads and this account's own commands (a stop) are not held back.
        began = time.monotonic()
        self.assertEqual(self.ask("state.snapshot", HEALTHY), {"name": "state.snapshot"})
        self.assertEqual(self.ask("service.status", None), {"name": "service.status"})
        self.assertEqual(self.client.request("instance.set_desired", trading_account_key=FROZEN, arguments={"desired": "stopped"},
                                             idempotency_key="stop-1", timeout=5.0), {"name": "instance.set_desired"})
        self.assertLess(time.monotonic() - began, 1.0)
        # A long poll for new events waits by design and takes none of the account's places.
        poll = threading.Thread(target=lambda: self.client.request(
            "events.list", trading_account_key=FROZEN, arguments={"since_seq": 0, "wait_seconds": 20}, idempotency_key=None,
            timeout=30.0), daemon=True)
        poll.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ("events.list", FROZEN) not in fake.sent:
            time.sleep(0.01)
        self.assertIn(("events.list", FROZEN), fake.sent)

        # Once the engine answers again the account's places are free.
        fake.release.set()
        for thread in stuck:
            thread.join(5)
        self.assertEqual(self.ask("state.snapshot", FROZEN), {"name": "state.snapshot"})


if __name__ == "__main__":
    unittest.main()
