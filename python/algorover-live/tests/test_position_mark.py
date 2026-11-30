"""The trading page marks a position from the exchange mark while it is current, and an old price is not current."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase

from algorover.trading_engine.node.market_view import MARK_QUOTE_STALE_SECONDS
from algorover.trading_engine.node.market_view import mark_quote_is_stale
from algorover.trading_engine.node.market_view import select_mark_quote


NS = 1_000_000_000
NOW = 1_800_000_000 * NS


class _Quote:
    def __init__(self, mid: str, ts_event: int) -> None:
        self.mid = mid
        self.ts_event = ts_event

    def extract_price(self, _price_type: object) -> str:
        return self.mid


def _mark(value: str, ts_event: int) -> SimpleNamespace:
    return SimpleNamespace(value=value, ts_event=ts_event)


def _trade(price: str, ts_event: int) -> SimpleNamespace:
    return SimpleNamespace(price=price, ts_event=ts_event)


class PositionMarkTests(TestCase):
    def test_exchange_mark_wins_over_a_quote_and_a_trade(self) -> None:
        chosen = select_mark_quote(
            _mark("75310.5", NOW),
            _Quote("76272.3", NOW),
            _trade("76200", NOW),
            NOW,
        )

        self.assertEqual(chosen, ("75310.5", NOW))

    def test_quote_mid_is_used_when_no_mark_has_arrived(self) -> None:
        chosen = select_mark_quote(None, _Quote("100.5", NOW - NS), _trade("100", NOW), NOW)

        self.assertEqual(chosen, ("100.5", NOW - NS))

    def test_last_trade_is_used_when_there_is_no_mark_or_quote(self) -> None:
        self.assertEqual(select_mark_quote(None, None, _trade("100", NOW), NOW), ("100", NOW))
        self.assertIsNone(select_mark_quote(None, None, None, NOW))

    def test_an_old_mark_gives_way_to_a_current_quote(self) -> None:
        """dYdX pushes its oracle mark only when it moves; the page showed "quote is stale" between pushes (EP-498)."""
        old = NOW - 22 * NS
        chosen = select_mark_quote(_mark("0.9648", old), _Quote("0.9653", NOW - NS), None, NOW)

        self.assertEqual(chosen, ("0.9653", NOW - NS))
        self.assertFalse(mark_quote_is_stale(chosen[1], NOW))
        self.assertEqual(select_mark_quote(_mark("0.9648", old), None, _trade("0.9650", NOW), NOW), ("0.9650", NOW))

    def test_when_nothing_is_current_the_latest_price_is_returned_and_is_stale(self) -> None:
        chosen = select_mark_quote(_mark("0.9648", NOW - 20 * NS), _Quote("0.9653", NOW - 30 * NS),
                                   _trade("0.9650", NOW - 40 * NS), NOW)

        self.assertEqual(chosen, ("0.9648", NOW - 20 * NS))
        self.assertTrue(mark_quote_is_stale(chosen[1], NOW))
        chosen = select_mark_quote(_mark("0.9648", NOW - 40 * NS), _Quote("0.9653", NOW - 30 * NS), None, NOW)
        self.assertEqual(chosen, ("0.9653", NOW - 30 * NS))

    def test_a_price_older_than_the_refresh_window_is_stale(self) -> None:
        limit = int(MARK_QUOTE_STALE_SECONDS * NS)
        self.assertFalse(mark_quote_is_stale(NOW - limit, NOW))
        self.assertTrue(mark_quote_is_stale(NOW - limit - 1, NOW))
