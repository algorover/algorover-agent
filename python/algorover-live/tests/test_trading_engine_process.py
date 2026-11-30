"""End-to-end: the real engine process (journal, controller, protocol endpoint, Nautilus
node, intent gateway) against the file-backed simulated venue, including SIGKILL crashes.

Each test starts ``support/sim_engine.py`` as a subprocess and talks to it only through
the trading protocol, like the supervisor does.
"""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from algorover_core.trading import protocol
from entitlement_fixtures import open_entitlement
from algorover_core.trading.endpoints import engine_address, ensure_auth_token, transport_family
from algorover_core.trading.protocol import ProtocolError
from algorover_core.trading.transport import TradingClient

from support.sim_venue import INSTRUMENT_ID, SimVenueState

HERE = Path(__file__).resolve().parent


OPEN_ENTITLEMENT = open_entitlement("sim-entry")

class EngineHarness:
    def __init__(self, root: Path) -> None:
        from algorover_core.trading.accounts import AccountIdentity, write_account_identity

        self.root = root
        self.identity = AccountIdentity("local", secrets.token_hex(32), "BINANCE", "demo")
        self.key = self.identity.key
        write_account_identity(root, self.identity)
        self.venue = SimVenueState(root / "venue.json")
        self.venue.reset()
        self.observations = root / "observe.jsonl"
        self.commands = root / "commands.jsonl"
        self.process: subprocess.Popen | None = None
        self.client: TradingClient | None = None
        self.runs = 0

    def start(self) -> None:
        self.runs += 1
        log = open(self.root / f"engine-{self.runs}.log", "wb")
        environment = {**os.environ, "ALGOROVER_HOME": str(self.root), "ALGOROVER_SIM_OBSERVE": str(self.observations),
                       "ALGOROVER_SIM_COMMANDS": str(self.commands)}
        self.process = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "support" / "sim_engine.py"), "--key", self.key,
             "--venue-state", str(self.venue.path), "--fast"],
            env=environment, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        self.client = TradingClient(engine_address("local", self.key, self.root), transport_family(), ensure_auth_token(self.root),
                                    environment="local", client_name="test", runtime_id="sha256:test")
        self.wait(lambda: self._reachable(), 60, "engine endpoint")

    def _reachable(self) -> bool:
        if self.process.poll() is not None:
            raise AssertionError(f"engine exited with {self.process.returncode}: {self.log_tail()}")
        try:
            self.snapshot()
            return True
        except ProtocolError:
            return False

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(10)
        self.client.close()

    def drain(self) -> int:
        self.client.request("service.drain", idempotency_key="drain-" + secrets.token_hex(8))
        code = self.process.wait(60)
        self.client.close()
        return code

    def log_tail(self) -> str:
        path = self.root / f"engine-{self.runs}.log"
        return path.read_text(errors="replace")[-4000:] if path.exists() else ""

    def request(self, name: str, **arguments):
        if name == "instance.prepare" or (name == "instance.set_desired" and arguments.get("desired") == "running"):
            arguments.setdefault("strategy_entitlement", OPEN_ENTITLEMENT)  # the simulated strategy is open
        key = None if name.startswith("service.") else self.key
        idempotency = "k-" + secrets.token_hex(10) if name in protocol.COMMANDS else None
        return self.client.request(name, trading_account_key=key, arguments=arguments, idempotency_key=idempotency,
                                   timeout=30)

    def snapshot(self) -> dict:
        return self.client.request("state.snapshot", trading_account_key=self.key, timeout=5)

    def deploy(self, **arguments) -> str:
        prepared = self.request("instance.prepare", mode="demo", venue="BINANCE",
                                account_ref=self.identity.account_ref, **arguments)["result"]
        return self.request("instance.start", prepared_ref=prepared["prepared_ref"])["result"]["instance_id"]

    def instance(self, instance_id: str) -> dict:
        return next(item for item in self.snapshot()["instances"] if item["instance_id"] == instance_id)

    def actual(self, instance_id: str) -> tuple[str, str | None]:
        actual = self.instance(instance_id)["actual"]
        return actual["state"], (actual.get("reason") or {}).get("code")

    def exposure(self, instrument_id: str = INSTRUMENT_ID) -> dict | None:
        return next((item for item in self.snapshot()["exposures"] if item["instrument_id"] == instrument_id), None)

    def wait(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.2)
        raise AssertionError(f"timed out waiting for {what}; log:\n{self.log_tail()}")

    def wait_actual(self, instance_id: str, state: str, reason: str | None = None, timeout: float = 45) -> None:
        self.wait(lambda: self.actual(instance_id) == (state, reason) if reason is not None
                  else self.actual(instance_id)[0] == state, timeout, f"{instance_id} {state}/{reason}")

    def observed(self, event: str) -> list[dict]:
        if not self.observations.exists():
            return []
        return [item for item in map(json.loads, self.observations.read_text().splitlines()) if item["event"] == event]

    def venue_orders(self) -> list[dict]:
        return list(self.venue.read()["orders"].values())

    def venue_position(self, instrument_id: str = INSTRUMENT_ID) -> Decimal:
        return Decimal(self.venue.read()["positions"].get(instrument_id, {"qty": "0"})["qty"])

    def order(self, instrument_id: str, side: str, quantity: str, reduce_only: bool = False) -> None:
        """Make ``BasketStrategy`` place a market order (it polls the commands file)."""
        with self.commands.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"instrument_id": instrument_id, "side": side, "quantity": quantity,
                                     "reduce_only": reduce_only}) + "\n")

    def all_event_types(self) -> set[str]:
        types, since = set(), 0
        while True:
            page = self.request("events.list", since_seq=since, limit=500)
            types.update(item["type"] for item in page["events"])
            if not page["events"]:
                return types
            since = page["last_seq"]


class EngineProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        run = root / "run"
        run.mkdir()
        patcher = patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(run), "ALGOROVER_HOME": str(root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.harness = EngineHarness(root)
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        process = self.harness.process
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(10)

    def test_a_cursor_past_the_journal_gets_a_resync_to_its_end(self) -> None:
        """After archive and rebind the journal restarts; old cursors must start over (not wait forever)."""
        import threading

        h = self.harness
        h.start()
        last = h.request("state.snapshot")["seq"]
        messages: list[dict] = []
        stop = threading.Event()
        subscriber = TradingClient(engine_address("local", h.key, h.root), transport_family(), ensure_auth_token(h.root),
                                   environment="local", client_name="test-sub", runtime_id="sha256:test")
        threading.Thread(target=subscriber.subscribe, args=({h.key: last + 10_000}, messages.append, stop), daemon=True).start()
        h.wait(lambda: any(m.get("type") == "resync" for m in list(messages)), 20, "resync")
        stop.set()
        resync = next(m for m in messages if m.get("type") == "resync")
        self.assertEqual((resync["reason"], resync["last_seq"]), ("journal_replaced", last))

    def test_crash_recovery_stop_keep_resume_and_flatten(self) -> None:
        h = self.harness
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "running")
        h.wait(lambda: (h.exposure() or {}).get("state") == "owned" and Decimal(h.exposure()["position_qty"]) == Decimal("0.005"),
               20, "owned exposure")
        orders = h.venue_orders()
        self.assertEqual(sorted(o["type"] for o in orders), ["LIMIT", "MARKET"])

        # The money view (D53): the open position with its entry price, fill details, balances.
        h.wait(lambda: h.request("market.view")["positions"], 20, "market positions")
        market = h.request("market.view")
        self.assertTrue(market["node_running"])
        position = market["positions"][0]
        self.assertEqual((position["instance_id"], position["side"], Decimal(position["quantity"])),
                         (instance_id, "LONG", Decimal("0.005")))
        self.assertIsNotNone(position["avg_px_open"])
        self.assertIsNotNone(position["ts_opened"])
        # The strategy's own log lines (D55): its node lines carry the instance's short code.
        logs = h.request("logs.tail", instance_id=instance_id, lines=100)["lines"]
        self.assertTrue(logs)
        self.assertTrue(all(entry["source"] in {"engine", "node"} for entry in logs))
        self.assertTrue(any("EntryStrategy" in entry["text"] for entry in logs), logs[-5:])
        self.assertGreaterEqual(len(h.request("logs.tail", lines=100)["lines"]), len(logs))
        fill = h.request("fills.list")["items"][0]
        self.assertEqual(fill["order_type"], "MARKET")
        self.assertIn(fill["liquidity_side"], {"MAKER", "TAKER", "NO_LIQUIDITY_SIDE"})

        # SIGKILL the engine; the restart must recover without a second entry (07 section 2).
        h.kill()
        h.start()
        h.wait(lambda: len(h.observed("on_start")) >= 2, 45, "second on_start")
        h.wait_actual(instance_id, "running")
        second = h.observed("on_start")[1]
        self.assertEqual(len(second["own_open"]), 1)
        self.assertTrue(second["context"]["resumed"])
        self.assertEqual((second["entries"], second["stage"], second["stop_price"]), (1, "entered", "48000.5"))
        self.assertEqual(len(h.venue_orders()), 2)

        # Stop and keep: the non-reduce-only entry is cancelled, the position stays; the
        # strategy's own on_stop cancel/close is suppressed (17 section 4).
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="keep")
        h.wait_actual(instance_id, "stopped", "kept")
        self.assertEqual({o["status"] for o in h.venue_orders() if o["type"] == "LIMIT"}, {"CANCELED"})
        self.assertEqual(h.venue_position(), Decimal("0.005"))
        self.assertTrue(h.observed("on_stop"))
        self.assertEqual(len(h.venue_orders()), 2)

        # Resume the same instance: it takes over its own position, no new entry.
        h.request("instance.set_desired", instance_id=instance_id, desired="running")
        h.wait(lambda: len(h.observed("on_start")) >= 3, 45, "third on_start")
        h.wait_actual(instance_id, "running")
        self.assertEqual(len(h.venue_orders()), 2)

        # Stop and flatten: reduce-only market close, exposure flat.
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="flatten")
        h.wait_actual(instance_id, "stopped", "flattened", timeout=60)
        self.assertEqual(h.venue_position(), Decimal("0"))
        closing = [o for o in h.venue_orders() if o["reduce_only"]]
        self.assertEqual(len(closing), 1)
        h.wait(lambda: (h.exposure() or {}).get("state") == "flat", 20, "flat exposure")
        # The closed position's realized P&L stays with the instance after the node is gone.
        realized = h.request("market.view")["realized_pnl"]
        self.assertEqual([item["instance_id"] for item in realized], [instance_id])
        self.assertLessEqual(h.all_event_types(), protocol.EVENT_TYPES)
        self.assertEqual(h.drain(), 0)

    def test_broker_prefixed_client_order_ids_survive_restart_and_flatten(self) -> None:
        """Binance credits broker rebates by the x-<broker ID> client order ID prefix (< 36 characters)."""
        h = self.harness
        h.venue.reset(client_order_id_prefix="x-3he7VXNy")
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "running")
        h.wait(lambda: (h.exposure() or {}).get("state") == "owned"
               and Decimal(h.exposure()["position_qty"]) == Decimal("0.005"), 20, "owned exposure")

        h.kill()
        h.start()
        h.wait(lambda: len(h.observed("on_start")) >= 2, 45, "second on_start")
        h.wait_actual(instance_id, "running")
        self.assertEqual(len(h.venue_orders()), 2)

        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="flatten")
        h.wait_actual(instance_id, "stopped", "flattened", timeout=60)
        orders = h.venue_orders()
        self.assertEqual(len(orders), 3)
        for order in orders:
            self.assertTrue(order["client_order_id"].startswith("x-3he7VXNy-"), order)
            self.assertLessEqual(len(order["client_order_id"]), 35, order)
        self.assertEqual(h.venue_position(), Decimal("0"))

    def test_unattributed_exposure_blocks_start_until_flattened(self) -> None:
        h = self.harness
        h.venue.place_external("SELL", "0.002", "51000.0")
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "failed", "exposure_unattributed")
        exposure = h.exposure()
        self.assertEqual(exposure["state"], "unattributed")
        self.assertEqual(exposure["detail"]["foreign_orders"][0]["side"], "SELL")
        actions = {a["action"]: a for a in h.instance(instance_id)["actual"]["actions"]}
        self.assertEqual(actions["flatten_market"]["arguments"], {"instrument_id": INSTRUMENT_ID})
        h.request("exposure.flatten", instrument_id=INSTRUMENT_ID)
        h.wait_actual(instance_id, "running", timeout=60)
        external = [o for o in h.venue_orders() if o["client_order_id"] is None]
        self.assertEqual(external[0]["status"], "CANCELED")

    def test_lost_acknowledgement_is_resolved_without_resending(self) -> None:
        """D6: the venue accepted (and filled) orders whose acknowledgements were lost."""
        h = self.harness
        with h.venue.edit() as state:
            state["on_submit"] = "drop"
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "running")
        h.wait(lambda: sorted(i["state"] for i in h.request("orders.list")["items"]) == ["accepted", "filled"],
               30, "orders resolved from the venue")
        self.assertEqual(len(h.venue_orders()), 2)  # nothing was sent twice
        h.wait(lambda: not h.instance(instance_id)["risk"]["reasons"], 20, "no risk left")

    def test_kill_after_submission_turns_in_flight_intents_unresolved_and_resolves_them(self) -> None:
        """C8: after a crash, new/submitting intents are unresolved, queried and never resent."""
        h = self.harness
        with h.venue.edit() as state:
            state["on_submit"] = "drop"
        h.start()
        instance_id = h.deploy()
        h.wait(lambda: len(h.venue_orders()) == 2, 30, "orders at the venue")
        h.kill()  # before Nautilus resolves the missing acknowledgements
        with h.venue.edit() as state:
            state["on_submit"] = "accept"
        h.start()
        h.wait_actual(instance_id, "running", timeout=60)
        h.wait(lambda: sorted(i["state"] for i in h.request("orders.list")["items"]) == ["accepted", "filled"],
               30, "intents resolved")
        history = [e["payload"]["state"] for e in h.request("events.list", since_seq=0, limit=500)["events"]
                   if e["type"] == "intent.changed"]
        self.assertIn("unresolved", history)
        self.assertEqual(len(h.venue_orders()), 2)

    def test_a_market_only_entry_is_owned_by_the_strategy(self) -> None:
        """A filled market order leaves no open order; the strategy's own fill explains the position."""
        h = self.harness
        h.start()
        instance_id = h.deploy(parameters={"limit_quantity": "0"})
        h.wait_actual(instance_id, "running")
        h.wait(lambda: Decimal((h.exposure() or {}).get("position_qty", "0")) == Decimal("0.005"), 20, "venue position")
        self.assertEqual([o["type"] for o in h.venue_orders()], ["MARKET"])
        for _ in range(3):  # several reconciliation cycles (1 s each with --fast)
            time.sleep(1.2)
            exposure = h.exposure()
            self.assertEqual((exposure["state"], exposure["instance_id"]), ("owned", instance_id))

    def test_strategy_failing_on_start_fails_the_instance_not_the_engine(self) -> None:
        h = self.harness
        h.start()
        instance_id = h.deploy(parameters={"fail_on_start": True})
        h.wait_actual(instance_id, "failed", "strategy_error")
        self.assertIn(h.snapshot()["engine"]["state"], {"ready", "standby"})
        self.assertEqual(h.venue_orders(), [])

    def test_strategy_stopping_itself_on_start_reports_the_reason_it_logged(self) -> None:
        """EP-557: the failure names the strategy's own reason, not "strategy did not start"."""
        h = self.harness
        h.start()
        instance_id = h.deploy(parameters={"stop_on_start": True})
        h.wait_actual(instance_id, "failed", "strategy_error")
        parameters = h.instance(instance_id)["actual"]["reason"]["parameters"]
        self.assertEqual(parameters["detail"], "stopped in on_start: This strategy requires another market.")
        self.assertEqual(parameters["state"], "stopped")
        self.assertEqual(h.venue_orders(), [])


    def test_connection_failure_is_retried_then_waits_for_the_user(self) -> None:
        """B1: a new instance fails after three failed connection attempts and releases the node."""
        h = self.harness
        with h.venue.edit() as state:
            state["connect"] = "fail"
        h.start()
        instance_id = h.deploy()
        h.wait(lambda: (h.snapshot()["engine"]["state"], (h.snapshot()["engine"]["reason"] or {}).get("code"))
               == ("connecting", "connection_failed"), 45, "connecting(connection_failed)")
        self.assertEqual(h.actual(instance_id)[0], "pending")
        h.wait_actual(instance_id, "failed", "connection_failed", timeout=90)
        h.wait(lambda: h.snapshot()["engine"]["state"] == "standby", 30, "standby after giving up")
        self.assertIsNone(h.process.poll())  # the engine keeps running
        with h.venue.edit() as state:
            state["connect"] = "ok"
        h.request("instance.set_desired", instance_id=instance_id, desired="running")
        h.wait_actual(instance_id, "running", timeout=60)
        self.assertEqual(h.snapshot()["engine"]["state"], "ready")

    def test_a_waiting_instance_can_be_stopped_and_deleted_without_a_connection(self) -> None:
        """B1: stopping an instance that never started needs no venue."""
        h = self.harness
        with h.venue.edit() as state:
            state["connect"] = "fail"
        h.start()
        instance_id = h.deploy()
        h.wait(lambda: h.snapshot()["engine"]["state"] == "connecting", 45, "connecting")
        h.request("instance.set_desired", instance_id=instance_id, desired="stopped", stop_policy="keep")
        h.wait_actual(instance_id, "stopped", "never_started", timeout=30)
        h.request("instance.delete", instance_id=instance_id)
        self.assertEqual([item for item in h.snapshot()["instances"] if item["instance_id"] == instance_id], [])

    def test_strategy_that_cannot_be_loaded_fails_with_a_reason(self) -> None:
        """A2."""
        h = self.harness
        h.start()
        instance_id = h.deploy(strategy_path="support.sim_strategies:MissingStrategy")
        h.wait_actual(instance_id, "failed", "strategy_load_failed")
        self.assertIn("retry", [a["action"] for a in h.instance(instance_id)["actual"]["actions"]])
        self.assertEqual(h.venue_orders(), [])

    def test_execution_disconnect_degrades_then_recovers_after_reconciliation(self) -> None:
        """D2."""
        h = self.harness
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "running")
        with h.venue.edit() as state:
            state["connected"] = "no"
        h.wait(lambda: h.snapshot()["engine"]["state"] == "degraded", 20, "degraded")
        reasons = {r["code"] for r in h.instance(instance_id)["risk"]["reasons"]}
        self.assertTrue({"execution_disconnected", "resync_pending"} <= reasons)
        self.assertEqual(h.instance(instance_id)["risk"]["mode"], "halted")
        self.assertEqual(h.actual(instance_id)[0], "running")  # risk changes, the instance keeps running
        with h.venue.edit() as state:
            state["connected"] = "yes"
        h.wait(lambda: h.snapshot()["engine"]["state"] == "ready", 30, "ready again")
        h.wait(lambda: not h.instance(instance_id)["risk"]["reasons"], 20, "risk cleared")

    def test_order_over_the_exposure_limit_is_denied_and_the_instance_keeps_running(self) -> None:
        """D3."""
        h = self.harness
        h.start()
        # The cap is equity x max_equivalent_leverage: 10,000 x 0.01 = 100, below both entries.
        instance_id = h.deploy(parameters={"leverage": 1.0, "max_total_exposure_fraction": 0.01,
                                           "max_equivalent_leverage": 0.01})
        h.wait_actual(instance_id, "running")
        h.wait(lambda: len(h.observed("denied")) >= 1, 20, "denied order")
        self.assertIn(h.observed("denied")[0]["reason"], {"exposure_limit", "snapshot_unavailable"})
        time.sleep(1.5)
        self.assertEqual(h.actual(instance_id)[0], "running")
        self.assertEqual([o for o in h.venue_orders() if o["type"] == "LIMIT"], [])

    def test_partial_fill_completed_at_the_venue_is_applied_without_unresolved(self) -> None:
        """D5."""
        h = self.harness
        with h.venue.edit() as state:
            state["fill_ratio"] = "0.4"  # 0.002 of 0.005 (size increment 0.001)
        h.start()
        instance_id = h.deploy()
        h.wait_actual(instance_id, "running")
        h.wait(lambda: any(o["type"] == "MARKET" for o in h.venue_orders()), 20, "market order at the venue")
        market = next(o for o in h.venue_orders() if o["type"] == "MARKET")
        h.wait(lambda: any(i["state"] == "partially_filled" for i in h.request("orders.list")["items"]), 20, "partial")
        h.venue.fill(market["venue_order_id"])
        h.wait(lambda: sorted(i["state"] for i in h.request("orders.list")["items"]) == ["accepted", "filled"], 30,
               "fill applied from the open-order check")
        fills = h.request("fills.list")["items"]
        self.assertEqual(sum(Decimal(f["quantity"]) for f in fills), Decimal("0.005"))
        intents = [e["payload"] for e in h.request("events.list", since_seq=0, limit=500)["events"]
                   if e["type"] == "intent.changed"]
        self.assertNotIn("unresolved", {i["state"] for i in intents})
        self.assertEqual(h.instance(instance_id)["risk"]["reasons"], [])

    def test_manual_reduction_at_the_venue_keeps_ownership(self) -> None:
        """E3."""
        h = self.harness
        h.start()
        instance_id = h.deploy()
        # The whole entry first (the market order follows the limit order's acknowledgement).
        h.wait(lambda: (h.exposure() or {}).get("state") == "owned"
               and Decimal(h.exposure()["position_qty"]) == Decimal("0.005"), 30, "owned")
        h.venue.set_position("0.002")
        h.wait(lambda: Decimal((h.exposure() or {}).get("position_qty", "0")) == Decimal("0.002"), 20, "venue quantity")
        exposure = h.exposure()
        self.assertEqual((exposure["state"], exposure["instance_id"]), ("owned", instance_id))
        self.assertEqual(h.actual(instance_id)[0], "running")

    def test_credentials_of_another_exchange_account_are_refused_while_positions_are_tracked(self) -> None:
        """E5 (with positions): failed(venue_account_mismatch); archive and rebind starts over."""
        h = self.harness
        h.start()
        instance_id = h.deploy()
        h.wait(lambda: (h.exposure() or {}).get("state") == "owned"
               and Decimal(h.exposure()["position_qty"]) == Decimal("0.005"), 30, "owned")
        self.assertEqual(h.drain(), 0)
        with h.venue.edit() as state:
            state["account_uid"] = "another-account"
        h.start()
        h.wait(lambda: (h.snapshot()["engine"]["state"], (h.snapshot()["engine"]["reason"] or {}).get("code"))
               == ("failed", "venue_account_mismatch"), 45, "venue_account_mismatch")
        actions = [a["action"] for a in h.snapshot()["engine"]["actions"]]
        self.assertEqual(actions, ["restore_credentials", "archive_and_rebind"])
        h.request("engine.archive_and_rebind")
        self.assertEqual(h.process.wait(30), 75)  # restart requested; the supervisor restarts it
        h.client.close()
        h.start()  # the restarted engine archives the old journal before opening a new one
        archived = list((h.root / "tradingd" / "archive").glob("*/journal.sqlite3"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(h.snapshot()["instances"], [])
        self.assertNotIn(instance_id, json.dumps(h.snapshot()))

if __name__ == "__main__":
    unittest.main()
