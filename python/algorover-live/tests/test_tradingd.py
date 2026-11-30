"""Trading service supervisor: power management units and an end-to-end run with
simulated-venue engines, including SIGKILL of the supervisor and of an engine."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover_core.trading import protocol
from entitlement_fixtures import open_entitlement
from algorover_core.trading.accounts import AccountIdentity, account_directory, trading_account_key
from algorover_core.trading.endpoints import ensure_auth_token, supervisor_address, transport_family
from algorover_core.trading.locks import account_lock_path, lock_is_free
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import TradingClient

from algorover.tradingd.power.linux import LinuxInhibitor
from algorover.tradingd.power.suspend_detector import SuspendDetector
from algorover.tradingd.server import SupervisorHandler, _absent_account
from algorover.tradingd.supervisor import EngineSlot
from algorover.tradingd.settings import Settings

from support.sim_venue import SimVenueState

HERE = Path(__file__).resolve().parent


OPEN_ENTITLEMENT = open_entitlement("sim-entry")

class ConcurrentAccountTests(unittest.TestCase):
    """Trading accounts run side by side: no account waits for or is refused because of another (ADR 0032)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.forwarded: list[tuple[str, str]] = []
        self.spawned: list[tuple[str, dict]] = []
        self.manager = self.make_manager()
        self.slots = self.manager._slots
        self.handler = SupervisorHandler(SimpleNamespace(manager=self.manager, environment="local"))

    def make_manager(self):
        from algorover.tradingd import supervisor

        def forward(key, name, arguments, idempotency_key):
            self.forwarded.append((key, name))
            return {}

        def spawn(_root, key, _runtime_id, **options):
            self.spawned.append((key, options))
            return SimpleNamespace(poll=lambda: None)

        manager = supervisor.EngineManager(self.root, "local", "sha256:test", spawn=spawn)
        manager.forward = forward
        manager.wait_running = lambda slot, timeout=0: None
        return manager

    def account(self, venue: str, engine_state: str | None, process: str = "running") -> str:
        identity = AccountIdentity("local", "a" * 64, venue, "demo")
        engine = None if engine_state is None else {"state": engine_state}
        self.slots[identity.key] = EngineSlot(identity, state=process, engine=engine)
        return identity.key

    def request(self, key: str, name: str, **arguments):
        return self.handler.handle_request(None, {"trading_account_key": key, "name": name, "arguments": arguments,
                                                  "idempotency_key": "key-" + secrets.token_hex(8)})

    def test_work_on_a_second_account_is_forwarded_while_another_trades(self) -> None:
        binance = self.account("BINANCE", "ready")
        okx = self.account("OKX", "standby")
        work = (("instance.prepare", {}), ("instance.start", {}), ("exposure.flatten", {}),
                ("instance.set_desired", {"desired": "running"}))
        for name, arguments in work:
            self.request(okx, name, **arguments)
        self.request(okx, "state.snapshot")
        self.request(okx, "instance.set_desired", desired="stopped", stop_policy="keep")
        self.request(binance, "instance.start")
        self.assertEqual(self.forwarded, [*((okx, name) for name, _arguments in work), (okx, "state.snapshot"),
                                          (okx, "instance.set_desired"), (binance, "instance.start")])
        # The other account's state is what its own engine reported: nothing was done to it.
        self.assertEqual(self.slots[binance].engine, {"state": "ready"})

    def test_neither_a_crashed_nor_a_connecting_account_holds_another_back(self) -> None:
        self.account("BINANCE", "ready", process="backoff")
        self.account("BYBIT", "connecting")
        okx = self.account("OKX", None, process="running")
        for process in ("backoff", "starting", "unresponsive", "crash_loop"):
            self.slots[next(iter(self.slots))].state = process
            self.request(okx, "instance.prepare")
            self.request(okx, "instance.start")
        self.assertEqual(len(self.forwarded), 8)

    def test_the_handshake_names_no_limit_on_trading_accounts(self) -> None:
        handler = SupervisorHandler(SimpleNamespace(manager=self.manager, environment="local", runtime_id="sha256:test",
                                                    state="running"))
        welcome = handler.welcome(SimpleNamespace(read_only=False))
        self.assertEqual(welcome["capabilities"], {"max_instances_per_account": 1})

    def test_an_idle_node_is_not_work(self) -> None:
        binance = self.account("BINANCE", "ready")
        self.assertTrue(self.manager.has_work(self.slots[binance]))
        # Stopped and flattened: the node idles (kept a minute for a redeploy there).
        self.slots[binance].engine = {"state": "ready", "reason": {"code": "idle", "parameters": {}}}
        self.assertFalse(self.manager.has_work(self.slots[binance]))
        self.assertFalse(self.manager.work_open())

    def test_an_account_whose_working_engine_crashed_still_has_work(self) -> None:
        """P18: sleep prevention and the confirmation before an upgrade keep counting a crashed engine's work."""
        binance = self.account("BINANCE", "ready", process="backoff")
        for process in ("backoff", "starting", "unresponsive", "crash_loop"):
            self.slots[binance].state = process
            self.assertTrue(self.manager.work_open())
        # The last phase the crashed engine reported had no work.
        self.slots[binance].engine = {"state": "standby"}
        self.assertFalse(self.manager.work_open())
        self.slots[binance].state = "stopped"
        self.slots[binance].engine = {"state": "ready"}
        self.assertFalse(self.manager.work_open())

    def test_work_reported_before_a_supervisor_restart_still_counts(self) -> None:
        identity = AccountIdentity("local", "a" * 64, "BINANCE", "demo")
        slot = self.manager.ensure(identity)
        hint = account_directory(self.root, identity.key) / "supervisor-state.json"
        self.manager._engine_changed(slot, {"state": "ready"}, 3)
        saved = json.loads(hint.read_text())
        self.assertEqual((saved["work_open"], saved["phase"]), (True, "ready"))
        if os.name != "nt":
            self.assertEqual(hint.stat().st_mode & 0o777, 0o600)
        written = hint.stat().st_mtime_ns
        self.manager._engine_changed(slot, {"state": "degraded"}, 4)  # still working: not rewritten
        self.assertEqual(hint.stat().st_mtime_ns, written)

        # A new supervisor: the engine has not reported yet, the persisted hint decides.
        self.manager = self.make_manager()
        restarted = self.manager.ensure(identity)
        self.assertIsNone(restarted.engine)
        self.assertTrue(self.manager.work_open())
        # Once the engine reports, its phase replaces the hint (and the hint follows).
        self.manager._engine_changed(restarted, {"state": "standby"}, 5)
        self.assertFalse(json.loads(hint.read_text())["work_open"])
        self.assertFalse(self.manager.work_open())

    def test_accounts_that_had_work_build_their_first_node_spaced_apart_at_service_start(self) -> None:
        from algorover.tradingd.supervisor import ENGINE_START_SPACING_SECONDS
        from algorover_core.trading.accounts import write_account_identity
        from algorover_core.trading.locks import FileLock

        accounts = {venue: AccountIdentity("local", "a" * 64, venue, "demo") for venue in ("BINANCE", "BYBIT", "GATEIO", "OKX")}
        for venue, identity in accounts.items():
            write_account_identity(self.root, identity)
            self.manager._write_hint(identity.key, venue != "BYBIT", "ready" if venue != "BYBIT" else "standby")
        # GATEIO's engine outlived the previous supervisor: it is adopted, not started, and takes no place in the order.
        running = FileLock(account_lock_path(account_directory(self.root, accounts["GATEIO"].key)))
        self.assertTrue(running.acquire())
        self.addCleanup(running.release)
        self.manager = self.make_manager()
        self.spawned.clear()
        self.manager.start_all()
        delays = {key: options.get("first_node_delay", 0.0) for key, options in self.spawned}
        self.assertNotIn(accounts["GATEIO"].key, delays)
        self.assertTrue(self.manager.slot(accounts["GATEIO"].key).adopted)
        self.assertEqual(delays[accounts["BYBIT"].key], 0.0)                       # no work: stays in standby
        working = sorted(delays[accounts[venue].key] for venue in ("BINANCE", "OKX"))
        self.assertEqual(working, [0.0, ENGINE_START_SPACING_SECONDS])
        # A restart after a crash and an account's first use build their node at once.
        self.spawned.clear()
        self.manager._exited(self.manager.slot(accounts["OKX"].key), 1)
        self.manager.slot(accounts["OKX"].key).next_start = 0.0
        self.manager.monitor_once()
        self.manager.ensure(AccountIdentity("local", "a" * 64, "BITGET", "demo"))
        self.assertEqual([options for _key, options in self.spawned], [{}, {}])

    def test_every_engine_is_told_to_drain_at_once(self) -> None:
        told: list[str] = []
        release = threading.Event()
        self.addCleanup(release.set)

        def client(slot):
            def request(name, **_options):
                told.append(slot.identity.venue)
                if slot.identity.venue == "BINANCE":
                    release.wait(5)   # an engine that does not answer
                return {}
            return SimpleNamespace(request=request)

        self.account("BINANCE", "ready")
        self.account("OKX", "ready")
        self.manager.client = client
        drained = threading.Thread(target=self.manager.drain, kwargs={"timeout": 0.2}, daemon=True)
        drained.start()
        deadline = time.monotonic() + 2
        while sorted(told) != ["BINANCE", "OKX"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(sorted(told), ["BINANCE", "OKX"])   # OKX was told while BINANCE had not answered
        release.set()
        drained.join(5)
        self.assertFalse(drained.is_alive())


class MemoryWarningTests(unittest.TestCase):
    """This computer's free memory is sampled for a warning; nothing is refused or stopped (ADR 0032)."""

    def setUp(self) -> None:
        from algorover.tradingd import server, supervisor

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.available: int | None = 8 * 1024 ** 3
        manager = supervisor.EngineManager(Path(temporary.name), "local", "sha256:test",
                                           spawn=lambda *_args, **_options: SimpleNamespace(poll=lambda: None))
        self.service = server.TradingService(Path(temporary.name), "local", "sha256:test", manager=manager,
                                             inhibitor=SimpleNamespace(), memory_reader=lambda: self.available)
        self.events: list[dict] = []
        self.service.add_listener(lambda message: self.events.append(message) if message["event_type"] == "service.memory_changed" else None)

    def sample(self, available: int | None) -> dict:
        self.available = available
        self.service._memory_sampled_at = float("-inf")
        self.service._update_memory()
        return self.service.status()["memory"]

    def test_low_memory_is_reported_and_clears_only_well_above_the_line(self) -> None:
        from algorover.platform.memory import CLEAR_BYTES, LOW_BYTES

        self.assertEqual(self.service.status()["memory"], {"available_bytes": None, "low": False})
        self.assertEqual(self.sample(8 * 1024 ** 3), {"available_bytes": 8 * 1024 ** 3, "low": False})
        self.assertEqual(self.events, [])
        self.assertTrue(self.sample(LOW_BYTES - 1)["low"])
        self.assertTrue(self.sample(LOW_BYTES + 1)["low"])        # between the two lines: still low
        self.assertEqual([event["payload"] for event in self.events],
                         [{"available_bytes": LOW_BYTES - 1, "low": True}, {"available_bytes": LOW_BYTES + 1, "low": True}])
        self.assertFalse(self.sample(CLEAR_BYTES)["low"])
        self.assertEqual(self.events[-1]["payload"], {"available_bytes": CLEAR_BYTES, "low": False})
        self.assertEqual(self.sample(None), {"available_bytes": None, "low": False})   # unreadable: no warning
        self.assertEqual(len(self.events), 3)

    def test_memory_is_read_at_most_once_per_interval(self) -> None:
        reads: list[int] = []
        self.service._memory_reader = lambda: reads.append(1) or 4 * 1024 ** 3
        for _ in range(5):
            self.service._update_memory()
        self.assertEqual(len(reads), 1)


class DegradedReasonTests(unittest.TestCase):
    """A degraded service says why (degraded_reasons), also when only the reasons change."""

    def setUp(self) -> None:
        from algorover.tradingd import server, supervisor
        from algorover.tradingd.power.inhibitor import PowerState

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.power_state = PowerState
        manager = supervisor.EngineManager(Path(temporary.name), "local", "sha256:test",
                                           spawn=lambda *_args, **_options: SimpleNamespace(poll=lambda: None))
        self.service = server.TradingService(Path(temporary.name), "local", "sha256:test", manager=manager,
                                             inhibitor=SimpleNamespace())
        self.service.state = "running"
        identity = AccountIdentity("local", "a" * 64, "OKX", "demo")
        self.key = identity.key
        self.slot = manager._slots[self.key] = EngineSlot(identity, state="running")
        self.events: list[dict] = []
        self.service.add_listener(lambda message: self.events.append(message["payload"])
                                  if message["event_type"] == "service.state_changed" else None)

    def test_each_cause_is_named_and_a_changed_cause_is_broadcast(self) -> None:
        self.assertEqual(self.service.status()["degraded_reasons"], [])
        self.service.power = self.power_state("unavailable", "inhibit_refused")
        self.service._changed()
        sleep = {"code": "sleep_prevention_unavailable"}
        self.assertEqual((self.events[-1]["state"], self.events[-1]["degraded_reasons"]), ("degraded", [sleep]))
        # Already degraded: an engine that starts crashing adds its reason, and that goes out too.
        self.slot.state = "crash_loop"
        self.service._changed()
        crash = {"code": "engine_crash_loop", "trading_account_key": self.key}
        self.assertEqual((self.events[-1]["state"], self.events[-1]["degraded_reasons"]), ("degraded", [sleep, crash]))
        self.service._changed()                        # nothing changed: not repeated
        self.assertEqual(len(self.events), 2)
        self.service.power = self.power_state("partial", "sleep_block_refused")
        self.slot.state = "unresponsive"
        self.service._changed()
        self.assertEqual(self.service.status()["degraded_reasons"],
                         [{"code": "sleep_prevention_partial"}, {"code": "engine_unresponsive", "trading_account_key": self.key}])
        self.service.power = self.power_state("active")
        self.slot.state = "running"
        self.service._changed()
        self.assertEqual((self.events[-1]["state"], self.events[-1]["degraded_reasons"]), ("running", []))


class LogsWithoutEngineTests(unittest.TestCase):
    """logs.tail is answered by the supervisor from the log files while the engine is not running."""

    def setUp(self) -> None:
        from algorover.tradingd import supervisor

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.forwarded: list[str] = []
        self.manager = supervisor.EngineManager(self.root, "local", "sha256:test",
                                                spawn=lambda *_: SimpleNamespace(poll=lambda: None))
        self.manager.forward = lambda key, name, arguments, idempotency_key: self.forwarded.append(name) or {"lines": []}
        self.manager.wait_running = lambda slot, timeout=0: self.fail("logs.tail must not wait for the engine")
        self.handler = SupervisorHandler(SimpleNamespace(manager=self.manager, environment="local"))
        identity = AccountIdentity("local", "a" * 64, "OKX", "demo")
        self.key = identity.key
        self.slot = self.manager._slots[self.key] = EngineSlot(identity, state="crash_loop")
        logs = account_directory(self.root, self.key) / "logs"
        logs.mkdir(parents=True)
        (logs / "engine-output.log").write_text("Traceback (most recent call last):\nImportError: boom\n")
        (logs / "algorover-2026-10-07-p1.log").write_text("\n".join(json.dumps(item) for item in (
            {"timestamp": "2026-10-07T10:00:00.000Z", "level": "ERROR", "message": "instance si_one failed"},
            {"timestamp": "2026-10-07T10:00:01.000Z", "level": "INFO", "message": "trading engine started"},
        )) + "\n")

    def tail(self, **arguments):
        return self.handler.handle_request(None, {"trading_account_key": self.key, "name": "logs.tail",
                                                  "arguments": arguments, "idempotency_key": None})

    def test_a_crashed_engine_still_answers_with_its_process_output(self) -> None:
        for state in ("crash_loop", "backoff", "starting", "unresponsive", "stopped"):
            with self.subTest(state=state):
                self.slot.state = state
                result = self.tail(lines=50, include_process_output=True)
                self.assertEqual([entry["text"] for entry in result["lines"]],
                                 ["instance si_one failed", "trading engine started"])
                self.assertEqual(result["process_output"],
                                 {"lines": ["Traceback (most recent call last):", "ImportError: boom"], "truncated": False})
        self.assertEqual(self.forwarded, [])

    def test_instance_filter_matches_the_instance_id_and_output_is_opt_in(self) -> None:
        result = self.tail(instance_id="si_one")
        self.assertEqual([entry["text"] for entry in result["lines"]], ["instance si_one failed"])
        self.assertNotIn("process_output", result)

    def test_a_running_engine_answers_itself(self) -> None:
        self.slot.state = "running"
        self.tail(include_process_output=True)
        self.assertEqual(self.forwarded, ["logs.tail"])


class PowerTests(unittest.TestCase):
    def test_suspend_is_detected_from_clock_divergence(self) -> None:
        clocks = {"stopped": 100.0, "running": 1000.0}
        seen = []
        detector = SuspendDetector(seen.append, clocks=(lambda: clocks["stopped"], lambda: clocks["running"]))
        clocks["stopped"] += 1
        clocks["running"] += 1
        self.assertIsNone(detector.check())
        clocks["stopped"] += 1
        clocks["running"] += 3601  # an hour suspended
        self.assertAlmostEqual(detector.check(), 3600)
        self.assertEqual(len(seen), 1)

    def test_linux_inhibitor_falls_back_to_idle_when_sleep_block_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "systemd-inhibit"
            fake.write_text("#!/bin/sh\ncase \"$1\" in --what=idle:sleep) exit 1;; esac\nexec sleep 60\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            inhibitor = LinuxInhibitor(str(fake))
            state = inhibitor.acquire("test")
            self.assertEqual((state.inhibit, state.reason, state.platform_detail), ("partial", "sleep_block_refused",
                                                                                   {"what": "idle"}))
            self.assertEqual(inhibitor.state().inhibit, "partial")
            self.assertEqual(inhibitor.release().inhibit, "inactive")
            missing = LinuxInhibitor(str(Path(directory) / "absent"))
            self.assertEqual(missing.acquire("test").inhibit, "unavailable")

    def test_linux_inhibitor_backs_off_after_a_refusal(self) -> None:
        """P29: a refused inhibitor is not respawned on every monitor tick."""
        with tempfile.TemporaryDirectory() as directory:
            calls = Path(directory) / "calls"
            fake = Path(directory) / "systemd-inhibit"
            fake.write_text(f"#!/bin/sh\necho \"$1\" >> {calls}\nexit 1\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            inhibitor = LinuxInhibitor(str(fake))
            for _ in range(10):
                state = inhibitor.acquire("test")
                self.assertEqual((state.inhibit, state.reason), ("unavailable", "inhibit_refused"))
            self.assertLessEqual(len(calls.read_text().splitlines()), 2)
            # Releasing (no work any more) clears the backoff: the next work tries at once.
            inhibitor.release()
            inhibitor.acquire("test")
            self.assertEqual(len(calls.read_text().splitlines()), 4)

    def test_trading_service_passes_the_system_proxy_to_its_engines(self) -> None:
        """Engines reach the exchange; a production install behind a system proxy must use it (like the Host)."""
        from algorover_core import proxy
        from algorover.tradingd.__main__ import apply_system_proxy

        clean = {name: "" for name in (*proxy.EXPLICIT_PROXIES, "ALGOROVER_PROXY_MODE", proxy.SYSTEM_PROXY_VARIABLE)}
        with patch.dict(os.environ, clean), patch.object(proxy, "system_http_proxy", return_value="http://127.0.0.1:7890"):
            apply_system_proxy()
            self.assertEqual(os.environ[proxy.SYSTEM_PROXY_VARIABLE], "http://127.0.0.1:7890")

    def test_settings_default_to_preventing_sleep_and_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(Path(directory))
            self.assertTrue(settings.get()["prevent_sleep"])
            self.assertFalse(settings.update({"prevent_sleep": False})["prevent_sleep"])
            self.assertFalse(Settings(Path(directory)).get()["prevent_sleep"])
            for bad in ({"prevent_sleep": "no"}, {"unknown": True}):
                with self.assertRaises(ProtocolError):
                    settings.update(bad)

    def test_never_used_account_answers_without_an_engine(self) -> None:
        key = "ta_" + "0" * 32
        self.assertEqual(_absent_account(key, "state.snapshot")["engine"]["state"], "standby")
        self.assertEqual(_absent_account(key, "orders.list")["items"], [])
        with self.assertRaises(ProtocolError):
            _absent_account(key, "instance.set_desired")


class CrashLoopTests(unittest.TestCase):
    def test_five_crashes_within_a_minute_stop_automatic_restarts(self) -> None:
        """C4."""
        from algorover_core.trading.accounts import AccountIdentity
        from algorover.tradingd import supervisor

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(supervisor, "RESTART_BACKOFF", (0.05,)), \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            root = Path(directory)
            ensure_auth_token(root)
            spawned = []

            def spawn(state_root, key, runtime_id):
                process = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
                spawned.append(process)
                return process

            changes = []
            manager = supervisor.EngineManager(root, "local", "sha256:test", spawn=spawn,
                                               on_change=lambda: changes.append(1))
            slot = manager.ensure(AccountIdentity("local", "d" * 64, "BINANCE", "demo"))
            deadline = time.monotonic() + 20
            while slot.state != "crash_loop" and time.monotonic() < deadline:
                manager.monitor_once()
                time.sleep(0.05)
            self.assertEqual(slot.state, "crash_loop")
            self.assertEqual(len(spawned), supervisor.CRASH_LOOP_COUNT)
            time.sleep(0.3)
            manager.monitor_once()
            self.assertEqual(len(spawned), supervisor.CRASH_LOOP_COUNT)  # no automatic restart any more
            manager.restart(slot.key)  # engine.restart: the user retries
            self.assertEqual(len(spawned), supervisor.CRASH_LOOP_COUNT + 1)
            self.assertEqual(slot.state, "starting")
            for process in spawned:
                process.wait(10)

    def _clocked_manager(self, clock: list[float], runs: list[float]):
        """A manager whose engines exit with code 1 after ``runs[i]`` seconds of the fake clock."""
        from algorover.tradingd import supervisor

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        spawned = []

        def spawn(state_root, key, runtime_id):
            started, run = clock[0], runs[min(len(spawned), len(runs) - 1)]
            spawned.append(started)
            return SimpleNamespace(poll=lambda: 1 if clock[0] - started >= run else None)

        manager = supervisor.EngineManager(Path(directory.name), "local", "sha256:test", spawn=spawn)
        manager._probe = lambda slot, now: None  # never answers: only exits matter here
        return manager, spawned

    def _run_until(self, manager, slot, clock: list[float], state: str, limit: float = 3600.0) -> None:
        end = clock[0] + limit
        while slot.state != state and clock[0] < end:
            clock[0] += 0.5
            manager.monitor_once()

    def test_an_engine_crashing_soon_after_each_start_reaches_crash_loop(self) -> None:
        """P17: an engine that dies 12 s after every start is not restarted forever."""
        from algorover.tradingd import supervisor

        clock = [1000.0]
        with patch.object(supervisor, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep)):
            manager, spawned = self._clocked_manager(clock, [12.0])
            slot = manager.ensure(AccountIdentity("local", "f" * 64, "BINANCE", "demo"))
            self._run_until(manager, slot, clock, "backoff")
            self.assertEqual((slot.unstable_crashes, slot.next_start - clock[0]), (1, 1.0))  # first restart after 1 s
            self._run_until(manager, slot, clock, "crash_loop")
            self.assertEqual(slot.state, "crash_loop")
            self.assertEqual(len(spawned), supervisor.CRASH_LOOP_COUNT)
            clock[0] += 3600
            manager.monitor_once()
            self.assertEqual(len(spawned), supervisor.CRASH_LOOP_COUNT)
            manager.restart(slot.key)
            self.assertEqual((slot.state, slot.unstable_crashes, len(slot.crashes)), ("starting", 0, 0))

    def test_a_crash_after_a_stable_run_resets_the_count(self) -> None:
        from algorover.tradingd import supervisor

        clock = [1000.0]
        with patch.object(supervisor, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep)):
            manager, spawned = self._clocked_manager(clock, [12.0, 12.0, 12.0, 12.0, 700.0, 12.0])
            slot = manager.ensure(AccountIdentity("local", "f" * 64, "BINANCE", "demo"))
            for count in range(1, 5):
                self._run_until(manager, slot, clock, "starting")
                self._run_until(manager, slot, clock, "backoff")
                self.assertEqual(slot.unstable_crashes, count)
            self.assertEqual(slot.next_start - clock[0], supervisor.RESTART_BACKOFF[3])
            self._run_until(manager, slot, clock, "starting")
            self._run_until(manager, slot, clock, "backoff")  # this run lasted 700 s
            self.assertEqual((slot.unstable_crashes, len(slot.crashes), slot.next_start - clock[0]), (0, 1, 1.0))
            self.assertEqual(len(spawned), 5)


class ForwardFailureTests(unittest.TestCase):
    """A busy engine connection is reported as busy; only an unreachable engine is suspected."""

    def _forward(self, error: ProtocolError) -> tuple[ProtocolError, EngineSlot]:
        from algorover.tradingd import supervisor

        manager = supervisor.EngineManager(Path(tempfile.gettempdir()), "local", "sha256:test", spawn=lambda *_: None)
        slot = EngineSlot(AccountIdentity("local", "e" * 64, "BINANCE", "demo"), state="running")

        def request(*_args, **_kwargs):
            raise error

        slot.client = SimpleNamespace(request=request)
        manager._slots[slot.key] = slot
        with self.assertRaises(ProtocolError) as raised:
            manager.forward(slot.key, "state.snapshot", {}, None)
        return raised.exception, slot

    def test_busy_connections_pass_through_without_suspecting_the_engine(self) -> None:
        error, slot = self._forward(ProtocolError("trading_service_busy", "every request connection is in use"))
        self.assertEqual(error.code, "trading_service_busy")
        self.assertIsNone(slot.suspect_since)

    def test_an_unreachable_engine_is_unavailable_and_suspected(self) -> None:
        error, slot = self._forward(ProtocolError("trading_service_unavailable", "TimeoutError", {"delivery": "sent"}))
        self.assertEqual(error.code, "engine_unavailable")
        self.assertEqual(error.parameters, {"process": "running", "delivery": "sent"})
        self.assertIsNotNone(slot.suspect_since)
        error, _slot = self._forward(ProtocolError("trading_service_unavailable", "service is not reachable",
                                                   {"delivery": "not_sent"}))
        self.assertEqual(error.parameters["delivery"], "not_sent")
        error, _slot = self._forward(ProtocolError("trading_service_unavailable", "EOFError"))
        self.assertEqual(error.parameters["delivery"], "sent")  # unknown delivery is treated as sent

    def test_a_slot_that_is_not_running_was_not_sent_anything(self) -> None:
        from algorover.tradingd import supervisor

        manager = supervisor.EngineManager(Path(tempfile.gettempdir()), "local", "sha256:test", spawn=lambda *_: None)
        slot = EngineSlot(AccountIdentity("local", "e" * 64, "BINANCE", "demo"), state="backoff")
        manager._slots[slot.key] = slot
        with self.assertRaises(ProtocolError) as raised:
            manager.forward(slot.key, "instance.start", {}, "k" * 16)
        self.assertEqual((raised.exception.code, raised.exception.parameters),
                         ("engine_unavailable", {"process": "backoff", "delivery": "not_sent"}))
        with self.assertRaises(ProtocolError) as waited:
            manager.wait_running(slot, timeout=0.1)
        self.assertEqual(waited.exception.parameters, {"process": "backoff", "delivery": "not_sent"})

    @unittest.skipIf(os.name == "nt" or transport_family() == "AF_INET", "Unix socket transport")
    def test_an_engine_that_dies_after_receiving_a_request_is_reported_as_sent(self) -> None:
        """P9: the engine got the command and vanished before answering; the outcome is unknown."""
        from algorover_core.trading.endpoints import engine_address
        from algorover_core.trading.transport import TransportServer
        from algorover.tradingd import supervisor

        with tempfile.TemporaryDirectory(dir="/tmp") as directory, \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            root = Path(directory)
            token = ensure_auth_token(root)
            identity = AccountIdentity("local", "e" * 64, "BINANCE", "demo")
            received = threading.Event()

            class Dying:
                def welcome(self, session):
                    return protocol.welcome(environment="local", runtime_id="sha256:test", read_only=False,
                                            capabilities={}, service={"state": "running"})

                def handle_request(self, session, message):
                    received.set()
                    server.close()  # the engine goes away with the request in hand
                    time.sleep(0.5)
                    return {}

                def handle_subscribe(self, session, message, send):
                    session.closed.wait()

            address = engine_address("local", identity.key)
            Path(address).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            server = TransportServer(address, "AF_UNIX", token, Dying(), environment="local")
            server.start()
            self.addCleanup(server.close)
            manager = supervisor.EngineManager(root, "local", "sha256:test", spawn=lambda *_: None)
            slot = EngineSlot(identity, state="running")
            manager._slots[slot.key] = slot
            with self.assertRaises(ProtocolError) as raised:
                manager.forward(slot.key, "instance.start", {}, "k" * 16)
            self.assertTrue(received.is_set())
            self.assertEqual((raised.exception.code, raised.exception.parameters["delivery"]),
                             ("engine_unavailable", "sent"))
            self.assertIsNotNone(slot.suspect_since)
            manager.client(slot).close()


class WatcherTests(unittest.TestCase):
    def test_an_engine_answering_again_keeps_a_single_watcher(self) -> None:
        """P27: unresponsive -> running must not start a second state watcher."""
        from algorover.tradingd import supervisor

        with tempfile.TemporaryDirectory(dir="/tmp") as directory, \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
            root = Path(directory)
            ensure_auth_token(root)
            manager = supervisor.EngineManager(root, "local", "sha256:test", spawn=lambda *_: None)
            slot = EngineSlot(AccountIdentity("local", "c" * 64, "BINANCE", "demo"), state="starting")
            manager._slots[slot.key] = slot
            manager._probe = lambda slot, now: True
            self.addCleanup(lambda: (slot.stop_watch.set(), slot.watcher and slot.watcher.join(5)))
            manager._check_started(slot, time.monotonic())
            first = slot.watcher
            self.assertEqual(slot.state, "running")
            slot.state = "unresponsive"
            manager._check_started(slot, time.monotonic())
            self.assertEqual(slot.state, "running")
            self.assertIs(slot.watcher, first)
            name = f"tradingd-watch-{slot.key[:10]}"
            self.assertEqual(len([t for t in threading.enumerate() if t.name == name and t.is_alive()]), 1)
            # After an exit the watcher is stopped, so the next start watches again.
            slot.stop_watch.set()
            first.join(5)
            slot.state = "starting"
            manager._check_started(slot, time.monotonic())
            self.assertIsNot(slot.watcher, first)
            self.assertTrue(slot.watcher.is_alive())


class HandshakeTests(unittest.TestCase):
    """The supervisor probes an engine with ``engine.get`` (protocol 1.9): its cost does not grow with
    the account's instance history the way ``state.snapshot`` did (300 stopped instances took > 5 s)."""

    def _probe(self, answers: dict) -> tuple[bool, list[str]]:
        from algorover.tradingd import supervisor

        manager = supervisor.EngineManager(Path(tempfile.gettempdir()), "local", "sha256:test", spawn=lambda *_: None)
        slot = EngineSlot(AccountIdentity("local", "f" * 64, "BINANCE", "demo"), state="starting")
        asked: list[str] = []

        def request(name, **_kwargs):
            asked.append(name)
            answer = answers[name]
            if isinstance(answer, ProtocolError):
                raise answer
            return answer

        slot.client = SimpleNamespace(request=request)
        return manager._handshake(slot), asked

    def test_the_handshake_asks_for_the_engine_state_only(self) -> None:
        answered, asked = self._probe({"engine.get": {"engine": {"state": "ready"}, "seq": 7}})
        self.assertEqual((answered, asked), (True, ["engine.get"]))

    def test_an_engine_of_the_previous_release_answers_with_its_snapshot(self) -> None:
        # Left running after a drain that timed out and adopted by this supervisor.
        answered, asked = self._probe({"engine.get": ProtocolError("unknown_request", "engine.get"),
                                       "state.snapshot": {"engine": {"state": "ready"}, "seq": 7}})
        self.assertEqual((answered, asked), (True, ["engine.get", "state.snapshot"]))

    def test_an_engine_that_does_not_answer_fails_the_handshake(self) -> None:
        answered, asked = self._probe({"engine.get": ProtocolError("trading_service_unavailable", "timed out")})
        self.assertEqual((answered, asked), (False, ["engine.get"]))


def _engine_processes(key: str) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if "sim_engine.py" in command and key in command:
                found.append(int(entry.name))
    return found


@unittest.skipUnless(sys.platform.startswith("linux"), "process discovery for the test uses /proc")
class SupervisorEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "run").mkdir()
        patcher = patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root / "run"), "ALGOROVER_HOME": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.venue = SimVenueState(self.root / "venue.json")
        self.venue.reset()
        self.account_ref = secrets.token_hex(32)
        self.key = trading_account_key("local", self.account_ref, "BINANCE", "demo")
        self.supervisor: subprocess.Popen | None = None
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        if self.supervisor is not None and self.supervisor.poll() is None:
            self.supervisor.kill()
            self.supervisor.wait(10)
        for pid in _engine_processes(self.key):
            os.kill(pid, signal.SIGKILL)

    def start_supervisor(self) -> None:
        log = open(self.root / "tradingd.log", "ab")
        self.supervisor = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "support" / "sim_tradingd.py"), "--venue-state", str(self.venue.path)],
            env={**os.environ, "ALGOROVER_SIM_OBSERVE": str(self.root / "observe.jsonl")},
            stdout=log, stderr=subprocess.STDOUT)
        log.close()
        self.client = TradingClient(supervisor_address("local", self.root), transport_family(), ensure_auth_token(self.root),
                                    environment="local", client_name="host-live", runtime_id="sha256:test")
        self.wait(self._reachable, 30, "supervisor")

    def _reachable(self) -> bool:
        if self.supervisor.poll() is not None:
            raise AssertionError((self.root / "tradingd.log").read_text()[-3000:])
        try:
            self.client.request("service.status", timeout=5)
            return True
        except ProtocolError:
            return False

    def inhibit(self) -> str | None:
        """The recording sleep inhibitor's state; None until it first changes (the file is replaced whole)."""
        try:
            return json.loads((self.root / "power.json").read_text())["inhibit"]
        except FileNotFoundError:
            return None

    def wait(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return
            except ProtocolError:
                pass
            time.sleep(0.2)
        logs = "\n".join(path.read_text(errors="replace")[-2000:] for path in self.root.glob("*.log"))
        raise AssertionError(f"timed out waiting for {what}\n{logs}")

    def request(self, name: str, *, account: str | None = None, **arguments):
        if name == "instance.prepare" or (name == "instance.set_desired" and arguments.get("desired") == "running"):
            arguments.setdefault("strategy_entitlement", OPEN_ENTITLEMENT)  # the simulated strategy is open
        key = (account or self.key) if name in protocol.ACCOUNT_SCOPED or name == "engine.restart" else None
        idempotency = "k-" + secrets.token_hex(10) if name in protocol.COMMANDS else None
        return self.client.request(name, trading_account_key=key, arguments=arguments, idempotency_key=idempotency,
                                   timeout=90)

    def actual(self, instance_id: str, account: str | None = None) -> str:
        instance = next(i for i in self.request("state.snapshot", account=account)["instances"] if i["instance_id"] == instance_id)
        return instance["actual"]["state"]

    def test_two_trading_accounts_trade_at_once_and_neither_affects_the_other(self) -> None:
        """ADR 0032: a second trading account deploys while the first trades; stopping it, and killing its
        engine, leave the first one's engine and instance exactly as they were."""
        self.start_supervisor()
        self.assertEqual(self.request("service.status")["memory"]["low"], False)
        prepared = self.request("instance.prepare", mode="demo", venue="BINANCE", account_ref=self.account_ref)["result"]
        first = self.request("instance.start", prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.wait(lambda: self.actual(first) == "running", 60, "running instance")
        other = trading_account_key("local", self.account_ref, "BINANCE", "live")
        self.addCleanup(lambda: [os.kill(pid, signal.SIGKILL) for pid in _engine_processes(other)])
        SimVenueState(self.root / f"venue-{other}.json").reset()   # the other account's own exchange account
        # No waiting for the first account: prepared and started while it trades.
        prepared = self.request("instance.prepare", account=other, mode="live", venue="BINANCE",
                                account_ref=self.account_ref)["result"]
        second = self.request("instance.start", account=other, prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.wait(lambda: self.actual(second, other) == "running", 60, "instance on the other trading account")
        # Both engines hold a node at the same time (the supervisor learns each phase from the engine's events).
        self.wait(lambda: {engine["trading_account_key"]: (engine["engine"] or {}).get("state")
                           for engine in self.request("service.status")["engines"]} == {self.key: "ready", other: "ready"},
                  20, "both engines ready at once")

        def first_account() -> tuple[str, str, str | None, list[int]]:
            engine = self.request("state.snapshot")["engine"]
            return self.actual(first), engine["state"], engine["since"], _engine_processes(self.key)

        before = first_account()
        self.assertEqual(before[:2], ("running", "ready"))
        # Stop and flatten the other account: the first one's node is not rebuilt (its phase never changed).
        self.request("instance.set_desired", account=other, instance_id=second, desired="stopped", stop_policy="flatten")
        self.wait(lambda: self.actual(second, other) == "stopped", 60, "stopped instance on the other account")
        self.assertEqual(first_account(), before)
        # kill -9 the other account's engine: it is restarted; the first account does not notice.
        killed = _engine_processes(other)
        for pid in killed:
            os.kill(pid, signal.SIGKILL)
        self.wait(lambda: (now := _engine_processes(other)) and not set(now) & set(killed)
                  and self.request("state.snapshot", account=other)["engine"]["state"] in {"standby", "ready"}, 30,
                  "the killed engine restarted")
        self.assertEqual(first_account(), before)
        # The first account keeps trading and can still be stopped on its own.
        self.request("instance.set_desired", instance_id=first, desired="stopped", stop_policy="flatten")
        self.wait(lambda: self.actual(first) == "stopped", 60, "stopped instance")

    def test_first_use_forwarding_events_supervisor_crash_engine_crash_and_drain(self) -> None:
        self.start_supervisor()
        self.assertEqual(self.request("service.status")["engines"], [])
        self.assertEqual(self.request("state.snapshot")["engine"]["state"], "standby")

        # First use creates the trading account and its engine (05 section 4.7).
        prepared = self.request("instance.prepare", mode="demo", venue="BINANCE", account_ref=self.account_ref)["result"]
        instance_id = self.request("instance.start", prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.wait(lambda: self.actual(instance_id) == "running", 60, "running instance")

        # Subscription through the supervisor relays engine events and service events.
        messages: list[dict] = []
        stop = threading.Event()
        subscriber = TradingClient(supervisor_address("local", self.root), transport_family(), ensure_auth_token(self.root),
                                   environment="local", client_name="host-live", runtime_id="sha256:test")
        threading.Thread(target=subscriber.subscribe, args=({self.key: 0}, messages.append, stop), daemon=True).start()
        self.wait(lambda: any(m.get("type") == "event" and m["event_type"] == "instance.state_changed"
                              and m["payload"]["actual"]["state"] == "running" for m in list(messages)), 20, "relayed event")
        self.assertTrue(any(m.get("type") == "service_event" for m in messages))
        self.wait(lambda: self.inhibit() == "active", 20, "sleep prevented")

        # Supervisor SIGKILL: the engine keeps trading and is adopted by the next supervisor.
        self.supervisor.kill()
        self.supervisor.wait(10)
        stop.set()
        self.assertFalse(lock_is_free(account_lock_path(account_directory(self.root, self.key))))
        pids = _engine_processes(self.key)
        self.assertEqual(len(pids), 1)
        self.start_supervisor()
        self.wait(lambda: self.request("service.status")["engines"][0]["process"] == "running", 40, "adopted engine")
        self.assertEqual(_engine_processes(self.key), pids)
        self.assertEqual(self.actual(instance_id), "running")

        # Engine SIGKILL: the supervisor notices through the lock and restarts it; the
        # instance resumes automatically.
        os.kill(pids[0], signal.SIGKILL)
        self.wait(lambda: _engine_processes(self.key) and _engine_processes(self.key) != pids, 30, "engine restarted")
        self.wait(lambda: self.actual(instance_id) == "running", 60, "instance resumed after engine crash")
        self.assertEqual(len([o for o in self.venue.read()["orders"].values() if o["type"] == "LIMIT"]), 1)

        # F2: once no account has open work, sleep prevention is released.
        self.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="keep")
        self.wait(lambda: self.actual(instance_id) == "stopped", 60, "stopped instance")
        self.wait(lambda: self.inhibit() == "inactive", 30,
                  "sleep prevention released")

        # Drain: engines exit, desired state kept, supervisor exits 0.
        self.request("service.drain")
        self.assertEqual(self.supervisor.wait(120), 0)
        self.assertTrue(lock_is_free(account_lock_path(account_directory(self.root, self.key))))
        self.assertEqual(_engine_processes(self.key), [])


    def control(self, *arguments: str) -> tuple[int, dict]:
        completed = subprocess.run([sys.executable, "-B", "-m", "algorover.tradingd", "--environment", "local", *arguments],
                                   capture_output=True, text=True, timeout=240, env=os.environ)
        return completed.returncode, json.loads(completed.stdout.strip().splitlines()[-1])

    def test_upgrade_drain_parks_engines_until_the_readiness_gate_resumes_them(self) -> None:
        """design/11 section 3 steps 4-8 through the command line bootstrap runs (D45)."""
        self.assertEqual(self.control("--status")[1]["running"], False)
        self.start_supervisor()
        prepared = self.request("instance.prepare", mode="demo", venue="BINANCE", account_ref=self.account_ref)["result"]
        instance_id = self.request("instance.start", prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.wait(lambda: self.actual(instance_id) == "running", 60, "running instance")
        code, status = self.control("--status")
        self.assertEqual((code, status["running"], status["work_open"]), (0, True, True))

        code, drained = self.control("--drain", "--hold-upgrade")
        self.assertEqual((code, drained["result"]), (0, "drained"))
        self.assertEqual(self.supervisor.wait(30), 0)
        self.assertEqual(_engine_processes(self.key), [])

        # The next start (the new Runtime) keeps every engine parked until the gate passes.
        self.start_supervisor()
        self.wait(lambda: self.request("state.snapshot")["engine"]["reason"] == {"code": "upgrade_pending", "parameters": {}},
                  40, "engine parked for the upgrade")
        self.assertNotEqual(self.actual(instance_id), "running")
        code, resumed = self.control("--resume-after-upgrade", "--wait", "60")
        self.assertEqual((code, resumed["result"]), (0, "resumed"))
        self.wait(lambda: self.actual(instance_id) == "running", 60, "instance resumed after the upgrade")
        self.assertEqual(self.control("--resume-after-upgrade", "--wait", "5")[1]["result"], "not_held")

    def test_frozen_engine_is_reported_unresponsive_and_recovers_when_it_answers(self) -> None:
        """C9: the lock is held but the engine does not answer; never killed by process id."""
        self.start_supervisor()
        prepared = self.request("instance.prepare", mode="demo", venue="BINANCE", account_ref=self.account_ref)["result"]
        instance_id = self.request("instance.start", prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]
        self.wait(lambda: self.actual(instance_id) == "running", 60, "running instance")
        pid = _engine_processes(self.key)[0]
        os.kill(pid, signal.SIGSTOP)
        self.addCleanup(lambda: os.kill(pid, signal.SIGCONT) if pid in _engine_processes(self.key) else None)
        self.supervisor.kill()
        self.supervisor.wait(10)
        self.start_supervisor()
        self.wait(lambda: self.request("service.status")["engines"][0]["process"] == "unresponsive", 30, "unresponsive")
        status = self.request("service.status")
        self.assertEqual(status["state"], "degraded")
        # Restarting the whole service (trading.service.restart, D43) is the only way to replace it.
        self.assertEqual([a["action"] for a in status["engines"][0]["actions"]],
                         ["restart_trading_service", "view_diagnostics"])
        self.assertEqual(_engine_processes(self.key), [pid])  # not killed
        os.kill(pid, signal.SIGCONT)
        self.wait(lambda: self.request("service.status")["engines"][0]["process"] == "running", 30, "answers again")
        self.assertEqual(self.actual(instance_id), "running")

if __name__ == "__main__":
    unittest.main()
