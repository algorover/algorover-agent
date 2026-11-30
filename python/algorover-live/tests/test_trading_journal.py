from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from algorover.trading_engine.store.journal import Journal, JournalUnavailable, SCHEMA_VERSION, inferred_fill_mark
from algorover_core.trading.accounts import AccountIdentity, account_directory, write_account_identity


def command(tx, command_id: str, *, state: str = "applied", updated_at: str = "2020-01-01T00:00:00Z") -> None:
    tx.insert("commands", {"command_id": command_id, "name": "exposure.flatten", "arguments_digest": "d",
                           "arguments": {"instrument_id": "X"}, "state": state, "progress": None, "reason": None,
                           "created_at": updated_at, "updated_at": updated_at})


def intent(tx, intent_id: str, command_id: str | None, *, state: str = "filled",
           updated_at: str = "2020-01-01T00:00:00Z") -> None:
    tx.insert("intents", {"intent_id": intent_id, "instance_id": None, "command_id": command_id,
                          "client_order_id": f"O-{intent_id}", "venue_order_id": None, "instrument_id": "X",
                          "side": "SELL", "order_type": "MARKET", "quantity": "1", "price": None, "reduce_only": 1,
                          "origin": "platform", "state": state, "filled_quantity": "1", "absent_cycles": 0,
                          "last_query_at": None, "created_at": updated_at, "updated_at": updated_at})


def as_version_10(tx) -> None:
    """Remove the v11 columns to simulate a journal whose closes carry no contract terms."""
    for column in ("multiplier", "inverse", "precision"):
        tx.execute(f"ALTER TABLE closed_positions DROP COLUMN {column}")


def as_version_9(tx) -> None:
    """Remove the v10 columns to simulate a journal that does not yet store time in force and post-only."""
    as_version_10(tx)
    tx.execute("ALTER TABLE intents DROP COLUMN time_in_force")
    tx.execute("ALTER TABLE intents DROP COLUMN post_only")


def as_version_8(tx) -> None:
    """Remove the v9 columns to simulate an old journal that lacks time evidence."""
    as_version_9(tx)
    tx.execute("ALTER TABLE intents DROP COLUMN absence_first_at")
    tx.execute("ALTER TABLE intents DROP COLUMN absence_last_at")


def as_version_7(tx) -> None:
    """Undo the version 8 changes (strategy entitlements) so a journal with signed leases can be simulated."""
    from algorover.trading_engine.store.journal import _SCHEMA_V7, _statements

    as_version_8(tx)
    tx.execute("DROP TABLE strategy_entitlements")
    tx.execute("ALTER TABLE prepared DROP COLUMN strategy_entitlement")
    for statement in _statements(_SCHEMA_V7):
        tx.execute(statement)


def as_version_6(tx) -> None:
    """Undo the version 7 and 8 changes (strategy leases, entitlements) so an older journal can be simulated."""
    as_version_7(tx)
    tx.execute("DROP TABLE strategy_leases")
    tx.execute("ALTER TABLE prepared DROP COLUMN strategy_lease")


def as_version_5(tx) -> None:
    """Undo the version 6 and 7 changes so an older journal can be simulated."""
    as_version_6(tx)
    tx.execute("ALTER TABLE closed_positions DROP COLUMN closing_trade_id")


def as_version_4(tx) -> None:
    """Undo the version 5 and 6 changes so an older journal can be simulated."""
    as_version_5(tx)
    tx.execute("ALTER TABLE intents DROP COLUMN reconciled_filled")
    tx.execute("ALTER TABLE exposures RENAME COLUMN unconfirmed_cycles TO empty_cycles")


class JournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "accounts" / "ta_x" / "journal.sqlite3"
        # The migration backup refuses parent directories writable by group or others; do not let the dev
        # machine's umask (Ubuntu defaults to 002) decide the outcome of these cases.
        self.path.parent.parent.mkdir(mode=0o700)
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)

    def test_schema_pragmas_and_permissions(self) -> None:
        with self.journal.transaction() as tx:
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))
        with self.journal.reading() as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_version_9_intent_fields_remain_unknown_after_migration_and_restart(self) -> None:
        with self.journal.transaction() as tx:
            as_version_9(tx)
            intent(tx, "old", None, state="unresolved")
            tx.set_meta("schema_version", "9")
        self.journal.close()
        self.journal = Journal(self.path)
        row = self.journal.query_one("SELECT state, time_in_force, post_only FROM intents WHERE intent_id = ?", ("old",))
        self.assertEqual(row, {"state": "unresolved", "time_in_force": None, "post_only": None})
        self.assertTrue(self.path.with_name("journal.backup-9.sqlite3").is_file())

    def test_version_10_closes_have_no_contract_terms_after_migration(self) -> None:
        """Closes recorded before the upgrade do not know the contract terms and stay NULL: they are not re-booked after inferred fills are replaced (EP-516)."""
        with self.journal.transaction() as tx:
            as_version_10(tx)
            tx.insert("closed_positions", {"position_id": "P-1", "ts_closed": "2026-11-16T03:10:02Z", "instance_id": None,
                                           "instrument_id": "BTC_USDT-PERP.GATEIO", "realized_pnl": "9.52",
                                           "currency": "USDT", "closing_trade_id": "G-4"})
            tx.set_meta("schema_version", "10")
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.query_one("SELECT realized_pnl, multiplier, inverse, precision FROM closed_positions"),
                         {"realized_pnl": "9.52", "multiplier": None, "inverse": None, "precision": None})
        self.assertTrue(self.path.with_name("journal.backup-10.sqlite3").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_journal_under_a_directory_made_with_umask_002_migrates_once_the_supervisor_secures_it(self) -> None:
        """Under umask 002 an old version created accounts/ as 0775, so the migration backup was refused and every engine kept crashing after the upgrade."""
        self.addCleanup(os.umask, os.umask(0o002))
        root = Path(self.temporary.name) / "state"
        root.mkdir(mode=0o700)
        identity = AccountIdentity("production", "a" * 64, "BITGET", "demo")
        directory = account_directory(root, identity.key)
        directory.mkdir(parents=True, mode=0o700)  # How the old version created it: mode applies only to the last level
        self.assertEqual(directory.parent.stat().st_mode & 0o777, 0o775)
        path = directory / "journal.sqlite3"
        journal = Journal(path)
        with journal.transaction() as tx:
            as_version_10(tx)
            tx.set_meta("schema_version", "10")
        journal.close()
        with self.assertRaisesRegex(JournalUnavailable, "unsafe parent directory"):
            Journal(path)
        self.assertEqual(list(directory.glob("journal.backup-*")), [])

        write_account_identity(root, identity)  # Runs before the supervisor starts the engine (supervisor.EngineManager.ensure)
        journal = Journal(path)
        self.addCleanup(journal.close)
        with journal.transaction() as tx:
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))
        self.assertTrue((directory / "journal.backup-10.sqlite3").is_file())
        self.assertEqual(directory.parent.stat().st_mode & 0o777, 0o755)

    def test_new_intent_order_attributes_survive_restart(self) -> None:
        with self.journal.transaction() as tx:
            intent(tx, "new", None, state="unresolved")
            tx.update("intents", "intent_id", "new", {"time_in_force": "IOC", "post_only": False})
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.query_one("SELECT time_in_force, post_only FROM intents WHERE intent_id = ?", ("new",)),
                         {"time_in_force": "IOC", "post_only": 0})

    def test_state_change_and_event_commit_together_and_notify_after_commit(self) -> None:
        seen: list[list[dict]] = []
        self.journal.add_listener(seen.append)
        with self.journal.transaction() as tx:
            command(tx, "cmd_1")
            seq = tx.emit("command.state_changed", "cmd_1", {"state": "applied"})
            self.assertEqual(seen, [])  # not published before commit
        self.assertEqual(seen[0][0]["seq"], seq)
        self.assertEqual(self.journal.query_one("SELECT arguments FROM commands")["arguments"], {"instrument_id": "X"})

    def test_rollback_discards_state_and_events(self) -> None:
        seen: list = []
        self.journal.add_listener(seen.append)
        with self.assertRaises(RuntimeError):
            with self.journal.transaction() as tx:
                command(tx, "cmd_1")
                tx.emit("command.state_changed", "cmd_1", {"state": "applied"})
                raise RuntimeError("boom")
        self.assertEqual(seen, [])
        self.assertIsNone(self.journal.query_one("SELECT * FROM commands"))
        self.assertEqual(self.journal.last_event_seq(), 0)

    def test_retention_keeps_commands_referenced_by_intents(self) -> None:
        """The first design deleted commands after 30 days while intents kept a foreign key (review finding)."""
        old = "2020-01-01T00:00:00Z"
        recent = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.journal.transaction() as tx:
            command(tx, "cmd_old_unreferenced")
            command(tx, "cmd_old_referenced")
            command(tx, "cmd_open", state="executing")
            tx.insert("idempotency", {"name": "exposure.flatten", "idempotency_key": "k" * 16,
                                      "command_id": "cmd_old_referenced", "expires_at": old})
            intent(tx, "i_recent", "cmd_old_referenced", updated_at=recent)
            intent(tx, "i_unresolved", None, state="unresolved")
        removed = self.journal.prune()
        remaining = {row["command_id"] for row in self.journal.query_all("SELECT command_id FROM commands")}
        self.assertEqual(remaining, {"cmd_old_referenced", "cmd_open"})
        self.assertEqual(removed["idempotency"], 1)
        self.assertEqual({row["intent_id"] for row in self.journal.query_all("SELECT intent_id FROM intents")},
                         {"i_recent", "i_unresolved"})

    def test_retention_drops_the_inferred_mark_of_a_fill_that_is_gone(self) -> None:
        recent = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.journal.transaction() as tx:
            for trade_id, ts_event in (("old", "2020-01-01T00:00:00Z"), ("recent", recent)):
                tx.insert("fills", {"trade_id": trade_id, "venue": "BINANCE", "client_order_id": "O-1",
                                    "instance_id": None, "instrument_id": "BTCUSDT-PERP.BINANCE", "side": "BUY",
                                    "quantity": "1", "price": "100", "commission": "0 USDT", "ts_event": ts_event})
                tx.set_meta(inferred_fill_mark("BINANCE", trade_id), "O-1")
        removed = self.journal.prune()
        self.assertEqual(removed["inferred_fill_marks"], 1)
        with self.journal.transaction() as tx:
            self.assertIsNone(tx.meta(inferred_fill_mark("BINANCE", "old")))
            self.assertEqual(tx.meta(inferred_fill_mark("BINANCE", "recent")), "O-1")
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))

    def test_strategy_state_keeps_last_three(self) -> None:
        with self.journal.transaction() as tx:
            tx.insert("instances", {"instance_id": "si_1", "short_code": "abc123", "mode": "demo",
                                    "strategy_slug": "s", "strategy_version": "1", "package_digest": "d", "spec": {},
                                    "desired": "running", "stop_policy": None, "actual": "pending",
                                    "actual_reason": None, "risk_mode": "normal", "risk_reasons": [],
                                    "failure_count": 0, "last_failure_at": None, "created_at": "t", "updated_at": "t",
                                    "deleted_at": None})
            for index in range(5):
                tx.insert("strategy_state", {"instance_id": "si_1", "saved_at": f"2026-01-0{index + 1}",
                                             "package_digest": "d", "kind": "auto", "payload": b"{}"})
        self.journal.prune()
        saved = [row["saved_at"] for row in self.journal.query_all("SELECT saved_at FROM strategy_state ORDER BY saved_at")]
        self.assertEqual(saved, ["2026-01-03", "2026-01-04", "2026-01-05"])

    def test_readers_do_not_block_on_writer_and_see_committed_state(self) -> None:
        with self.journal.transaction() as tx:
            command(tx, "cmd_1")
        seen = []
        thread = threading.Thread(target=lambda: seen.append(self.journal.query_one("SELECT command_id FROM commands")))
        thread.start()
        thread.join(5)
        self.assertEqual(seen[0]["command_id"], "cmd_1")

    def test_newer_schema_keeps_version_and_added_structures_without_backup(self) -> None:
        with self.journal.transaction() as tx:
            command(tx, "cmd_before")
            tx.execute("ALTER TABLE prepared ADD COLUMN future_note TEXT")
            tx.execute("CREATE TABLE future_metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            tx.execute("INSERT INTO future_metadata (name, value) VALUES ('preserved', 'future-value')")
            tx.execute("INSERT INTO prepared (prepared_ref, mode, spec, risk_digest, expires_at, strategy_entitlement, "
                       "future_note) VALUES ('pi_1', 'demo', '{}', 'd', '2026-12-01T00:00:00Z', '{\"slug\":\"x\"}', "
                       "'future-note')")
            tx.set_meta("schema_version", str(SCHEMA_VERSION + 1))
        self.journal.close()
        self.journal = Journal(self.path)
        self.addCleanup(self.journal.close)
        self.assertEqual(self.journal.query_one("SELECT value FROM meta WHERE key = 'schema_version'"),
                         {"value": str(SCHEMA_VERSION + 1)})
        self.assertEqual(self.journal.query_one("SELECT strategy_entitlement, future_note FROM prepared "
                                                "WHERE prepared_ref = 'pi_1'"),
                         {"strategy_entitlement": {"slug": "x"}, "future_note": "future-note"})
        self.assertEqual(self.journal.query_all("SELECT * FROM strategy_entitlements"), [])
        self.assertEqual(self.journal.query_all("SELECT * FROM future_metadata"),
                         [{"name": "preserved", "value": "future-value"}])
        with self.journal.transaction() as tx:
            command(tx, "cmd_after")
        self.assertEqual(self.journal.query_all("SELECT command_id FROM commands ORDER BY command_id"),
                         [{"command_id": "cmd_after"}, {"command_id": "cmd_before"}])
        self.assertEqual(list(self.path.parent.glob("journal.backup-*.sqlite3")), [])

    def test_version_1_journal_gains_fill_details_and_closed_positions(self) -> None:
        from algorover.trading_engine.store.journal import _SCHEMA_V1, _statements

        self.journal.close()
        self.path.unlink()
        connection = sqlite3.connect(self.path)
        for statement in _statements(_SCHEMA_V1):
            connection.execute(statement)
        connection.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
        connection.execute("INSERT INTO fills (trade_id, venue, instrument_id, side, quantity, price, ts_event) "
                           "VALUES ('t1', 'BINANCE', 'BTCUSDT-PERP.BINANCE', 'BUY', '1', '2', '2026-01-01T00:00:00Z')")
        connection.commit()
        connection.close()
        self.journal = Journal(self.path)
        with self.journal.transaction() as tx:
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))
        self.assertEqual(self.journal.query_one("SELECT order_type FROM fills WHERE trade_id = 't1'"), {"order_type": None})
        self.assertEqual(self.journal.query_all("SELECT * FROM closed_positions"), [])
        self.assertTrue(self.path.with_name("journal.backup-1.sqlite3").is_file())

    def test_version_6_journal_gains_strategy_entitlements_and_keeps_instances_without_one(self) -> None:
        with self.journal.transaction() as tx:
            as_version_6(tx)
            tx.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        with self.journal.transaction() as tx:
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))
            self.assertEqual(tx.all("SELECT * FROM strategy_entitlements"), [])
            columns = [row["name"] for row in tx.all("PRAGMA table_info(prepared)")]
        self.assertIn("strategy_entitlement", columns)
        self.assertTrue(self.path.with_name("journal.backup-6.sqlite3").is_file())

    def test_version_7_journal_drops_signed_leases(self) -> None:
        with self.journal.transaction() as tx:
            as_version_7(tx)
            tx.execute("INSERT INTO prepared (prepared_ref, mode, spec, risk_digest, expires_at, strategy_lease) "
                       "VALUES ('pi_1', 'demo', '{}', 'd', '2026-12-01T00:00:00Z', 'signed.token')")
            tx.set_meta("lease_server_time", "2026-10-29T00:00:00.000Z")
            tx.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        with self.journal.transaction() as tx:
            self.assertEqual(tx.meta("schema_version"), str(SCHEMA_VERSION))
            self.assertIsNone(tx.meta("lease_server_time"))
            self.assertEqual(tx.one("SELECT strategy_entitlement FROM prepared WHERE prepared_ref = 'pi_1'"),
                             {"strategy_entitlement": None})
            tables = {row["name"] for row in tx.all("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("strategy_entitlements", tables)
        self.assertNotIn("strategy_leases", tables)
        self.assertTrue(self.path.with_name("journal.backup-7.sqlite3").is_file())

    def test_version_2_journal_drops_the_per_minute_reconcile_events(self) -> None:
        with self.journal.transaction() as tx:
            tx.emit("reconcile.completed", "ta_1", {"healthy": True})
            tx.emit("fill.recorded", "t1", {"n": 1})
            as_version_4(tx)
            tx.execute("DROP TABLE operations")  # not there in version 2
            tx.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual([row["type"] for row in self.journal.events_since(0)], ["fill.recorded"])
        self.assertTrue(self.path.with_name("journal.backup-2.sqlite3").is_file())

    def test_version_3_journal_turns_stops_and_flattens_in_progress_into_operations(self) -> None:
        now = "2026-10-07T00:00:00Z"
        with self.journal.transaction() as tx:
            as_version_4(tx)
            tx.execute("DROP TABLE operations")  # not there in version 3
            for instance_id, actual in (("si_keep", "stopping"), ("si_flat", "flattening"), ("si_run", "running")):
                tx.insert("instances", {
                    "instance_id": instance_id, "short_code": instance_id[-4:], "mode": "demo", "strategy_slug": "s",
                    "strategy_version": "1", "package_digest": "d", "spec": {}, "desired": "stopped", "stop_policy": "keep",
                    "actual": actual, "actual_reason": None, "actual_parameters": {}, "risk_mode": "normal",
                    "risk_reasons": [], "failure_count": 0, "last_failure_at": None, "created_at": now, "updated_at": now,
                    "deleted_at": None})
            tx.insert("commands", {"command_id": "cmd_1", "name": "exposure.flatten", "arguments_digest": "x",
                                   "arguments": {"instrument_id": "BTCUSDT-PERP.BINANCE"}, "state": "executing",
                                   "progress": None, "reason": None, "created_at": now, "updated_at": now})
            tx.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        rows = self.journal.query_all("SELECT kind, instance_id, instrument_id, command_id, state, step FROM operations "
                                      "ORDER BY kind, instance_id")
        self.assertEqual(rows, [
            {"kind": "flatten_instrument", "instance_id": None, "instrument_id": "BTCUSDT-PERP.BINANCE",
             "command_id": "cmd_1", "state": "active", "step": "cancel_all"},
            {"kind": "stop_flatten", "instance_id": "si_flat", "instrument_id": None, "command_id": None,
             "state": "active", "step": "stop_strategy"},
            {"kind": "stop_keep", "instance_id": "si_keep", "instrument_id": None, "command_id": None,
             "state": "active", "step": "stop_strategy"},
        ])
        self.assertTrue(self.path.with_name("journal.backup-3.sqlite3").is_file())

    def test_version_4_journal_takes_existing_fills_as_accounted(self) -> None:
        """Version 5 counts each fill into its exposure once; what a version 4 journal shows is
        already the venue's position, so its fills are accounted and ``flat_since`` goes."""
        with self.journal.transaction() as tx:
            as_version_4(tx)
            intent(tx, "1", None)
            tx.execute("INSERT INTO exposures (instrument_id, state, instance_id, position_qty, open_orders, empty_cycles, "
                       "detail, updated_at) VALUES ('X', 'owned', NULL, '1', 0, 1, ?, 't')",
                       ('{"flat_since": "2026-10-01T00:00:00Z", "adopted": true}',))
            tx.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.query_one("SELECT filled_quantity, reconciled_filled FROM intents"),
                         {"filled_quantity": "1", "reconciled_filled": "1"})
        self.assertEqual(self.journal.query_one("SELECT unconfirmed_cycles, detail FROM exposures"),
                         {"unconfirmed_cycles": 1, "detail": {"adopted": True}})
        self.assertTrue(self.path.with_name("journal.backup-4.sqlite3").is_file())

    def test_version_5_journal_keeps_closed_positions_without_a_closing_fill(self) -> None:
        with self.journal.transaction() as tx:
            as_version_5(tx)
            tx.execute("INSERT INTO closed_positions (position_id, ts_closed, instance_id, instrument_id, realized_pnl, "
                       "currency) VALUES ('P-1', 't', NULL, 'X', '1.5', 'USDT')")
            tx.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        self.journal.close()
        self.journal = Journal(self.path)
        self.assertEqual(self.journal.query_one("SELECT realized_pnl, closing_trade_id FROM closed_positions"),
                         {"realized_pnl": "1.5", "closing_trade_id": None})
        self.assertTrue(self.path.with_name("journal.backup-5.sqlite3").is_file())

    @unittest.skipUnless(Path("/proc/self/fd").is_dir(), "counts open files through /proc")
    def test_readers_are_pooled_not_kept_per_thread(self) -> None:
        """Each protocol connection has its own thread; per-thread readers exhausted the
        open-file limit (unable to open database file). The pool bounds them."""
        from algorover.trading_engine.store.journal import READERS

        self.journal.query_one("SELECT 1 AS one")
        before = len(list(Path("/proc/self/fd").iterdir()))
        threads = [threading.Thread(target=lambda: self.journal.query_one("SELECT MAX(seq) AS seq FROM events")) for _ in range(200)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertLessEqual(len(list(Path("/proc/self/fd").iterdir())) - before, 3 * READERS)

    def test_event_cursor_helpers(self) -> None:
        with self.journal.transaction() as tx:
            for index in range(3):
                tx.emit("command.state_changed", f"cmd_{index}", {"n": index})
        self.assertEqual([row["seq"] for row in self.journal.events_since(1)], [2, 3])
        self.assertEqual(self.journal.oldest_event_seq(), 1)
        self.assertEqual(self.journal.last_event_seq(), 3)

    def test_event_queries_filter_by_type_in_both_directions(self) -> None:
        with self.journal.transaction() as tx:
            for index in range(6):
                tx.emit("fill.recorded" if index % 3 == 0 else "reconcile.completed", f"s_{index}", {"n": index})
        self.assertEqual([row["seq"] for row in self.journal.events_since(0, types=("fill.recorded",))], [1, 4])
        self.assertEqual([row["seq"] for row in self.journal.events_before(6, 10)], [5, 4, 3, 2, 1])
        self.assertEqual([row["seq"] for row in self.journal.events_before(7, 1, ("fill.recorded",))], [4])


if __name__ == "__main__":
    unittest.main()
