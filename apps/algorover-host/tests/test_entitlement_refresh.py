"""Strategy entitlements reach the engines while the Host runs, read or not (bindings/trading.py ``EntitlementRefresher``)."""

from __future__ import annotations

from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest

from algorover_core.trading.protocol import ProtocolError

from algorover_runtime_host.application.service import BindingFailure, BindingResult
from algorover_runtime_host.bindings.trading import (
    EntitlementChangeBinding, EntitlementRefresher, ProductContext, TradingOperationBinding,
)
from algorover_runtime_host.composition import RunningRuntimeHost
from algorover_runtime_host.contracts.operation import EffectCertainty

USER = "a" * 64
OTHER_USER = "b" * 64
TREND = {"slug": "trend", "mode": "redeem_code", "entitled": True, "expires_at": "2030-01-01T00:00:00.000Z"}
WAIT = 5.0


def wait_until(predicate, timeout: float = WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeTradingService:
    """``service.status`` lists engines; each account runs one ``trend`` instance."""

    def __init__(self, engines: list[dict]) -> None:
        self.environment = "local"
        self.engines = engines
        self.available = True
        self.requests: list[tuple[str, str | None]] = []
        self.pushing = 0
        self.most_pushing = 0
        self.snapshot_delay = 0.0
        self._lock = threading.Lock()

    def request(self, name, *, trading_account_key, arguments, idempotency_key, timeout):
        if not self.available:
            raise ProtocolError("trading_service_unavailable", "the trading service is not installed")
        with self._lock:
            self.requests.append((name, trading_account_key))
        if name == "service.status":
            return {"state": "running", "engines": self.engines}
        if name == "state.snapshot":
            with self._lock:
                self.pushing += 1
                self.most_pushing = max(self.most_pushing, self.pushing)
            time.sleep(self.snapshot_delay)
            return {"instances": [{"instance_id": "si_1", "strategy": {"slug": "trend"}}]}
        if name == "instance.entitlement_update":
            with self._lock:
                self.pushing -= 1
            return {"command": {"state": "applied"}, "result": {"instance_ids": ["si_1"]}}
        raise AssertionError(f"unexpected request {name}")

    def pushes(self) -> list[str | None]:
        with self._lock:
            return [key for name, key in self.requests if name == "instance.entitlement_update"]

    def count(self, name: str) -> int:
        with self._lock:
            return sum(1 for request, _key in self.requests if request == name)


def engine(key: str, *, account_ref: str = USER, process: str = "running") -> dict:
    return {"trading_account_key": key, "account_ref": account_ref, "venue": "BINANCE", "mode": "demo", "process": process}


class EntitlementRefresherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = FakeTradingService([engine("ta_mine"), engine("ta_other", account_ref=OTHER_USER),
                                           engine("ta_starting", process="backoff")])
        self.signed_in = True
        self.checked: list[list[str]] = []

        def account_ref() -> str:
            if not self.signed_in:
                raise BindingFailure.known_no_effect("account_required", retry_safe=False, recovery=None)
            return USER

        def entitlements(slugs: list[str]) -> list[dict]:
            self.checked.append(slugs)
            return [{"strategy_slug": slug, "entitlement": TREND} for slug in slugs]

        self.context = ProductContext(account_ref, lambda arguments: {}, entitlements)

    def refresher(self, **timing) -> EntitlementRefresher:
        refresher = EntitlementRefresher(self.service, self.context, **{"first_delay": 0.0, "retry": 0.05, **timing})
        self.addCleanup(refresher.close)
        refresher.start()
        return refresher

    def test_pushes_shortly_after_start_to_the_users_running_engines_only(self) -> None:
        self.refresher(interval=3600)
        self.assertTrue(wait_until(lambda: self.service.pushes()))
        time.sleep(0.2)
        self.assertEqual(self.service.pushes(), ["ta_mine"])
        self.assertEqual(self.checked, [["trend"]])

    def test_pushes_every_interval_without_any_state_read(self) -> None:
        self.refresher(interval=0.1)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) >= 3))
        self.assertEqual(set(self.service.pushes()), {"ta_mine"})

    def test_a_redeemed_code_is_pushed_at_once_whatever_the_interval(self) -> None:
        refresher = self.refresher(interval=3600)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) == 1))
        claim = EntitlementChangeBinding(SimpleNamespace(invoke=lambda arguments: BindingResult.completed(
            {"result": "renewed"}, EffectCertainty.APPLIED, retry_safe=False)), refresher)
        result = claim.invoke({"code": "x"})
        self.assertEqual(result.output, {"result": "renewed"})
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) == 2))

    def test_a_failed_redeem_pushes_nothing(self) -> None:
        refresher = self.refresher(interval=3600)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) == 1))

        def refuse(arguments):
            raise BindingFailure.known_no_effect("redeem_code_invalid", retry_safe=False, recovery=None)

        with self.assertRaises(BindingFailure):
            EntitlementChangeBinding(SimpleNamespace(invoke=refuse), refresher).invoke({"code": "x"})
        time.sleep(0.2)
        self.assertEqual(len(self.service.pushes()), 1)

    def test_nothing_is_pushed_while_signed_out_and_the_first_sign_in_is_picked_up(self) -> None:
        self.signed_in = False
        with self.assertNoLogs("algorover.host.trading", level="WARNING"):
            self.refresher(interval=3600)
            time.sleep(0.2)
            self.assertEqual(self.service.requests, [])
        self.signed_in = True
        self.assertTrue(wait_until(lambda: self.service.pushes() == ["ta_mine"]))

    def test_nothing_is_pushed_while_the_trading_service_is_unavailable(self) -> None:
        self.service.available = False
        with self.assertNoLogs("algorover.host.trading", level="WARNING"):
            refresher = self.refresher(interval=3600)
            refresher.refresh_everyone()  # owed until the service answers
            time.sleep(0.2)
        self.assertEqual(self.service.requests, [])
        self.service.available = True
        self.assertTrue(wait_until(lambda: self.service.pushes() == ["ta_mine"]))

    def test_a_state_read_inside_the_interval_does_not_push_again(self) -> None:
        refresher = self.refresher(interval=3600)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) == 1))
        for _ in range(3):
            refresher.refresh_if_due("ta_mine")
        time.sleep(0.2)
        self.assertEqual(len(self.service.pushes()), 1)

    def test_a_state_read_of_a_due_account_is_pushed_once_by_the_thread(self) -> None:
        refresher = self.refresher(interval=3600, first_delay=3600)
        threads_before = threading.active_count()
        for _ in range(3):
            refresher.refresh_if_due("ta_read")
        self.assertTrue(wait_until(lambda: self.service.pushes() == ["ta_read"]))
        time.sleep(0.1)
        self.assertEqual(self.service.pushes(), ["ta_read"])
        self.assertEqual(threading.active_count(), threads_before)  # no thread per read

    def test_a_push_of_one_account_does_not_wait_for_another_accounts_push(self) -> None:
        """Several trading accounts run at once (ADR 0032): the browser's refresh of the account on screen
        must not queue behind a slow engine of another account."""
        release, entered = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        answer = self.service.request

        def request(name, *, trading_account_key, **options):
            if name == "state.snapshot" and trading_account_key == "ta_slow":
                entered.set()
                release.wait(WAIT)
            return answer(name, trading_account_key=trading_account_key, **options)

        self.service.request = request
        refresher = EntitlementRefresher(self.service, self.context, first_delay=3600)
        slow = threading.Thread(target=refresher.push, args=("ta_slow",), daemon=True)
        slow.start()
        self.assertTrue(entered.wait(WAIT))
        began = time.monotonic()
        self.assertEqual(refresher.push("ta_mine"), ["si_1"])
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(self.service.pushes(), ["ta_mine"])
        release.set()
        slow.join(WAIT)
        self.assertEqual(sorted(self.service.pushes()), ["ta_mine", "ta_slow"])

    def test_pushes_of_one_account_never_overlap(self) -> None:
        self.service.snapshot_delay = 0.1
        refresher = self.refresher(interval=3600)
        refresher.refresh_everyone()
        browser = [threading.Thread(target=refresher.push, args=("ta_mine",)) for _ in range(3)]
        for thread in browser:
            thread.start()
        for thread in browser:
            thread.join(WAIT)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) >= 4))
        self.assertEqual(self.service.most_pushing, 1)

    def test_a_failed_push_is_logged_and_the_thread_keeps_going(self) -> None:
        def unreachable(slugs):
            raise BindingFailure.known_no_effect("strategy_access_unavailable", retry_safe=True, recovery=None)

        self.context = ProductContext(self.context.account_ref, lambda arguments: {}, unreachable)
        with self.assertLogs("algorover.host.trading", level="WARNING") as logs:
            refresher = self.refresher(interval=0.1)
            self.assertTrue(wait_until(lambda: self.service.count("state.snapshot") >= 2))
        record = logs.records[0]
        self.assertEqual(record.event, "trading.entitlement.refresh_failed")
        self.assertEqual(record.params["code"], "strategy_access_unavailable")
        self.assertTrue(refresher._thread.is_alive())

    def test_close_stops_the_thread_promptly_and_later_triggers_do_nothing(self) -> None:
        refresher = self.refresher(interval=3600)
        self.assertTrue(wait_until(lambda: len(self.service.pushes()) == 1))
        started = time.monotonic()
        refresher.close()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(refresher._thread.is_alive())
        refresher.refresh_everyone()
        refresher.refresh_if_due("ta_mine")
        refresher.start()  # a closed refresher does not start again
        time.sleep(0.1)
        self.assertEqual(len(self.service.pushes()), 1)

    def test_the_host_closes_the_refresher_when_it_stops(self) -> None:
        refresher = self.refresher(interval=3600, first_delay=3600)
        closed: list[str] = []
        host = RunningRuntimeHost(Path("unused"), None, SimpleNamespace(stop=lambda: closed.append("server")), {}, {},
                                  SimpleNamespace(close=lambda: closed.append("lock")), None,
                                  SimpleNamespace(close=lambda: closed.append("front_ends")), refresher)
        host.close()
        self.assertFalse(refresher._thread.is_alive())
        self.assertEqual(closed, ["front_ends", "server", "lock"])

    def test_the_browser_refresh_and_state_reads_share_the_refresher(self) -> None:
        refresher = self.refresher(interval=3600, first_delay=3600)

        def binding(name: str) -> TradingOperationBinding:
            return TradingOperationBinding(name, self.service, self.context, refresher)

        output = binding("trading.entitlement.refresh").invoke({"venue": "BINANCE", "mode": "demo"}).output
        self.assertEqual(output["instance_ids"], ["si_1"])
        key = output["trading_account_key"]
        binding("trading.state.snapshot").invoke({"venue": "BINANCE", "mode": "demo"})  # pushed just now: not due
        time.sleep(0.2)
        self.assertEqual(self.service.pushes(), [key])


if __name__ == "__main__":
    unittest.main()
