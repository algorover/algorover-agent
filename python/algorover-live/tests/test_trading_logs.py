"""Recent log lines of a trading account for the trading page (D55)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from algorover_core.trading.protocol import ProtocolError

from algorover.trading_engine import logs
from algorover.trading_engine.logs import MAX_LINE, query, tail, tail_process_output


class LogTailTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        engine = [
            {"timestamp": "2026-09-28T10:00:01.000-07:00", "level": "INFO", "message": "trading engine started"},
            {"timestamp": "2026-09-28T10:00:03.000-07:00", "level": "ERROR", "message": "node loop error",
             "error": {"type": "RuntimeError", "message": "boom"}},
        ]
        (self.directory / "algorover-2026-09-28-p1.log").write_text("\n".join(json.dumps(item) for item in engine) + "\n")
        (self.directory / "nautilus_2026-09-28.log").write_text("\n".join([
            "2026-09-28T17:00:02.123456789Z [INFO] TRADER-001.TradingNode: Building system kernel",
            "2026-09-28T17:00:04.000000000Z [INFO] TRADER-001.EntryStrategy-ab12cd: RUNNING",
            "2026-09-28T17:00:05.000000000Z [INFO] TRADER-001.DataClient: config api_key=AKIA123 private_key=-----XYZ Bearer tok123",
            "2026-09-28T17:00:06.000000000Z [WARN] TRADER-001.PlatformStrategy-EP: " + "x" * (MAX_LINE + 50),
        ]) + "\n")

    def test_merges_both_logs_in_time_order_with_readable_text(self) -> None:
        entries = tail(self.directory, lines=50)
        self.assertEqual([entry["source"] for entry in entries], ["engine", "node", "engine", "node", "node", "node"])
        self.assertEqual(entries[0]["ts"], "2026-09-28T17:00:01.000Z")
        self.assertEqual(entries[1]["text"], "TradingNode: Building system kernel")
        self.assertEqual(entries[2]["text"], "node loop error · RuntimeError: boom")
        self.assertEqual(tail(self.directory, lines=2)[0]["text"].split(":")[0], "DataClient")

    def test_redacts_secrets_and_cuts_long_lines(self) -> None:
        text = " ".join(entry["text"] for entry in tail(self.directory, lines=50))
        for secret in ("AKIA123", "-----XYZ", "tok123"):
            self.assertNotIn(secret, text)
        self.assertLessEqual(max(len(entry["text"]) for entry in tail(self.directory, lines=50)), MAX_LINE + 1)

    def test_the_context_of_a_line_is_shown_and_stays_redacted(self) -> None:
        """Written by the engine's formatter, read back by logs.tail: detail and reference are not lost."""
        import logging

        from algorover.platform.logging import JsonFormatter

        record = logging.LogRecord("algorover.trading_engine.node", logging.WARNING, __file__, 1,
                                   "account read failed: %s", ("network_unreachable",), None)
        record.params = {"step": "account_read", "venue_code": None, "diagnostic_ref": "0a1b2c3d",
                         "detail": "HttpError: error sending request for url (https://www.okx.com/api/v5/account/balance)",
                         "api_secret": "s3cret", "note": "passphrase=hunter2"}
        record.created = datetime(2026, 9, 28, 17, 0, 10, tzinfo=timezone.utc).timestamp()  # after the other lines
        (self.directory / "algorover-2026-09-28-p2.log").write_text(JsonFormatter().format(record) + "\n")
        text = tail(self.directory, lines=50)[-1]["text"]
        self.assertEqual(text, "account read failed: network_unreachable · step=account_read, diagnostic_ref=0a1b2c3d, "
                               "detail=HttpError: error sending request for url "
                               "(https://www.okx.com/api/v5/account/balance), api_secret=[REDACTED], "
                               "note=passphrase=[REDACTED]")

    def test_matches_only_one_strategy(self) -> None:
        entries = tail(self.directory, lines=50, match=("-ab12cd",))
        self.assertEqual([entry["text"] for entry in entries], ["EntryStrategy-ab12cd: RUNNING"])

    def test_missing_directory_has_no_lines(self) -> None:
        self.assertEqual(tail(self.directory / "missing", lines=10), [])

    def test_node_names_a_strategy_log_by_its_short_code(self) -> None:
        # The match above relies on the fork (1.231.18): upstream logs under the bare class name,
        # so two instances of one strategy, and order command lines with compact ids, could not be told apart.
        from nautilus_trader.config import StrategyConfig
        from nautilus_trader.trading.strategy import Strategy

        self.assertEqual(Strategy(StrategyConfig(order_id_tag="ab12cd")).log.name, "Strategy-ab12cd")


class ProcessOutputTests(unittest.TestCase):
    """logs.tail include_process_output: the engine's stdout/stderr (engine-output.log)."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.account = Path(temporary.name)
        (self.account / "logs").mkdir()
        self.output = self.account / "logs" / "engine-output.log"

    def test_tail_is_the_last_lines_redacted_without_colour_codes(self) -> None:
        self.output.write_text("one\n\n\x1b[31mtwo\x1b[0m\nTraceback (most recent call last):\n"
                               "RuntimeError: connect failed api_key=AKIA123\n", encoding="utf-8")
        result = tail_process_output(self.account, 3)
        self.assertEqual(result["lines"][0], "two")
        self.assertEqual(result["lines"][1], "Traceback (most recent call last):")
        self.assertNotIn("AKIA123", result["lines"][2])
        self.assertTrue(result["truncated"])
        self.assertEqual(tail_process_output(self.account, 10), {"lines": ["one", *result["lines"]], "truncated": False})

    def test_a_cut_file_is_truncated_and_a_missing_one_is_empty(self) -> None:
        self.assertEqual(tail_process_output(self.account, 10), {"lines": [], "truncated": False})
        self.output.write_text("x" * 100 + "\n" + ("line\n" * (logs.TAIL_BYTES // 5)), encoding="utf-8")
        result = tail_process_output(self.account, 2)
        self.assertEqual(result, {"lines": ["line", "line"], "truncated": True})
        self.assertNotIn("x" * 100, tail_process_output(self.account, logs.MAX_LINES)["lines"])

    def test_query_adds_process_output_only_on_request(self) -> None:
        self.output.write_text("Traceback (most recent call last):\n", encoding="utf-8")
        self.assertEqual(query(self.account, {}), {"lines": []})
        self.assertEqual(query(self.account, {"lines": 5, "include_process_output": True})["process_output"],
                         {"lines": ["Traceback (most recent call last):"], "truncated": False})
        for bad in ({"include_process_output": "yes"}, {"lines": "many"}):
            with self.assertRaises(ProtocolError) as raised:
                query(self.account, bad)
            self.assertEqual(raised.exception.code, "arguments_invalid")


if __name__ == "__main__":
    unittest.main()
