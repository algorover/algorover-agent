"""Account position-mode classification. Query paths that open a socket are not called."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from algorover.venues import position_mode
from algorover.venues.position_mode import (
    PositionModeReading, PositionModeUnread, position_mode_kind, read_account_position_mode, required_position_mode,
)
from algorover.venues.bitget import position_mode as bitget_position_mode


class PositionModeTests(unittest.TestCase):
    def test_the_strategy_names_one_required_mode(self) -> None:
        self.assertEqual(required_position_mode("NETTING"), "one_way")
        self.assertEqual(required_position_mode("hedging"), "hedge")
        self.assertIsNone(required_position_mode(""))
        self.assertIsNone(required_position_mode(None))

    def test_single_mode_venues_return_that_mode_without_a_request(self) -> None:
        for venue in ("ALPACA", "HYPERLIQUID", "KRAKEN"):
            self.assertEqual(position_mode_kind(venue), "fixed")
            self.assertEqual(
                read_account_position_mode(venue, "demo", {}),
                PositionModeReading("one_way", "fixed"),
            )

    def test_dual_mode_venues_without_a_query_stay_unknown(self) -> None:
        self.assertEqual(position_mode_kind("BYBIT"), "unqueryable")
        self.assertEqual(
            read_account_position_mode("BYBIT", "live", {"account_type": "MARGIN"}),
            PositionModeReading(None, "unqueryable"),
        )

    def test_binance_spot_is_one_way(self) -> None:
        reading = read_account_position_mode("BINANCE", "demo", {"account_type": "SPOT"})
        self.assertEqual(reading, PositionModeReading("one_way", "fixed"))

    def test_queryable_venues_are_named(self) -> None:
        for venue in ("BINANCE", "OKX", "GATEIO", "BITGET"):
            self.assertEqual(position_mode_kind(venue), "account")


def _settings(hold_mode: str = "hedge_mode", account_mode: str = "unified") -> dict:
    return {"code": "00000", "msg": "success",
            "data": {"uid": "1", "accountMode": account_mode, "accountLevel": "advanced", "holdMode": hold_mode}}


class BitgetPositionModeTests(unittest.TestCase):
    """The read itself, through a stand-in for the account-settings reader (no socket, no credentials)."""

    config = SimpleNamespace(api_key="key", api_secret="secret", api_passphrase="passphrase", base_url_http=None,
                             resolved_environment=lambda: SimpleNamespace(is_demo=True))

    def read(self, reader: object) -> str:
        with patch("algorover.venues.bitget.account.read_bitget_account_settings", reader):
            return asyncio.run(bitget_position_mode.read_mode(self.config))

    @staticmethod
    def answering(payload: object) -> object:
        async def read_bitget_account_settings(config, timeout_seconds) -> object:
            return payload.get("data") if isinstance(payload, dict) else payload
        return read_bitget_account_settings

    @staticmethod
    def failing(error: Exception) -> object:
        async def read_bitget_account_settings(config, timeout_seconds) -> object:
            raise error
        return read_bitget_account_settings

    def unread(self, reader: object) -> PositionModeUnread:
        with self.assertRaises(PositionModeUnread) as caught:
            self.read(reader)
        return caught.exception

    def test_hold_mode_is_the_account_mode(self) -> None:
        self.assertEqual(self.read(self.answering(_settings("hedge_mode"))), "hedge")
        self.assertEqual(self.read(self.answering(_settings("one_way_mode"))), "one_way")
        self.assertEqual(self.read(self.answering(_settings("one_way_mode", "hybrid"))), "one_way")

    def test_an_account_moving_between_modes_cannot_be_deployed_yet(self) -> None:
        for account_mode in ("upgrading", "switching"):
            with self.subTest(account_mode):
                error = self.unread(self.answering(_settings("one_way_mode", account_mode)))
                self.assertEqual(error.code, "position_mode_account_switching")

    def test_bitget_refusals_keep_their_own_failure(self) -> None:
        from algorover.venues.account_readers import AccountSnapshotError

        cases = {"25620": "position_mode_permission_denied", "25245": "position_mode_account_unsupported",
                 "40006": "position_mode_unreadable"}
        for bitget_code, code in cases.items():
            # The reader keeps the code; the native client's text form is still understood.
            for error in (AccountSnapshotError("venue_error", venue_code=bitget_code, venue_message="refused"),
                          RuntimeError(f"Bitget API error {bitget_code}: refused")):
                with self.subTest(bitget_code, error=type(error).__name__):
                    unread = self.unread(self.failing(error))
                    self.assertEqual(unread.code, code)
                    self.assertEqual(str(unread), f"bitget_error_{bitget_code}")

    def test_a_transport_failure_can_be_retried_and_names_only_its_type(self) -> None:
        error = self.unread(self.failing(RuntimeError("error sending request for url with secret detail")))
        self.assertEqual(error.code, "position_mode_unreadable")
        self.assertEqual(str(error), "RuntimeError")

    def test_a_silent_exchange_stops_within_the_read_budget(self) -> None:
        async def read_bitget_account_settings(config, timeout_seconds) -> object:
            await asyncio.sleep(60)
            return _settings()["data"]

        with patch.object(bitget_position_mode, "_BITGET_READ_SECONDS", 0.01):
            error = self.unread(read_bitget_account_settings)
        self.assertEqual(error.code, "position_mode_unreadable")
        self.assertEqual(str(error), "TimeoutError")

    def test_an_unusable_answer_is_not_a_mode(self) -> None:
        for payload in (None, {"data": None}, _settings(""), _settings("portfolio_mode")):
            with self.subTest(payload=payload):
                error = self.unread(self.answering(payload))
                self.assertEqual(error.code, "position_mode_unreadable")
                self.assertEqual(str(error), "holdMode")

    def test_a_client_without_the_read_is_a_failure_not_a_skipped_check(self) -> None:
        error = self.unread(SimpleNamespace())
        self.assertEqual(error.code, "position_mode_unreadable")

