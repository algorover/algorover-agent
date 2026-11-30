"""Backtesting names no venue: each venue's history download is ``venues/<venue>/history.py``."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

from algorover.venues.registry import venue_hook

SOURCE = Path(__file__).resolve().parents[1] / "src" / "algorover"
VENUES = {"ALPACA", "ASTER", "BINANCE", "BITGET", "BITHUMB", "BYBIT", "COINBASE_INTL", "DERIBIT", "DYDX",
          "GATEIO", "HYPERLIQUID", "KALSHI", "KRAKEN", "LIGHTER", "LONGBRIDGE", "OKX", "UPBIT"}


class BacktestingVenueBoundaryTests(unittest.TestCase):
    def test_backtesting_names_no_venue(self) -> None:
        offenders = []
        for path in sorted((SOURCE / "backtesting").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and node.value in VENUES:
                    offenders.append(f"{path.name}:{node.lineno} {node.value}")
        self.assertEqual(offenders, [], "a venue's download belongs in venues/<venue>/history.py")

    def test_every_venue_with_a_downloader_has_the_entry_point(self) -> None:
        for venue in sorted(VENUES):
            with self.subTest(venue=venue):
                self.assertTrue(callable(venue_hook(venue, "history", "pull_history")))

    def test_a_venue_without_a_downloader_falls_back(self) -> None:
        self.assertIsNone(venue_hook("ARCHITECT_AX", "history", "pull_history"))


if __name__ == "__main__":
    unittest.main()
