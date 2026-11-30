from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from algorover.services.run_summary import run_list_item


class RunListItemTests(unittest.TestCase):
    def test_a_run_names_its_window_and_when_it_finished(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "20261017-175450-785398"
            path.mkdir()
            value = {"mode": "backtest", "strategy": {"name": "darvas_box_ma_breakout", "preset": "default"},
                     "period": {"start": "2026-09-17T00:00:00+00:00", "end": "2026-10-17T00:00:00+00:00"},
                     "metrics": {"return_pct": -0.227145}}
            (path / "run.json").write_text(json.dumps(value), encoding="utf-8")
            os.utime(path / "run.json", (1792259910, 1792259910))
            self.assertEqual(run_list_item(path, value), {
                "run_ref": "20261017-175450-785398", "strategy": "darvas_box_ma_breakout", "preset": "default",
                "mode": "backtest", "metrics": {"return_pct": -0.227145},
                "period": {"start": "2026-09-17T00:00:00+00:00", "end": "2026-10-17T00:00:00+00:00"},
                "completed_at": "2026-10-17T17:58:30Z", "package_digest": None, "venue": None})

    def test_a_run_names_the_package_it_executed(self) -> None:
        # EP-AI-003: an upgrade keeps older versions' runs in the same directory; the digest tells them apart.
        path = Path("20261017-175450-785398")
        self.assertEqual(run_list_item(path, {"package_digest": "sha256:" + "a" * 64})["package_digest"], "sha256:" + "a" * 64)
        for value in ({}, {"package_digest": "a" * 64}, {"provenance": {"strategy_package_sha256": "b" * 64}}):
            self.assertIsNone(run_list_item(path, value)["package_digest"])

    def test_a_run_names_the_exchange_it_simulated(self) -> None:
        # Venue decoupling: a backtest may run on another exchange than the configuration's run exchange.
        path = Path("20261017-175450-785398")
        market = {"instrument_id": "BTC_USDT-PERP.GATEIO"}
        self.assertEqual(run_list_item(path, {"markets": [{**market, "venue": "GATEIO"}]})["venue"], "GATEIO")
        self.assertEqual(run_list_item(path, {"markets": [{**market, "venue": "gateio"}, {**market, "venue": " GATEIO "}]})["venue"], "GATEIO")
        # Records without ``markets[].venue`` fall back to the venue adapters, then the instrument suffix.
        self.assertEqual(run_list_item(path, {"markets": [market], "venues": [{"adapter": "OKX"}]})["venue"], "OKX")
        self.assertEqual(run_list_item(path, {"markets": [market]})["venue"], "GATEIO")
        # Unrecorded or mixed: no claim.
        self.assertIsNone(run_list_item(path, {})["venue"])
        self.assertIsNone(run_list_item(path, {"markets": [{"instrument_id": "BTC", "venue": 1}]})["venue"])
        self.assertIsNone(run_list_item(path, {"markets": [{**market, "venue": "OKX"}, {**market, "venue": "BINANCE"}]})["venue"])

    def test_an_unreadable_record_lists_without_window_or_time(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "broken"
            path.mkdir()
            item = run_list_item(path, {})
            self.assertEqual((item["run_ref"], item["period"], item["completed_at"], item["metrics"]), ("broken", None, None, None))
            self.assertIsNone(run_list_item(path, {"period": {"start": 1, "end": None}, "mode": "backtest"})["period"])


if __name__ == "__main__":
    unittest.main()
